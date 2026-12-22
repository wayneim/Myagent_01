"""Git observations use real scratch repos and scripted providers."""

import json
import shutil
import subprocess
from dataclasses import asdict
from unittest.mock import patch

import pytest

from myagent.cli.repl import main
from myagent.config import AgentConfig, ModelProfile
from myagent.core import Agent
from myagent.protocol import AssistantTurn, EventType, ToolCall, ToolResultsMessage, TurnEnd
from myagent.provider import ProviderError
from myagent.security.permissions import ApprovalHandler, PermissionEffect, PermissionEngine, PermissionRule
from myagent.tools.base import ExecutionContext
from myagent.tools.files import WriteFileTool
from myagent.tools.registry import ToolRegistry


def git(root, *args):
    return subprocess.run(
        ["git", "--no-optional-locks", *args], cwd=root, capture_output=True, check=True, timeout=10,
    ).stdout


@pytest.fixture
def repo(tmp_path):
    if not shutil.which("git"):
        pytest.skip("Git is not available")
    git(tmp_path, "init", "--quiet")
    git(tmp_path, "config", "core.autocrlf", "false")
    git(tmp_path, "config", "core.hooksPath", str(tmp_path / ".git" / "disabled-hooks"))
    git(tmp_path, "config", "commit.gpgsign", "false")
    git(tmp_path, "config", "user.name", "Fixture")
    git(tmp_path, "config", "user.email", "fixture@example.invalid")
    return tmp_path


def seed(repo, *names):
    for name in names:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"committed\n")
    git(repo, "add", "--", *names)
    git(repo, "commit", "--quiet", "-m", "fixture baseline")


class ScriptedProvider:
    def __init__(self, *steps):
        self.steps = iter(steps)

    def respond(self, system_prompt, messages, tool_definitions):
        step = next(self.steps)
        if isinstance(step, BaseException):
            raise step
        return step() if callable(step) else step


def make_agent(root, *steps, permissions=None, handler=None):
    policy = permissions or PermissionEngine([PermissionRule("*", "*", PermissionEffect.ALLOW)])
    tools = ToolRegistry()
    tools.register(WriteFileTool())
    return Agent(
        ScriptedProvider(*steps), tools, policy, ExecutionContext(root, policy), event_handler=handler,
    )


def write_turn(name, content):
    return AssistantTurn(tool_calls=(ToolCall("write", "write_file", {"path": name, "content": content}),))


def test_task_reports_existing_and_during_run_changes_without_touching_index(repo):
    names = ("existing.py", "file with 空格.py", "staged.py")
    seed(repo, *names)
    (repo / "existing.py").write_bytes(b"existing work\n")
    (repo / "staged.py").write_bytes(b"staged work\n")
    git(repo, "add", "--", "staged.py")
    (repo / "notes.txt").write_bytes(b"untracked before\n")
    index = (repo / ".git" / "index").read_bytes()

    def finish():
        (repo / "external.txt").write_bytes(b"not a file tool write\n")
        return AssistantTurn("done")

    agent = make_agent(repo, write_turn(names[1], "edited"), finish)
    response = agent.run("change one file")
    assert response.completed
    summary = response.git_changes
    assert summary.status == "available"
    assert summary.preexisting == ("existing.py", "notes.txt", "staged.py")
    assert summary.changed_during_run == ("external.txt", names[1])
    assert summary.agent_written == (names[1],)
    event = agent.session_store.get(response.session_id).events[-1]
    assert event.type is EventType.TASK_COMPLETED
    assert event.data["git_changes"] == asdict(summary)
    assert (repo / ".git" / "index").read_bytes() == index
    assert (repo / "existing.py").read_bytes() == b"existing work\n"
    assert (repo / "staged.py").read_bytes() == b"staged work\n"


def test_same_unstaged_m_status_detects_content_change_and_followup_gets_new_baseline(repo):
    seed(repo, "file.py")
    (repo / "file.py").write_bytes(b"before run\n")
    status = git(repo, "status", "--porcelain=v1")
    agent = make_agent(repo, write_turn("file.py", "during run\n"), AssistantTurn("done"), AssistantTurn("follow-up"))
    first = agent.run("continue editing")
    assert git(repo, "status", "--porcelain=v1") == status == b" M file.py\n"
    assert first.git_changes.preexisting == first.git_changes.changed_during_run == ("file.py",)
    second = agent.run("explain", session_id=first.session_id)
    assert second.git_changes.preexisting == ("file.py",)
    assert second.git_changes.changed_during_run == second.git_changes.agent_written == ()


