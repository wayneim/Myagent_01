"""Provider- and tool-independent Agent loop; Session owns the complete transcript."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from .git_observation import GitObserver, GitSnapshot
from .provider import LLMProvider, ProviderError
from .prompting import BASE_SYSTEM_PROMPT as SYSTEM_PROMPT
from .protocol import AgentEvent, AgentResponse, AssistantTurn, EventType, ToolResult, ToolResultsMessage, TurnEnd, UserMessage
from .security.permissions import PermissionEngine
from .security.workspace import WorkspaceResolver
from .session import Session, SessionStore
from .tools.base import ExecutionContext
from .tools.executor import ToolExecutor
from .tools.hooks import ToolHook
from .tools.registry import ToolRegistry


def _turn_error(turn: AssistantTurn) -> str | None:
    """Check the entire turn before adding it to history or executing any calls."""
    if turn.end is TurnEnd.TRUNCATED:
        return "Model response was truncated."
    if turn.end is TurnEnd.UNSUPPORTED:
        return "Model response had a missing or unsupported finish reason."
    if not turn.tool_calls:
        if turn.end is TurnEnd.TOOL_CALLS:
            return "Incomplete tool calls: model declared a tool batch without any calls."
        if not turn.text.strip():
            return "Model returned an empty response."
        return None
    if turn.end is TurnEnd.COMPLETE:
        return "Incomplete tool calls: model reported a text finish with pending calls."

    seen_ids: set[str] = set()
    for position, call in enumerate(turn.tool_calls, start=1):
        if not isinstance(call.call_id, str) or not call.call_id.strip():
            return f"Incomplete tool calls: call {position} is missing an ID."
        if call.call_id in seen_ids:
            return f"Incomplete tool calls: call {position} repeats an ID."
        if not isinstance(call.name, str) or not call.name.strip():
            return f"Incomplete tool calls: call {position} is missing a tool name."
        if call.parse_error or not isinstance(call.arguments, dict):
            return f"Incomplete tool calls: call {position} has invalid arguments."
        seen_ids.add(call.call_id)
    return None


@dataclass
class Agent:
    provider: LLMProvider
    tools: ToolRegistry
    permission_engine: PermissionEngine
    execution_context: ExecutionContext
    session_store: SessionStore = field(default_factory=SessionStore)
    system_prompt: str = SYSTEM_PROMPT
    event_handler: Callable[[AgentEvent], None] | None = None
    tool_hooks: tuple[ToolHook, ...] = ()

    def new_session(self) -> Session:
        return self.session_store.create(Path(self.execution_context.workspace))

    def run(self, task: str, max_steps: int = 20, *, session_id: str | None = None) -> AgentResponse:
        """Pass session_id to continue; omit it to start an isolated session."""
        if max_steps < 1:
            raise ValueError("max_steps must be at least 1")
        session = self.session_store.get(session_id) if session_id else self.new_session()      # 获取会话
        if session.workspace != Path(self.execution_context.workspace).resolve():               # 防止把一个工作区的会话，拿到另一个工作区继续执行
            raise ValueError("Session belongs to a different workspace")
        observer = GitObserver(                                                                 # git状态监控
            self.execution_context.workspace_resolver or WorkspaceResolver(session.workspace), self.permission_engine,
        )
        start = len(session.messages)
        session.messages.append(UserMessage(task))
        baseline = GitSnapshot(unavailable="Git 基线未捕获。")
        try:
            baseline = observer.capture()
            self._emit(session, AgentEvent(EventType.TASK_STARTED, {"task": task, "session_id": session.session_id}))
            outcome, text = self._run_task(session, max_steps)
        except KeyboardInterrupt:
            outcome, text = EventType.TASK_CANCELLED, "Task cancelled"
        except Exception:
            self._finish(session, start, observer, baseline, EventType.ERROR, "Task aborted unexpectedly.")
            raise
        return self._finish(session, start, observer, baseline, outcome, text)

    def _run_task(self, session: Session, max_steps: int) -> tuple[EventType, str]:
        executor = ToolExecutor(self.tools, self.permission_engine, self.execution_context, hooks=self.tool_hooks)

        for _ in range(max_steps):
            if self.execution_context.cancellation_requested():
                return EventType.TASK_CANCELLED, "Task cancelled"
            try:
                turn = self.provider.respond(self.system_prompt, session.messages, self.tools.definitions())    # llm执行
            except ProviderError as exc:
                return EventType.ERROR, str(exc)
            except KeyboardInterrupt:
                return EventType.TASK_CANCELLED, "Task cancelled"
            if error := _turn_error(turn):
                return EventType.ERROR, error
            session.messages.append(turn)
            cancelled = False
            try:
                self._emit(session, AgentEvent(EventType.ASSISTANT_TURN, {"text": turn.text, "tool_calls": [call.name for call in turn.tool_calls]}))
            except KeyboardInterrupt:
                cancelled = True

            if not turn.tool_calls:
                if cancelled:
                    return EventType.TASK_CANCELLED, "Task cancelled"
                return EventType.TASK_COMPLETED, turn.text

            results: list[ToolResult] = []
            for call in turn.tool_calls:
                try:
                    self._emit(session, AgentEvent(EventType.TOOL_REQUESTED, {"name": call.name, "call_id": call.call_id}))
                    cancelled = cancelled or self.execution_context.cancellation_requested()
                    result = ToolResult(call.call_id, "Task cancelled; tool not executed", True) if cancelled else executor.execute(call)   # 执行工具
                except KeyboardInterrupt:
                    cancelled = True
                    result = ToolResult(call.call_id, "Task interrupted; side effects may have occurred", True)
                results.append(result)

                # TODO 读取文件时会将整个文件输出到终端，考虑是否需要改进
                # 已处理：普通终端默认显示摘要，详细模式展开正文。
                try:
                    self._emit(session, AgentEvent(EventType.TOOL_COMPLETED, {
                        "name": call.name,
                        "call_id": result.call_id,
                        "is_error": result.is_error,
                        "content": result.content,
                        "metadata": deepcopy(result.metadata),
                    }))
                except KeyboardInterrupt:
                    cancelled = True
            # Close every declared call even on cancellation, preserving replay order.
            session.messages.append(ToolResultsMessage(tuple(results)))
            if cancelled:
                return EventType.TASK_CANCELLED, "Task cancelled"

        return EventType.ERROR, "Agent stopped after reaching the step limit."

    def _finish(
        self, session: Session, start: int, observer: GitObserver, baseline: GitSnapshot,
        outcome: EventType, text: str,
    ) -> AgentResponse:
        written = set()
        for message in session.messages[start:]:
            if isinstance(message, ToolResultsMessage):
                for result in message.results:
                    paths = result.metadata.get("modified_files")
                    if isinstance(paths, (list, tuple)):
                        written.update(path for path in paths if isinstance(path, str))
        try:
            after = baseline if baseline.unavailable else observer.capture()
        except KeyboardInterrupt:
            outcome, text = EventType.TASK_CANCELLED, "Task cancelled"
            after = GitSnapshot(unavailable="Git 结束快照已取消。")
        summary = observer.summarize(baseline, after, written)
        completed = outcome is EventType.TASK_COMPLETED
        self._emit(session, AgentEvent(outcome, {
            ("text" if completed else "message"): text,
            "git_changes": asdict(summary),
        }))
        return AgentResponse(text, completed, session.session_id, summary)

    def _emit(self, session: Session, event: AgentEvent) -> None:
        session.events.append(event)        # 保存事件
        if self.event_handler:
            self.event_handler(event)       # 打印事件
