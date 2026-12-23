from unittest.mock import Mock

import pytest

from myagent.protocol import ToolCall, ToolResult
from myagent.security.permissions import PermissionEffect, PermissionEngine, PermissionRule
from myagent.tools.base import ExecutionContext
from myagent.tools.executor import ToolExecutor
from myagent.tools.files import ReadFileTool
from myagent.tools.hooks import ToolExecutionEvent
from myagent.tools.patch import ApplyPatchTool
from myagent.tools.registry import ToolRegistry


@pytest.mark.parametrize("arguments", [{}, {"path": 42}, {"path": "file", "start_line": "first"}, []])
def test_schema_rejects_bad_arguments_before_permission_or_execution(tmp_path, arguments):
    permissions = Mock()
    tool = ReadFileTool()
    tool.execute = Mock()
    registry = ToolRegistry()
    registry.register(tool)
    hook = Mock()
    executor = ToolExecutor(registry, permissions, ExecutionContext(tmp_path, permissions), hooks=(hook,))
    result = executor.execute(ToolCall("one", "read_file", arguments))
    assert result.is_error
    assert result.metadata["kind"] == "invalid_arguments"
    permissions.check.assert_not_called()
    tool.execute.assert_not_called()
    hook.assert_not_called()


def test_parse_error_never_executes_tool(tmp_path):
    registry = ToolRegistry()
    tool = ReadFileTool()
    tool.execute = Mock()
    registry.register(tool)
    permissions = Mock()
    hook = Mock()
    executor = ToolExecutor(registry, permissions, ExecutionContext(tmp_path, permissions), hooks=(hook,))
    result = executor.execute(ToolCall("one", "read_file", {}, parse_error="Invalid JSON"))
    assert result.is_error
    assert result.content == "Invalid JSON"
    tool.execute.assert_not_called()
    hook.assert_not_called()


def test_compound_tool_checks_all_file_permissions_before_any_write(tmp_path):
    registry = ToolRegistry()
    registry.register(ApplyPatchTool())
    permissions = PermissionEngine([
        PermissionRule("edit", "*", PermissionEffect.ALLOW),
        PermissionRule("edit", "protected.txt", PermissionEffect.DENY),
    ])
    context = ExecutionContext(tmp_path, permissions)
    hook = Mock()
    result = ToolExecutor(registry, permissions, context, hooks=(hook,)).execute(ToolCall("one", "apply_patch", {"operations": [
        {"kind": "write", "path": "allowed.txt", "content": "hello"},
        {"kind": "write", "path": "protected.txt", "content": "no"},
    ]}))
    assert result.is_error
    assert not (tmp_path / "allowed.txt").exists()
    assert not (tmp_path / "protected.txt").exists()
    hook.assert_not_called()


def test_executor_limits_custom_tool_output(tmp_path):
    tool = ReadFileTool()
    tool.execute = Mock(return_value=ToolResult("one", "a" * 100))
    registry = ToolRegistry()
    registry.register(tool)
    permissions = PermissionEngine([PermissionRule("read", "*", PermissionEffect.ALLOW)])
    result = ToolExecutor(registry, permissions, ExecutionContext(tmp_path, permissions, max_output_chars=10)).execute(ToolCall("one", "read_file", {"path": "unused"}))
    assert result.content == "a" * 10
    assert result.metadata["truncated"]


@pytest.mark.parametrize("approved", [True, False])
def test_hooks_run_once_around_tool_after_approval(tmp_path, monkeypatch, approved):
    timeline = []
    times = iter([10.0, 10.25])

    def clock():
        timeline.append("clock")
        return next(times)

    def approve(action, resource):
        timeline.append("approve")
        return approved

    def read(*args):
        timeline.append("execute")
        return ToolResult("one", "content")

    monkeypatch.setattr("myagent.tools.executor.perf_counter", clock)
    tool = ReadFileTool()
    tool.execute = read
    registry = ToolRegistry()
    registry.register(tool)
    permissions = PermissionEngine([], approval_handler=Mock(approve=approve))
    executor = ToolExecutor(registry, permissions, ExecutionContext(tmp_path, permissions), hooks=(timeline.append,))

    result = executor.execute(ToolCall("one", "read_file", {"path": "file.txt"}))

    if approved:
        assert result == ToolResult("one", "content")
        assert timeline == [
            "approve", ToolExecutionEvent("before_tool", "read_file", "one"),
            "clock", "execute", "clock", ToolExecutionEvent("after_tool", "read_file", "one", 0.25, "success"),
        ]
    else:
        assert result.metadata["kind"] == "permission_denied"
        assert timeline == ["approve"]


@pytest.mark.parametrize(("returned", "raised", "expected_kind"), [
    (ToolResult("one", "tool reported failure", True, {"kind": "fixture_error"}), None, "fixture_error"),
    (None, RuntimeError("tool raised"), "execution_error"),
    (ToolResult("wrong-id", "bad result"), None, "execution_error"),
])
def test_after_hook_reports_errors_and_survives_other_failing_hooks(tmp_path, caplog, returned, raised, expected_kind):
    def broken_hook(event):
        raise RuntimeError("private hook details")

    events = []
    tool = ReadFileTool()
    tool.execute = Mock(return_value=returned, side_effect=raised)
    registry = ToolRegistry()
    registry.register(tool)
    permissions = PermissionEngine([PermissionRule("read", "*", PermissionEffect.ALLOW)])
    executor = ToolExecutor(registry, permissions, ExecutionContext(tmp_path, permissions), hooks=(broken_hook, events.append))

    result = executor.execute(ToolCall("one", "read_file", {"path": "file.txt"}))

    tool.execute.assert_called_once()
    assert result.call_id == "one" and result.is_error
    assert result.metadata["kind"] == expected_kind
    assert [event.phase for event in events] == ["before_tool", "after_tool"]
    assert events[1].outcome == "error"
    assert caplog.text.count("Tool hook failed") == 2
    assert "private hook details" not in caplog.text
