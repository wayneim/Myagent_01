import json
from unittest.mock import MagicMock, patch

import pytest

from myagent.cli.repl import main
from myagent.config import AgentConfig, ModelProfile
from myagent.protocol import AgentResponse, AssistantTurn, ToolCall


def config(tmp_path):
    return AgentConfig(tmp_path, ModelProfile('minimax', 'fixture', 'http://localhost'), 'fixture-key')


def test_repl_continues_one_session_until_new_command(monkeypatch, tmp_path):
    agent = MagicMock()
    agent.new_session.side_effect = [MagicMock(session_id='first'), MagicMock(session_id='second')]
    prompts = iter(['first task', 'followup', ':new', 'fresh task', ':quit'])
    monkeypatch.setattr('sys.argv', ['myagent'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))
    with patch('myagent.cli.repl.AgentConfig.from_environment', return_value=config(tmp_path)), patch('myagent.cli.repl.build_agent', return_value=agent):
        assert main() == 0
    assert [call.kwargs['session_id'] for call in agent.run.call_args_list] == ['first', 'first', 'second']


def test_one_shot_failure_returns_nonzero_status(monkeypatch, tmp_path):
    agent = MagicMock()
    agent.run.return_value = AgentResponse('step limit', False)
    monkeypatch.setattr('sys.argv', ['myagent', 'task'])
    with patch('myagent.cli.repl.AgentConfig.from_environment', return_value=config(tmp_path)), patch('myagent.cli.repl.build_agent', return_value=agent):
        assert main() == 1