def test_same_staged_and_unstaged_codes_detect_index_only_change_in_subdirectory(repo):
    seed(repo, "work/file.py", "outside.txt")
    path = repo / "work" / "file.py"
    path.write_bytes(b"old staged\n")
    git(repo, "add", "--", "work/file.py")
    path.write_bytes(b"same worktree throughout\n")
    (repo / "outside.txt").write_bytes(b"outside workspace\n")
    status = git(repo, "status", "--porcelain=v1")

    def update_index_only():
        path.write_bytes(b"different staged\n")
        git(repo, "add", "--", "work/file.py")
        path.write_bytes(b"same worktree throughout\n")
        return AssistantTurn("done")

    result = make_agent(repo / "work", update_index_only).run("observe")
    assert git(repo, "status", "--porcelain=v1") == status
    assert result.git_changes.preexisting == result.git_changes.changed_during_run == ("file.py",)
    assert result.git_changes.agent_written == ()


@pytest.mark.parametrize("outcome", [EventType.ERROR, EventType.TASK_CANCELLED, "step_limit"])
def test_failed_or_cancelled_run_still_reports_successful_writes_in_unborn_repo(repo, outcome):
    steps = [write_turn("new.txt", "written")]
    if outcome != "step_limit":
        steps.append(ProviderError("offline failure") if outcome is EventType.ERROR else KeyboardInterrupt())
    agent = make_agent(repo, *steps)
    result = agent.run("write then stop", max_steps=1 if outcome == "step_limit" else 20)
    assert not result.completed
    event = agent.session_store.get(result.session_id).events[-1]
    assert event.type is (EventType.ERROR if outcome == "step_limit" else outcome)
    assert result.git_changes.preexisting == ()
    assert result.git_changes.changed_during_run == result.git_changes.agent_written == ("new.txt",)


def test_truncated_turn_reports_earlier_writes_and_followup_preserves_the_completed_batch(repo):
    agent = make_agent(
        repo, write_turn("applied.txt", "written"),
        AssistantTurn(
            tool_calls=write_turn("unapplied.txt", "never written").tool_calls,
            end=TurnEnd.TRUNCATED,
        ),
        AssistantTurn("continued", end=TurnEnd.COMPLETE),
    )
    result = agent.run("write then observe")
    session = agent.session_store.get(result.session_id)
    assert not result.completed
    assert result.git_changes.changed_during_run == result.git_changes.agent_written == ("applied.txt",)
    assert session.events[-1].type is EventType.ERROR
    assert session.events[-1].data["git_changes"] == asdict(result.git_changes)
    assert not (repo / "unapplied.txt").exists()
    assert session.messages[-2].tool_calls[0].call_id == session.messages[-1].results[0].call_id
    assert agent.run("continue", session_id=result.session_id).completed


@pytest.mark.parametrize("turn", [
    AssistantTurn(" ", end=TurnEnd.COMPLETE),
    AssistantTurn("partial", end=TurnEnd.TRUNCATED),
    AssistantTurn(end=TurnEnd.TOOL_CALLS),
])
def test_json_cli_returns_failure_with_git_summary_for_unusable_turns(tmp_path, monkeypatch, capsys, turn):
    config = AgentConfig(tmp_path, ModelProfile("qwen", "fixture", "http://localhost"), "fixture")
    monkeypatch.setattr("sys.argv", ["myagent", "--json-events", "answer"])
    with (
        patch("myagent.cli.repl.AgentConfig.from_environment", return_value=config),
        patch("myagent.runtime.provider_registry.create", return_value=ScriptedProvider(turn)),
    ):
        assert main() == 1
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [event["type"] for event in events] == ["task_started", "error"]
    assert "git_changes" in events[-1]["data"]


