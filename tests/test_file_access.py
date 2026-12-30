"""Authorization checks use scratch files and recording approvals, never real APIs."""

from dataclasses import replace
from pathlib import Path

import pytest

from myagent.prompting import load_project_instructions
from myagent.protocol import ToolCall
from myagent.security.file_access import FileAccess, FileAccessDenied, FileTargetChangedError
from myagent.security.permissions import ApprovalHandler, PermissionEffect, PermissionEngine, PermissionRule
from myagent.security.workspace import WorkspaceResolver
from myagent.tools.base import ExecutionContext
from myagent.tools.executor import ToolExecutor
from myagent.tools.files import EditFileTool, GlobTool, GrepTool, ReadFileTool, WriteFileTool
from myagent.tools.patch import ApplyPatchTool
from myagent.tools.registry import ToolRegistry


class Approvals(ApprovalHandler):
    def __init__(self, on_approve=None, answer=True):
        self.calls = []
        self.on_approve = on_approve
        self.answer = answer

    def approve(self, action, resource):
        self.calls.append((action, resource))
        if self.on_approve:
            self.on_approve()
        return self.answer


def policy(*rules, approvals=None):
    return PermissionEngine([
        PermissionRule("read", "*", PermissionEffect.ALLOW),
        PermissionRule("edit", "*", PermissionEffect.ALLOW), *rules,
    ], approvals)


def executor(root, tool, permissions):
    registry = ToolRegistry()
    registry.register(tool)
    return ToolExecutor(registry, permissions, ExecutionContext(root, permissions))


def link_or_skip(link, target):
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"Symbolic link creation unavailable: {exc}")


def call_for(tool, path):
    args = {"path": path}
    if isinstance(tool, WriteFileTool):
        args["content"] = "overwritten"
    elif isinstance(tool, EditFileTool):
        args.update(old_string="private", new_string="changed")
    return ToolCall("call", tool.spec.name, args)


def test_policy_evaluation_does_not_prompt_and_group_deny_wins():
    approvals = Approvals()
    permissions = policy(
        PermissionRule("read", "*", PermissionEffect.ASK),
        PermissionRule("read", "private.txt", PermissionEffect.DENY), approvals=approvals,
    )
    assert permissions.evaluate("read", "alias.txt") is PermissionEffect.ASK
    assert permissions.evaluate_group("read", ["alias.txt", "private.txt"]) is PermissionEffect.DENY
    assert not permissions.check_group("read", ["alias.txt", "private.txt"], "alias.txt -> private.txt")
    assert approvals.calls == []