def test_json_startup_error_is_structured(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr('sys.argv', ['myagent', '--json-events', 'task'])
    with patch('myagent.cli.repl.AgentConfig.from_environment', return_value=config(tmp_path)), patch('myagent.cli.repl.build_agent', side_effect=ValueError('Missing key')):
        assert main() == 2
    output = json.loads(capsys.readouterr().out)
    assert output == {'type': 'error', 'data': {'message': 'Missing key'}}


@pytest.mark.parametrize('json_mode,mode,stdin_tty,stderr_tty,answer,asked,allowed', [
    (True, 'auto', True, True, 'y', False, False),
    (True, 'interactive', True, True, 'yes', True, True),
    (True, 'interactive', True, True, 'n', True, False),
    (True, 'interactive', True, True, EOFError(), True, False),
    (True, 'interactive', False, True, 'y', False, False),
    (True, 'interactive', True, False, 'y', False, False),
    (True, 'deny', True, True, 'y', False, False),
    (False, 'auto', True, True, 'y', True, True),
    (False, 'auto', False, True, 'y', False, False),
    (False, 'interactive', True, True, 'y', True, True),
    (False, 'deny', True, True, 'y', False, False),
])
def test_cli_approval_modes_with_real_file_tool(
    monkeypatch, tmp_path, capsys, json_mode, mode, stdin_tty, stderr_tty, answer, asked, allowed,
):
    args = ['myagent', '--approval-mode', mode, 'write a file']
    if json_mode:
        args.append('--json-events')
    monkeypatch.setattr('sys.argv', args)
    provider = MagicMock()
    provider.respond.side_effect = [
        AssistantTurn(tool_calls=(ToolCall('write-1', 'write_file', {'path': 'result.txt', 'content': 'approved'}),)),
        AssistantTurn('finished'),
    ]
    with (
        patch('myagent.cli.repl.AgentConfig.from_environment', return_value=config(tmp_path)),
        patch('myagent.runtime.provider_registry.create', return_value=provider),
        patch('myagent.cli.repl.sys.stdin.isatty', return_value=stdin_tty),
        patch('myagent.cli.repl.sys.stderr.isatty', return_value=stderr_tty),
        patch('builtins.input') as read,
    ):
        if isinstance(answer, Exception):
            read.side_effect = answer
        else:
            read.return_value = answer
        assert main() == 0
        assert read.call_count == int(asked)
        if asked:
            read.assert_called_once_with()  # The prompt must not be printed by input() to stdout.
    output = capsys.readouterr()
    assert ('Permission required: edit result.txt' in output.err) == asked
    assert ('Allow this action? [y/N]' in output.err) == asked
    target = tmp_path / 'result.txt'
    assert target.exists() == allowed
    if allowed:
        assert target.read_text(encoding='utf-8') == 'approved'
    if json_mode:
        events = [json.loads(line) for line in output.out.splitlines()]
        result = next(event for event in events if event['type'] == 'tool_completed')
        assert result['data']['is_error'] == (not allowed)
        if not allowed:
            assert 'Permission denied' in result['data']['content']


def test_json_terminal_approval_is_one_time(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr('sys.argv', ['myagent', '--json-events', '--approval-mode', 'interactive', 'write files'])
    provider = MagicMock()
    provider.respond.side_effect = [
        AssistantTurn(tool_calls=tuple(
            ToolCall(name, 'write_file', {'path': name, 'content': name})
            for name in ('first.txt', 'second.txt')
        )),
        AssistantTurn('finished'),
    ]
    with (
        patch('myagent.cli.repl.AgentConfig.from_environment', return_value=config(tmp_path)),
        patch('myagent.runtime.provider_registry.create', return_value=provider),
        patch('myagent.cli.repl.sys.stdin.isatty', return_value=True),
        patch('myagent.cli.repl.sys.stderr.isatty', return_value=True),
        patch('builtins.input', side_effect=['y', 'n']) as read,
    ):
        assert main() == 0
        assert read.call_count == 2
    assert (tmp_path / 'first.txt').exists()
    assert not (tmp_path / 'second.txt').exists()
    output = capsys.readouterr()
    assert output.err.count('Permission required:') == 2
    results = [json.loads(line)['data'] for line in output.out.splitlines() if json.loads(line)['type'] == 'tool_completed']
    assert [result['is_error'] for result in results] == [False, True]


def test_json_default_approval_denial_still_allows_reads(monkeypatch, tmp_path, capsys):
    (tmp_path / 'source.txt').write_text('readable', encoding='utf-8')
    monkeypatch.setattr('sys.argv', ['myagent', '--json-events', 'read a file'])
    provider = MagicMock()
    provider.respond.side_effect = [
        AssistantTurn(tool_calls=(ToolCall('read-1', 'read_file', {'path': 'source.txt'}),)),
        AssistantTurn('finished'),
    ]
    with (
        patch('myagent.cli.repl.AgentConfig.from_environment', return_value=config(tmp_path)),
        patch('myagent.runtime.provider_registry.create', return_value=provider),
        patch('builtins.input', side_effect=AssertionError('Must not read input')),
    ):
        assert main() == 0
    output = capsys.readouterr()
    assert output.err == ''
    result = next(json.loads(line)['data'] for line in output.out.splitlines() if json.loads(line)['type'] == 'tool_completed')
    assert not result['is_error']
    assert 'readable' in result['content']


@pytest.mark.parametrize("flags", [[], ["--verbose-tools"], ["--json-events"], ["--json-events", "--verbose-tools"]])
@pytest.mark.parametrize("size", [10, 30_000])
def test_read_display_preserves_model_input(monkeypatch, tmp_path, capsys, flags, size):
    body = "private-text-" + "x" * size
    (tmp_path / "source.txt").write_text(f"first\n{body}\nlast", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["myagent", *flags, "read"])
    provider = MagicMock()
    provider.respond.side_effect = [
        AssistantTurn(tool_calls=(ToolCall("one", "read_file", {
            "path": "source.txt", "start_line": 2, "end_line": 2,
        }),)),
        AssistantTurn("finished"),
    ]
    with (
        patch("myagent.cli.repl.AgentConfig.from_environment", return_value=config(tmp_path)),
        patch("myagent.runtime.provider_registry.create", return_value=provider),
    ):
        assert main() == 0

    result = provider.respond.call_args.args[1][-2].results[0]
    assert "2: private-text-" in result.content
    assert "first" not in result.content and "last" not in result.content
    truncated = size > config(tmp_path).max_tool_output_chars
    assert result.metadata["truncated"] == truncated
    output = capsys.readouterr().out
    if "--json-events" in flags:
        events = [json.loads(line) for line in output.splitlines()]
        data = next(event["data"] for event in events if event["type"] == "tool_completed")
        assert data == {
            "name": "read_file", "call_id": "one", "is_error": False,
            "content": result.content, "metadata": result.metadata,
        }
    else:
        summary = output.splitlines()[0]
        assert summary.startswith("[read_file] 成功  source.txt  第 2–2 行")
        assert ("工具结果已截断" in summary) == truncated
        if "--verbose-tools" in flags:
            assert result.content in output
        else:
            assert "private-text-" not in output and "sha256=" not in output
            assert ("正文已省略" in summary) == (not truncated)


def test_text_summary_search_and_errors(monkeypatch, tmp_path, capsys):
    (tmp_path / "source.txt").write_text("match one\nmatch two", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["myagent", "--approval-mode", "deny", "inspect"])
    provider = MagicMock()
    provider.respond.side_effect = [
        AssistantTurn(tool_calls=(
            ToolCall("a", "grep", {"pattern": "match"}),
            ToolCall("b", "glob", {"pattern": "*.txt"}),
            ToolCall("c", "read_file", {"path": "missing.txt"}),
            ToolCall("d", "write_file", {"path": "new.txt", "content": "blocked"}),
        )),
        AssistantTurn("finished"),
    ]
    with (
        patch("myagent.cli.repl.AgentConfig.from_environment", return_value=config(tmp_path)),
        patch("myagent.runtime.provider_registry.create", return_value=provider),
    ):
        assert main() == 0
    output = capsys.readouterr().out
    assert "[grep] 成功  2 条匹配" in output and "match one" not in output
    assert "[glob] 成功  1 个文件" in output and "source.txt" not in output
    assert "[read_file] 失败" in output and "missing.txt" in output
    assert "[write_file] 失败" in output and "Permission denied" in output
    assert not (tmp_path / "new.txt").exists()


def test_tool_hook_logs_stderr_alongside_json_events(monkeypatch, tmp_path, capsys):
    (tmp_path / 'source.txt').write_text('fixture contents', encoding='utf-8')
    monkeypatch.setattr('sys.argv', ['myagent', '--json-events', '--log-tools', 'read and write files'])
    provider = MagicMock()
    provider.respond.side_effect = [
        AssistantTurn(tool_calls=(
            ToolCall('read-1', 'read_file', {'path': 'source.txt'}),
            ToolCall('write-1', 'write_file', {'path': 'out.txt', 'content': 'denied'}),
        )),
        AssistantTurn('finished'),
    ]
    with (
        patch('myagent.cli.repl.AgentConfig.from_environment', return_value=config(tmp_path)),
        patch('myagent.runtime.provider_registry.create', return_value=provider),
    ):
        assert main() == 0

    output = capsys.readouterr()
    events = [json.loads(line) for line in output.out.splitlines()]
    results = [event['data'] for event in events if event['type'] == 'tool_completed']
    assert [(result['call_id'], result['is_error']) for result in results] == [('read-1', False), ('write-1', True)]
    before, after = output.err.splitlines()
    assert before == "[before_tool] 'read_file' call_id='read-1'"
    assert after.startswith("[after_tool] 'read_file' call_id='read-1' outcome=success duration=")
    assert after.endswith('ms')
    assert 'source.txt' not in output.err and 'fixture contents' not in output.err
    assert not (tmp_path / 'out.txt').exists()


def test_json_still_requires_one_shot_task(monkeypatch, capsys):
    monkeypatch.setattr('sys.argv', ['myagent', '--json-events', '--approval-mode', 'interactive'])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert 'requires a one-shot task' in capsys.readouterr().err


@pytest.mark.parametrize("mode,approved", [("auto", False), ("interactive", True)])
def test_json_sensitive_read_requires_terminal_confirmation(monkeypatch, tmp_path, capsys, mode, approved):
    (tmp_path / ".env").write_text("FIXTURE=value", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["myagent", "--json-events", "--approval-mode", mode, "read config"])
    provider = MagicMock()
    provider.respond.side_effect = [
        AssistantTurn(tool_calls=(ToolCall("one", "read_file", {"path": ".env"}),)),
        AssistantTurn("finished"),
    ]
    with (
        patch("myagent.cli.repl.AgentConfig.from_environment", return_value=config(tmp_path)),
        patch("myagent.runtime.provider_registry.create", return_value=provider),
        patch("myagent.cli.repl.sys.stdin.isatty", return_value=True),
        patch("myagent.cli.repl.sys.stderr.isatty", return_value=True),
        patch("builtins.input", return_value="y") as read,
    ):
        assert main() == 0
    output = capsys.readouterr()
    events = [json.loads(line) for line in output.out.splitlines()]
    result = next(event["data"] for event in events if event["type"] == "tool_completed")
    assert result["is_error"] == (not approved)
    assert ("FIXTURE=value" in result["content"]) == approved
    assert ("发送给当前模型" in output.err) == approved
    assert read.call_count == int(approved)