def test_automatic_observation_does_not_prompt_or_include_paths_without_read_access(repo):
    seed(repo, "allowed.txt", "ask.txt", "private.txt", ".env")
    for name in ("allowed.txt", "ask.txt", "private.txt", ".env"):
        (repo / name).write_bytes(b"dirty\n")

    class UnexpectedApproval(ApprovalHandler):
        def approve(self, action, resource):
            pytest.fail("Automatic Git observations must never prompt")

    permissions = PermissionEngine([
        PermissionRule("read", "allowed.txt", PermissionEffect.ALLOW),
        PermissionRule("read", "private.txt", PermissionEffect.DENY),
        PermissionRule("read", ".env", PermissionEffect.ALLOW),
    ], UnexpectedApproval())
    result = make_agent(repo, AssistantTurn("done"), permissions=permissions).run("observe")
    assert result.git_changes.status == "partial"
    assert result.git_changes.preexisting == ("allowed.txt",)
    assert result.git_changes.changed_during_run == ()


def test_cancellation_while_delivering_tool_event_still_closes_declared_batch(repo):
    def handler(event):
        if event.type is EventType.TOOL_REQUESTED:
            raise KeyboardInterrupt()

    agent = make_agent(repo, write_turn("unwritten.txt", "never written"), handler=handler)
    result = agent.run("cancel before write")
    session = agent.session_store.get(result.session_id)
    assert session.events[-1].type is EventType.TASK_CANCELLED
    assert isinstance(session.messages[-1], ToolResultsMessage)
    assert session.messages[-1].results[0].call_id == "write"
    assert result.git_changes.changed_during_run == ()
    assert not (repo / "unwritten.txt").exists()


def test_non_git_workspace_can_still_report_confirmed_writes(tmp_path, monkeypatch):
    # Do not accidentally discover a Git repository in the test temp root's parents.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    result = make_agent(tmp_path, write_turn("new.txt", "written"), AssistantTurn("done")).run("write")
    assert result.completed and result.git_changes.status == "unavailable"
    assert result.git_changes.agent_written == ("new.txt",)


def test_observer_does_not_execute_configured_clean_filter(repo):
    seed(repo, "file.txt")
    (repo / ".gitattributes").write_bytes(b"file.txt filter=fixture\n")
    (repo / "file.txt").write_bytes(b"new\n")
    git(repo, "config", "filter.fixture.clean", "echo invoked > filter-invoked.txt; cat")
    git(repo, "config", "filter.fixture.required", "true")
    result = make_agent(repo, AssistantTurn("done")).run("observe")
    assert result.git_changes.status == "available"
    assert result.git_changes.preexisting == (".gitattributes", "file.txt")
    assert not (repo / "filter-invoked.txt").exists()


def test_missing_git_and_failed_final_snapshot_do_not_fail_task(repo, monkeypatch):
    from myagent.git_observation import GitObserver

    real_git = GitObserver._git
    attempts = 0

    def fail_second_snapshot(self, *args, **kwargs):
        nonlocal attempts
        if args[0] == "rev-parse":
            attempts += 1
            if attempts == 2:
                raise FileNotFoundError("fixture Git unavailable")
        return real_git(self, *args, **kwargs)

    (repo / "existing.txt").write_bytes(b"existing\n")
    monkeypatch.setattr(GitObserver, "_git", fail_second_snapshot)
    result = make_agent(repo, write_turn("new.txt", "written"), AssistantTurn("done")).run("write")
    assert result.completed and result.git_changes.status == "unavailable"
    assert result.git_changes.preexisting == ("existing.txt",)
    assert result.git_changes.changed_during_run == ()
    assert result.git_changes.agent_written == ("new.txt",)


@pytest.mark.parametrize("json_output", [False, True])
def test_cli_displays_summary_and_preserves_json_lines(repo, monkeypatch, capsys, json_output):
    config = AgentConfig(repo, ModelProfile("qwen", "fixture", "http://localhost"), "fixture")
    argv = ["myagent", "observe"] + (["--json-events"] if json_output else [])
    monkeypatch.setattr("sys.argv", argv)
    (repo / "existing.txt").write_bytes(b"existing\n")
    with (
        patch("myagent.cli.repl.AgentConfig.from_environment", return_value=config),
        patch("myagent.runtime.provider_registry.create", return_value=ScriptedProvider(AssistantTurn("done"))),
    ):
        assert main() == 0
    output = capsys.readouterr().out
    if json_output:
        events = [json.loads(line) for line in output.splitlines()]
        assert events[-1]["type"] == "task_completed"
        assert events[-1]["data"]["git_changes"]["preexisting"] == ["existing.txt"]
    else:
        assert "[Git 变更]" in output
        assert "任务前已有改动：1 项" in output and "运行期间观察到的变化：无" in output
