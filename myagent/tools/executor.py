"""One execution path: validate -> authorize -> execute -> normalize the result."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from time import perf_counter

from jsonschema import Draft202012Validator, ValidationError

from myagent.protocol import ToolCall, ToolResult
from myagent.security.file_access import FileAccessDenied
from myagent.security.permissions import PermissionEngine

from .base import ExecutionContext, FileTool, Tool, file_access_for
from .hooks import ToolExecutionEvent, ToolHook, ToolOutcome
from .registry import ToolRegistry


logger = logging.getLogger(__name__)


@dataclass
class ToolExecutor:
    tools: ToolRegistry
    permissions: PermissionEngine
    context: ExecutionContext
    hooks: tuple[ToolHook, ...] = ()

    def execute(self, call: ToolCall) -> ToolResult:
        try:
            if call.parse_error:
                return self._error(call, "invalid_arguments", call.parse_error)
            tool = self.tools.get(call.name)                                                                                # 获取工具
            if tool is None:
                return self._error(call, "unknown_tool", f"Unknown tool: {call.name}")
            Draft202012Validator(tool.spec.parameters).validate(call.arguments)                                             # 校验参数是否正确（是否有必填参数等）
            # Always allocate a new scope, even when the executor/context is reused.
            context = replace(self.context, permission_engine=self.permissions, file_access=None)
            context.file_access = file_access_for(
                context, allow_sensitive_read=isinstance(tool, FileTool) and tool.allow_sensitive_read,
            )
            file_resources = tool.file_resources(call.arguments)
            if file_resources is not None:
                context.file_access.authorize_many(tool.spec.action, file_resources)
            elif not all(self.permissions.check(tool.spec.action, resource) for resource in tool.resources(call.arguments)):
                return self._error(call, "permission_denied", f"Permission denied: {call.name}")
            return self._execute_tool(tool, call, context)
        except ValidationError as exc:
            return self._error(call, "invalid_arguments", f"Invalid arguments for {call.name}: {exc.message}")
        except FileAccessDenied as exc:
            return self._error(call, "permission_denied", str(exc))
        except Exception as exc:
            # KeyboardInterrupt deliberately propagates so Core can close the tool batch.
            return self._error(call, "execution_error", f"{call.name} failed: {type(exc).__name__}: {exc}")

    def _execute_tool(self, tool: Tool, call: ToolCall, context: ExecutionContext) -> ToolResult:
        self._notify_hooks(ToolExecutionEvent("before_tool", call.name, call.call_id))
        outcome: ToolOutcome = "error"
        started = perf_counter()
        try:
            result = tool.execute(call.call_id, call.arguments, context)
            if not isinstance(result, ToolResult) or result.call_id != call.call_id:
                raise ValueError("Tool returned an invalid result or mismatched call_id")
            limit = self.context.max_output_chars
            if len(result.content) > limit:
                result = replace(result, content=result.content[:limit], metadata={**result.metadata, "truncated": True})   # 超出则截断
            outcome = "error" if result.is_error else "success"
            return result
        except KeyboardInterrupt:
            outcome = "cancelled"
            raise
        finally:
            self._notify_hooks(ToolExecutionEvent(
                "after_tool", call.name, call.call_id, perf_counter() - started, outcome,
            ))

    def _notify_hooks(self, event: ToolExecutionEvent) -> None:
        for hook in self.hooks:
            try:
                hook(event)
            except Exception as exc:
                try:
                    logger.warning("Tool hook failed during %s (%s)", event.phase, type(exc).__name__)
                except Exception:
                    # A custom logging handler can fail too. Keep the tool outcome.
                    pass

    def _error(self, call: ToolCall, kind: str, message: str) -> ToolResult:
        limit = self.context.max_output_chars
        return ToolResult(call.call_id, message[:limit], True, {"kind": kind, "truncated": len(message) > limit})