@pytest.mark.parametrize("tool", [ReadFileTool(), WriteFileTool(), EditFileTool()])
@pytest.mark.parametrize("spelling", ["relative", "absolute", "dotted", "parent", "link"])
@pytest.mark.parametrize("absolute_rule", [False, True])
def test_real_target_deny_cannot_be_bypassed(tmp_path, tool, spelling, absolute_rule):
    private = tmp_path / "private.txt"
    private.write_text("private contents", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    value = {
        "relative": "private.txt", "absolute": str(private), "dotted": "./private.txt",
        "parent": "sub/../private.txt", "link": "alias.txt",
    }[spelling]
    if spelling == "link":
        link_or_skip(tmp_path / "alias.txt", private)
    approvals = Approvals()
    permissions = policy(
        PermissionRule(tool.spec.action, "*", PermissionEffect.ASK),
        PermissionRule(tool.spec.action, str(private) if absolute_rule else "private.txt", PermissionEffect.DENY), approvals=approvals,
    )
    result = executor(tmp_path, tool, permissions).execute(call_for(tool, value))
    assert result.is_error and result.metadata["kind"] == "permission_denied"
    assert "private contents" not in result.content
    assert private.read_text(encoding="utf-8") == "private contents"
    assert approvals.calls == []


@pytest.mark.parametrize("spelling", ["alias.txt", "./alias.txt", "absolute"])
@pytest.mark.parametrize("absolute_rule", [False, True])
def test_declared_alias_deny_is_not_lost_when_target_is_allowed(tmp_path, spelling, absolute_rule):
    (tmp_path / "public.txt").write_text("visible through public only", encoding="utf-8")
    alias = tmp_path / "alias.txt"
    link_or_skip(alias, tmp_path / "public.txt")
    permissions = policy(PermissionRule("read", str(alias) if absolute_rule else "alias.txt", PermissionEffect.DENY))
    value = str(alias) if spelling == "absolute" else spelling
    result = executor(tmp_path, ReadFileTool(), permissions).execute(call_for(ReadFileTool(), value))
    assert result.is_error
    assert "visible through public only" not in result.content


@pytest.mark.parametrize("tool", [ReadFileTool(), WriteFileTool(), EditFileTool()])
def test_direct_file_tool_call_also_checks_permissions(tmp_path, tool):
    (tmp_path / "private.txt").write_text("private contents", encoding="utf-8")
    permissions = policy(PermissionRule(tool.spec.action, "private.txt", PermissionEffect.DENY))
    call = call_for(tool, "private.txt")
    result = tool.execute(call.call_id, call.arguments, ExecutionContext(tmp_path, permissions))
    assert result.is_error
    assert "private contents" not in result.content
    assert (tmp_path / "private.txt").read_text(encoding="utf-8") == "private contents"


def test_patch_checks_entire_batch_for_deny_before_prompting(tmp_path):
    approvals = Approvals()
    permissions = policy(
        PermissionRule("edit", "*", PermissionEffect.ASK),
        PermissionRule("edit", "private.txt", PermissionEffect.DENY), approvals=approvals,
    )
    result = executor(tmp_path, ApplyPatchTool(), permissions).execute(ToolCall("patch", "apply_patch", {"operations": [
        {"kind": "write", "path": "new/first.txt", "content": "first"},
        {"kind": "write", "path": str(tmp_path / "private.txt"), "content": "second"},
    ]}))
    assert result.is_error
    assert list(tmp_path.iterdir()) == []
    assert approvals.calls == []


@pytest.mark.parametrize("direct", [False, True])
def test_patch_same_target_aliases_prompt_once_per_call(tmp_path, direct):
    target = tmp_path / "target.txt"
    target.write_text("old", encoding="utf-8")
    link_or_skip(tmp_path / "alias.txt", target)
    approvals = Approvals()
    permissions = policy(PermissionRule("edit", "*", PermissionEffect.ASK), approvals=approvals)
    args = {"operations": [
        {"kind": "write", "path": str(target), "content": "one"},
        {"kind": "edit", "path": "alias.txt", "old_string": "one", "new_string": "two"},
    ]}
    tool = ApplyPatchTool()
    run = executor(tmp_path, tool, permissions)
    for index in range(2):
        result = (tool.execute(str(index), args, run.context) if direct
                  else run.execute(ToolCall(str(index), tool.spec.name, args)))
        assert not result.is_error
        assert len(approvals.calls) == index + 1
        assert target.read_text(encoding="utf-8") == "two"
    assert "alias.txt" in approvals.calls[0][1]
    assert "target.txt" in approvals.calls[0][1]
    assert run.context.file_access is None


def test_distinct_patch_files_each_require_approval_and_rejection_writes_nothing(tmp_path):
    approvals = Approvals(answer=False)
    permissions = policy(PermissionRule("edit", "*", PermissionEffect.ASK), approvals=approvals)
    result = executor(tmp_path, ApplyPatchTool(), permissions).execute(ToolCall("patch", "apply_patch", {"operations": [
        {"kind": "write", "path": "first.txt", "content": "first"},
        {"kind": "write", "path": "second.txt", "content": "second"},
    ]}))
    assert result.is_error
    assert list(tmp_path.iterdir()) == []
    assert len(approvals.calls) == 1


@pytest.mark.parametrize("tool", [ReadFileTool(), WriteFileTool()])
def test_link_retargeted_during_approval_is_not_read_or_written(tmp_path, tool):
    original = tmp_path / "original.txt"
    private = tmp_path / "private.txt"
    original.write_text("original", encoding="utf-8")
    private.write_text("private secret", encoding="utf-8")
    alias = tmp_path / "alias.txt"
    link_or_skip(alias, original)

    def retarget():
        alias.unlink()
        alias.symlink_to(private)

    approvals = Approvals(on_approve=retarget)
    permissions = policy(
        PermissionRule(tool.spec.action, "*", PermissionEffect.ASK),
        PermissionRule(tool.spec.action, "private.txt", PermissionEffect.DENY), approvals=approvals,
    )
    result = executor(tmp_path, tool, permissions).execute(call_for(tool, "alias.txt"))
    assert result.is_error and "target changed" in result.content.lower()
    assert "private secret" not in result.content
    assert original.read_text(encoding="utf-8") == "original"
    assert private.read_text(encoding="utf-8") == "private secret"
    assert len(approvals.calls) == 1


@pytest.mark.parametrize("tool,args", [
    (GlobTool(), {"pattern": "*.txt"}), (GrepTool(), {"pattern": "MARKER", "glob": "*.txt"}),
])
def test_search_filters_aliases_of_denied_targets(tmp_path, tool, args):
    (tmp_path / "private.txt").write_text("MARKER private secret", encoding="utf-8")
    (tmp_path / "public.txt").write_text("MARKER public", encoding="utf-8")
    link_or_skip(tmp_path / "alias.txt", tmp_path / "private.txt")
    permissions = policy(PermissionRule("read", "private.txt", PermissionEffect.DENY))
    result = executor(tmp_path, tool, permissions).execute(ToolCall("search", tool.spec.name, args))
    assert not result.is_error
    assert "public" in result.content
    assert "private" not in result.content
    assert "alias.txt" not in result.content


def test_glob_lists_sensitive_names_without_reading_and_respects_list_deny(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("fixture", encoding="utf-8")
    (tmp_path / ".env.local").write_text("fixture", encoding="utf-8")
    approvals = Approvals(answer=False)
    permissions = policy(PermissionRule("list", ".env.local", PermissionEffect.DENY), approvals=approvals)
    monkeypatch.setattr(Path, "open", lambda *args, **kwargs: pytest.fail("Unexpected file open"))
    result = executor(tmp_path, GlobTool(), permissions).execute(ToolCall("list", "glob", {"pattern": "**/*"}))
    assert result.content == ".env"
    assert approvals.calls == []


@pytest.mark.parametrize("direct", [True, False])
def test_sensitive_read_requires_approval_each_call(tmp_path, monkeypatch, direct):
    target = tmp_path / ".env"
    target.write_text("FIXTURE=value", encoding="utf-8")
    approvals = Approvals()
    permissions = policy(approvals=approvals)
    tool = ReadFileTool()
    runner = executor(tmp_path, tool, permissions)
    context = ExecutionContext(tmp_path, permissions)
    reads = []
    original = Path.read_bytes

    def record_read(path):
        reads.append(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", record_read)
    for index, path in enumerate(("./.env", str(target))):
        approvals.answer = index == 0
        call = ToolCall(str(index), "read_file", {"path": path})
        result = tool.execute(call.call_id, call.arguments, context) if direct else runner.execute(call)
        assert result.is_error == (index == 1)
        assert ("FIXTURE=value" in result.content) == (index == 0)
    assert reads == [target]
    assert len(approvals.calls) == 2
    assert all("发送给当前模型" in display for _, display in approvals.calls)


def test_sensitive_read_deny_wins_before_approval(tmp_path):
    (tmp_path / ".env").write_text("fixture", encoding="utf-8")
    approvals = Approvals()
    permissions = policy(PermissionRule("read", ".env", PermissionEffect.DENY), approvals=approvals)
    result = executor(tmp_path, ReadFileTool(), permissions).execute(ToolCall("one", "read_file", {"path": ".env"}))
    assert result.metadata["kind"] == "permission_denied"
    assert approvals.calls == []


def test_sensitive_alias_rechecked_after_approval(tmp_path):
    target = tmp_path / ".env"
    target.write_text("fixture", encoding="utf-8")
    alias = tmp_path / "alias.txt"
    link_or_skip(alias, target)
    other = tmp_path / "other.txt"
    other.write_text("other", encoding="utf-8")

    def retarget():
        alias.unlink()
        alias.symlink_to(other)

    approvals = Approvals(on_approve=retarget)
    permissions = policy(approvals=approvals)
    result = executor(tmp_path, ReadFileTool(), permissions).execute(ToolCall("one", "read_file", {"path": alias.name}))
    assert result.is_error and "target changed" in result.content.lower()
    assert len(approvals.calls) == 1
    assert "alias.txt -> .env" in approvals.calls[0][1]


@pytest.mark.parametrize("tool,args", [
    (GlobTool(), {"pattern": "*.txt"}), (GrepTool(), {"pattern": "MARKER", "glob": "*.txt"}),
])
def test_search_same_target_aliases_approve_once_and_do_not_reuse_across_calls(tmp_path, tool, args):
    (tmp_path / "target.txt").write_text("MARKER public", encoding="utf-8")
    link_or_skip(tmp_path / "alias.txt", tmp_path / "target.txt")
    approvals = Approvals()
    permissions = policy(PermissionRule("read", "*", PermissionEffect.ASK), approvals=approvals)
    # Direct search execution exercises per-result checks, independently of the
    # executor's separate authorization for the search expression itself.
    context = ExecutionContext(tmp_path, permissions)
    for index in range(2):
        result = tool.execute(str(index), args, context)
        assert not result.is_error
        assert "target.txt" in result.content and "alias.txt" in result.content
        assert len(approvals.calls) == index + 1


def test_new_denied_alias_cannot_reuse_previous_target_approval(tmp_path):
    (tmp_path / "target.txt").write_text("public", encoding="utf-8")
    link_or_skip(tmp_path / "alias.txt", tmp_path / "target.txt")
    approvals = Approvals()
    permissions = policy(
        PermissionRule("read", "*", PermissionEffect.ASK),
        PermissionRule("read", "alias.txt", PermissionEffect.DENY), approvals=approvals,
    )
    access = FileAccess(WorkspaceResolver(tmp_path), permissions)
    assert access.resolve("read", "target.txt") == tmp_path / "target.txt"
    with pytest.raises(FileAccessDenied):
        access.resolve("read", "./alias.txt")
    assert len(approvals.calls) == 1


def test_project_instructions_share_grouped_authorization(tmp_path):
    (tmp_path / "instructions.txt").write_text("project rules", encoding="utf-8")
    link_or_skip(tmp_path / "AGENTS.md", tmp_path / "instructions.txt")
    approvals = Approvals()
    permissions = policy(PermissionRule("read", "*", PermissionEffect.ASK), approvals=approvals)
    resolver = WorkspaceResolver(tmp_path)
    assert load_project_instructions(resolver, permissions) == "project rules"
    assert len(approvals.calls) == 1
    assert "AGENTS.md" in approvals.calls[0][1] and "instructions.txt" in approvals.calls[0][1]
    assert load_project_instructions(resolver, permissions) == "project rules"
    assert len(approvals.calls) == 2


def test_file_resource_hook_works_for_new_tool_names(tmp_path):
    class CustomReader(ReadFileTool):
        spec = replace(ReadFileTool.spec, name="custom_reader")

    (tmp_path / "private.txt").write_text("private secret", encoding="utf-8")
    permissions = policy(PermissionRule("read", "private.txt", PermissionEffect.DENY))
    tool = CustomReader()
    result = executor(tmp_path, tool, permissions).execute(call_for(tool, str(tmp_path / "private.txt")))
    assert result.is_error and result.metadata["kind"] == "permission_denied"


def test_new_ask_alias_is_not_autoapproved_by_an_earlier_allow(tmp_path):
    (tmp_path / "target.txt").write_text("public", encoding="utf-8")
    link_or_skip(tmp_path / "alias.txt", tmp_path / "target.txt")
    approvals = Approvals()
    permissions = policy(PermissionRule("read", "alias.txt", PermissionEffect.ASK), approvals=approvals)
    access = FileAccess(WorkspaceResolver(tmp_path), permissions)
    access.resolve("read", "target.txt")
    assert approvals.calls == []
    access.resolve("read", "alias.txt")
    assert len(approvals.calls) == 1


def test_earlier_ask_alias_does_not_change_direct_target_policy(tmp_path, monkeypatch):
    target = tmp_path / "target.txt"
    target.write_text("public", encoding="utf-8")
    resolver = WorkspaceResolver(tmp_path)
    resolve = resolver.resolve
    # Simulate a link's resolved target even on hosts that cannot create symlinks.
    monkeypatch.setattr(resolver, "resolve", lambda value: resolve("target.txt" if value == "alias.txt" else value))
    approvals = Approvals()
    permissions = policy(PermissionRule("read", "alias.txt", PermissionEffect.ASK), approvals=approvals)
    access = FileAccess(resolver, permissions)

    evaluated = []
    evaluate_group = permissions.evaluate_group

    def record_evaluation(action, resources, **kwargs):
        effect = evaluate_group(action, resources, **kwargs)
        evaluated.append((list(resources), effect))
        return effect

    monkeypatch.setattr(permissions, "evaluate_group", record_evaluation)
    assert access.resolve("read", "alias.txt") == target
    assert access.resolve("read", "target.txt") == target
    assert evaluated == [
        (["alias.txt", "target.txt"], PermissionEffect.ASK),
        (["target.txt"], PermissionEffect.ALLOW),
    ]
    assert len(approvals.calls) == 1


def test_read_approval_cannot_be_reused_as_edit_approval(tmp_path):
    approvals = Approvals()
    permissions = PermissionEngine([], approvals)
    access = FileAccess(WorkspaceResolver(tmp_path), permissions)
    access.resolve("read", "file.txt")
    access.resolve("edit", "file.txt")
    assert approvals.calls == [("read", "file.txt"), ("edit", "file.txt")]


def test_each_distinct_file_in_patch_is_approved_once(tmp_path):
    approvals = Approvals()
    permissions = policy(PermissionRule("edit", "*", PermissionEffect.ASK), approvals=approvals)
    result = executor(tmp_path, ApplyPatchTool(), permissions).execute(ToolCall("patch", "apply_patch", {"operations": [
        {"kind": "write", "path": "first.txt", "content": "first"},
        {"kind": "write", "path": "second.txt", "content": "second"},
    ]}))
    assert not result.is_error
    assert approvals.calls == [("edit", "first.txt"), ("edit", "second.txt")]


@pytest.mark.parametrize("tool,args", [(GlobTool(), {"pattern": "*"}), (GrepTool(), {"pattern": "MARKER", "glob": "*"})])
def test_executor_preserves_search_expression_authorization(tmp_path, tool, args):
    (tmp_path / "public.txt").write_text("MARKER", encoding="utf-8")
    # Matches the literal search expression '*', rather than all file names.
    permissions = policy(PermissionRule("read", "[*]", PermissionEffect.DENY))
    result = executor(tmp_path, tool, permissions).execute(ToolCall("search", tool.spec.name, args))
    assert result.is_error and result.metadata["kind"] == "permission_denied"
    assert "MARKER" not in result.content


def test_instruction_link_changed_during_approval_is_rejected(tmp_path):
    (tmp_path / "original.txt").write_text("project rules", encoding="utf-8")
    (tmp_path / "private.txt").write_text("secret instructions", encoding="utf-8")
    alias = tmp_path / "AGENTS.md"
    link_or_skip(alias, tmp_path / "original.txt")

    def retarget():
        alias.unlink()
        alias.symlink_to(tmp_path / "private.txt")

    approvals = Approvals(on_approve=retarget)
    permissions = policy(PermissionRule("read", "*", PermissionEffect.ASK), approvals=approvals)
    with pytest.raises(FileTargetChangedError):
        load_project_instructions(WorkspaceResolver(tmp_path), permissions)
    assert len(approvals.calls) == 1


def test_specific_relative_allow_does_not_start_prompting_for_generated_absolute_names(tmp_path):
    approvals = Approvals(answer=False)
    permissions = PermissionEngine([PermissionRule("read", "file.txt", PermissionEffect.ALLOW)], approvals)
    access = FileAccess(WorkspaceResolver(tmp_path), permissions)
    assert access.resolve("read", "file.txt") == tmp_path / "file.txt"
    assert approvals.calls == []


def test_absolute_ask_rule_applies_to_relative_access(tmp_path):
    approvals = Approvals()
    permissions = policy(PermissionRule("read", str(tmp_path / "file.txt"), PermissionEffect.ASK), approvals=approvals)
    access = FileAccess(WorkspaceResolver(tmp_path), permissions)
    access.resolve("read", "file.txt")
    assert len(approvals.calls) == 1


@pytest.mark.parametrize("rule_spelling", ["plain", "dotted", "absolute", "glob"])
def test_equivalent_file_spellings_share_explicit_allow(tmp_path, rule_spelling):
    target = tmp_path / "file.txt"
    pattern = {
        "plain": "file.txt", "dotted": "./file.txt", "absolute": str(target), "glob": "./*.txt",
    }[rule_spelling]
    approvals = Approvals(answer=False)
    permissions = PermissionEngine([
        PermissionRule("read", "*", PermissionEffect.ASK),
        PermissionRule("read", pattern, PermissionEffect.ALLOW),
    ], approvals)
    (tmp_path / "sub").mkdir()
    target.write_text("fixture", encoding="utf-8")
    for spelling in ("file.txt", "./file.txt", "sub/../file.txt", str(target)):
        assert FileAccess(WorkspaceResolver(tmp_path), permissions).resolve("read", spelling) == target
    assert approvals.calls == []


def test_normalized_denied_alias_and_allowed_target_are_checked_separately(tmp_path):
    target = tmp_path / "target.txt"
    alias = tmp_path / "alias.txt"
    target.write_text("fixture", encoding="utf-8")
    link_or_skip(alias, target)
    approvals = Approvals()
    permissions = policy(
        PermissionRule("read", "./alias.txt", PermissionEffect.DENY),
        PermissionRule("read", str(alias), PermissionEffect.ALLOW),
        approvals=approvals,
    )
    for spelling in ("alias.txt", "./alias.txt", str(alias)):
        with pytest.raises(FileAccessDenied):
            FileAccess(WorkspaceResolver(tmp_path), permissions).resolve("read", spelling)
    assert FileAccess(WorkspaceResolver(tmp_path), permissions).resolve("read", "target.txt") == target
    assert approvals.calls == []


@pytest.mark.parametrize("action", ["read", "edit"])
def test_denied_ask_is_reused_for_equivalent_names_within_call(tmp_path, action):
    approvals = Approvals(answer=False)
    permissions = PermissionEngine([], approvals)
    access = FileAccess(WorkspaceResolver(tmp_path), permissions)
    for value in ("file.txt", "./file.txt", str(tmp_path / "file.txt")):
        with pytest.raises(FileAccessDenied):
            access.resolve(action, value)
    assert len(approvals.calls) == 1


def test_denied_ask_is_not_overridden_by_later_allowed_alias(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("fixture", encoding="utf-8")
    link_or_skip(tmp_path / "ask.txt", target)
    approvals = Approvals(answer=False)
    permissions = policy(PermissionRule("read", "ask.txt", PermissionEffect.ASK), approvals=approvals)
    access = FileAccess(WorkspaceResolver(tmp_path), permissions)
    with pytest.raises(FileAccessDenied):
        access.resolve("read", "ask.txt")
    with pytest.raises(FileAccessDenied):
        access.resolve("read", "target.txt")
    assert len(approvals.calls) == 1


def test_denied_ask_does_not_leak_to_new_call_or_other_action(tmp_path):
    approvals = Approvals(answer=False)
    permissions = PermissionEngine([], approvals)
    access = FileAccess(WorkspaceResolver(tmp_path), permissions)
    with pytest.raises(FileAccessDenied):
        access.resolve("read", "file.txt")
    approvals.answer = True
    assert access.resolve("edit", "file.txt") == tmp_path / "file.txt"
    fresh = FileAccess(WorkspaceResolver(tmp_path), permissions)
    assert fresh.resolve("read", "file.txt") == tmp_path / "file.txt"
    assert [action for action, _ in approvals.calls] == ["read", "edit", "read"]


def test_missing_approval_response_is_denied_and_remembered(tmp_path):
    approvals = Approvals(answer=None)
    access = FileAccess(WorkspaceResolver(tmp_path), PermissionEngine([], approvals))
    for name in ("file.txt", "./file.txt"):
        with pytest.raises(FileAccessDenied):
            access.resolve("read", name)
    assert len(approvals.calls) == 1


@pytest.mark.parametrize("tool,args", [
    (GlobTool(), {"pattern": "*.txt"}), (GrepTool(), {"pattern": "MARKER", "glob": "*.txt"}),
])
def test_search_remembers_rejection_for_all_aliases_but_reasks_next_call(tmp_path, tool, args):
    target = tmp_path / "target.txt"
    target.write_text("MARKER fixture", encoding="utf-8")
    link_or_skip(tmp_path / "alias.txt", target)
    approvals = Approvals(answer=False)
    permissions = policy(PermissionRule("read", "*", PermissionEffect.ASK), approvals=approvals)
    execution_context = ExecutionContext(tmp_path, permissions)
    for index in range(2):
        result = tool.execute(str(index), args, execution_context)
        assert not result.is_error and result.content == ""
        assert len(approvals.calls) == index + 1


def test_absolute_deny_on_new_alias_still_wins_over_cached_approval(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("fixture", encoding="utf-8")
    alias = tmp_path / "alias.txt"
    link_or_skip(alias, target)
    approvals = Approvals()
    permissions = policy(
        PermissionRule("read", "*", PermissionEffect.ASK),
        PermissionRule("read", str(alias), PermissionEffect.DENY), approvals=approvals,
    )
    access = FileAccess(WorkspaceResolver(tmp_path), permissions)
    access.resolve("read", "target.txt")
    with pytest.raises(FileAccessDenied):
        access.resolve("read", "./alias.txt")
    assert len(approvals.calls) == 1
