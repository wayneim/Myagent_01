"""Minimal interactive CLI."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

from myagent.config import AgentConfig
from myagent.protocol import AgentEvent, EventType
from myagent.runtime import build_agent
from myagent.security.permissions import CliApprovalHandler
from myagent.tools.hooks import ToolExecutionEvent


def _one_line(value: str, limit: int) -> str:
    """Keep paths and error previews on one line, including control characters."""
    text = "".join(char if char.isprintable() else repr(char)[1:-1] for char in value[:limit])
    return text if len(text) <= limit and len(value) <= limit else text[:limit] + "…"


def _print_tool_result(event: AgentEvent, *, verbose: bool) -> None:
    data = event.data
    name = _one_line(data["name"], 80)
    content = data["content"]
    metadata = data["metadata"]
    parts = [f"[{name}] {'失败' if data['is_error'] else '成功'}"]
    if data["is_error"]:
        if not verbose and content:
            parts.append(_one_line(content, 240))
    elif name == "read_file" and {"path", "start_line", "end_line"} <= metadata.keys():
        parts.append(_one_line(metadata["path"], 160))
        start, end = metadata["start_line"], metadata["end_line"]
        parts.append(f"第 {start}–{end} 行" if start <= end else "无可读行")
    elif name in {"grep", "glob"} and "count" in metadata:
        unit = "条匹配" if name == "grep" else "个文件"
        parts.append(f"{metadata['count']} {unit}")
    elif name in {"edit_file", "write_file", "apply_patch"} and "modified_files" in metadata:
        changed = metadata["modified_files"]
        if "path" in metadata:
            parts.append(_one_line(metadata["path"], 160))
        parts.append(f"已修改 {len(changed)} 个文件" if changed else "内容未变")

    if metadata.get("truncated"):
        parts.append("工具结果已截断")
    elif content and not verbose and not data["is_error"]:
        parts.append("正文已省略")
    print("  ".join(parts))
    if verbose and content:
        print(content)


def _print_event(event: AgentEvent, *, verbose_tools: bool = False) -> None:
    if event.type is EventType.ASSISTANT_TURN and event.data.get("text"):
        print(event.data["text"])
    elif event.type is EventType.TOOL_REQUESTED:
        print(f"[tool] {event.data['name']}")
    elif event.type is EventType.TOOL_COMPLETED:
        _print_tool_result(event, verbose=verbose_tools)
    elif event.type in {EventType.ERROR, EventType.TASK_CANCELLED}:
        print(f"[error] {event.data['message']}")
    changes = event.data.get("git_changes")
    if changes is not None:
        print("[Git 变更]")
        for label, key in (
            ("任务前已有改动", "preexisting"),
            ("运行期间观察到的变化", "changed_during_run"),
            ("文件工具确认写入", "agent_written"),
        ):
            paths = changes[key]
            if changes["status"] == "unavailable" and not paths:
                continue
            print(f"  {label}：{len(paths)} 项" if paths else f"  {label}：无")
            for path in paths:
                print(f"    {path!r}")
        if changes["reason"]:
            print(f"  {changes['reason']}")


def _approval_handler(mode: str, json_events: bool) -> CliApprovalHandler | None:
    """Keep approval policy separate from event formatting; never read piped input."""
    if mode == "deny" or (mode == "auto" and json_events):
        return None
    if not sys.stdin.isatty() or not sys.stderr.isatty():   # 判断是否交互式终端
        return None

    def read_answer(prompt: str) -> str:
        print(prompt, file=sys.stderr, end="", flush=True)
        return input()

    return CliApprovalHandler(
        input_fn=read_answer,
        output_fn=lambda message: print(message, file=sys.stderr, flush=True),  # 打印到错误流中，数据与审批提示分离
    )


def _log_tool_execution(event: ToolExecutionEvent) -> None:
    message = f"[{event.phase}] {event.name!r} call_id={event.call_id!r}"
    if event.duration_seconds is not None:
        message += f" outcome={event.outcome} duration={event.duration_seconds * 1_000:.1f}ms"
    print(message, file=sys.stderr, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="MyAgent coding assistant")
    parser.add_argument("task", nargs="?", help="One-shot task")                # 可选的一次性任务指令，提供则执行完退出，不进入循环
    parser.add_argument("--workspace", type=Path, default=None)
    parser.add_argument("--json-events", action="store_true")                   # 开启后所有事件输出 JSON 格式
    parser.add_argument("--verbose-tools", action="store_true", help="Show tool result bodies in text mode")
    parser.add_argument("--log-tools", action="store_true", help="Log authorized tool executions to stderr")
    parser.add_argument(
        "--approval-mode", choices=("auto", "interactive", "deny"), default="auto",
        help="Approval for ASK rules: auto prompts in text mode, interactive also prompts in JSON mode, deny never prompts; prompting requires terminal stdin and stderr",
    )
    parser.add_argument("--mode", choices=("plan", "build"), default="build")   # 运行模式
    parser.add_argument("--allow-unsandboxed-shell", action="store_true", help="Enable the local shell without OS isolation; each call still requires approval")
    args = parser.parse_args()
    if args.json_events and not args.task:
        parser.error("--json-events requires a one-shot task")

    # 打印事件
    def handler(event: AgentEvent) -> None:
        if args.json_events:
            print(json.dumps({"type": event.type.value, "data": event.data}, default=str))
        else:
            _print_event(event, verbose_tools=args.verbose_tools)

    approval_handler = _approval_handler(args.approval_mode, args.json_events)
    try:
        config = replace(AgentConfig.from_environment(args.workspace), allow_unsandboxed_shell=args.allow_unsandboxed_shell)
        agent = build_agent(
            config, handler, mode=args.mode, approval_handler=approval_handler,
            tool_hooks=(_log_tool_execution,) if args.log_tools else (),
        )
    except ValueError as exc:
        handler(AgentEvent(EventType.ERROR, {"message": str(exc)}))
        return 2
    if args.allow_unsandboxed_shell and args.mode == "build":
        warning = "Local shell enabled: NO OS isolation; filesystem, network and inherited environment are unrestricted."
        if args.json_events:
            print(json.dumps({"type": "warning", "data": {"message": warning}}))
        else:
            print(f"[warning] {warning}")
    if args.task:
        response = agent.run(args.task, max_steps=config.max_steps)
        return 0 if response.completed else 1
    session = agent.new_session()
    print("Commands: :new (new conversation), :help, :quit")
    while True:
        try:
            task = input("myagent> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if task in {":q", ":quit", ":exit"}:
            return 0
        if task == ":new":
            session = agent.new_session()
            print("Started a new conversation.")
            continue
        if task == ":help":
            print("Commands: :new (new conversation), :help, :quit")
            continue
        if task:
            agent.run(task, max_steps=config.max_steps, session_id=session.session_id)  # 通过session_id复用session


if __name__ == "__main__":
    raise SystemExit(main())
