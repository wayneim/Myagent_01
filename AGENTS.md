# MyAgent Development Handoff

## Goal and baseline

MyAgent is a Python learning project for building a minimal local coding agent and understanding its mechanisms. First stabilize one agent, then add one teachable mechanism at a time.

`Myagent_plan.md` is the current product and architecture baseline. The former platform plan is preserved in `docs/archive/Myagent_plan_before_learning_mvp.md` for reference; it does not override the new milestone scope.

## Workspace and environment

- Repository: `D:\Develop\Project\Myagent_01`
- Remote: `https://github.com/wayneim/Myagent_01.git`
- Baseline before S1: `8fc6ab5` on `main`; consult git log/status for the current revision and working changes.
- User-installed Python: `D:\Develop\Environment\python\python.exe` (3.15.0).
- Project virtual environment: `venv`, not `.venv`.
- Use `venv\Scripts\python.exe` explicitly. An existing terminal may still have the old PATH.
- Dependencies are installed with `venv\Scripts\python.exe -m pip install -e ".[dev]"`.
- Never reset, delete or overwrite unrelated user work. Do not commit or push without explicit instruction.

## Current milestone

S0 and S1 implement the development environment and a reliable offline single-agent loop:

- `protocol.py`: UserMessage, AssistantTurn, ToolCall, ToolResult, ToolResultsMessage, events and responses.
- `session.py`: Session owns the complete transcript; SessionStore retains and retrieves sessions in memory.
- `core.py`: orchestrates model/tool turns, stores both assistant and tool messages, bounds steps and handles ProviderError/cancellation.
- `git_observation.py`: captures a read-only Git baseline per Agent.run and compares it at completion, failure or cancellation. Terminal events and AgentResponse include preexisting changes, observed net changes and confirmed file-tool writes; Git unavailability does not fail the task. Snapshots are not model messages and don't prompt for file access.
- `providers/minimax.py` and `providers/qwen.py`: rebuild requests from the supplied transcript; they do not cache conversation history. Original assistant payloads are JSON dictionaries, preserving required protocol blocks and IDs.
- `providers/deepseek.py` shares `providers/chat_completions.py` with Qwen. Each provider replays its own native payloads, including DeepSeek reasoning content for tool calls.
- All providers map finish reasons to `TurnEnd`. Core validates the entire turn before adding it to the transcript or executing tools. Empty or truncated responses and incomplete tool batches fail with a Git summary. A rejected turn is omitted from replay.
- `tools/executor.py`: validates JSON Schema, checks every declared resource through PermissionEngine, executes and normalizes errors/output limits.
- `tools/hooks.py`: trusted Python callbacks receive execution metadata before and after authorized tool execution. Callback exceptions are logged without replacing tool results. `--log-tools` sends these records to stderr.
- `tools/file_changes.py`, `files.py` and `patch.py`: shared byte snapshots, full-file SHA-256, optional expected_hash (or missing for a target absent at the baseline), same-directory unique temporaries and commit-time rechecks. Patch preflight simulates all operations and commits final content once per file. Preflight failure has zero writes; commit failure reports modified_files without rollback. Every patch hash refers to that file's initial snapshot; edits apply to the latest staged content. Omitting expected_hash does not protect against changes since an earlier read.
- `security/permissions.py`: matching deny wins over allow; among other matching rules the last match wins. CLI approvals remain one-time.
- `security/workspace.py` and file search tools: enforce workspace/sensitive paths for searches and direct reads; searches also check each matched file's read permission.
- `security/file_access.py`: operation-scoped authorization checks declared/normalized relative names and explicit restrictions on normalized absolute aliases/targets. Any DENY wins; ASK decisions (both approval and rejection) are reused per action/canonical path only within one call. New aliases still undergo policy checks; a rejected ASK cannot be overridden by an allowed alias in the same call. Rechecks detect target changes visible at check time. FileTool exposes file_resources() (defaulting to resources()); executor scopes authorization for reads/edits/writes/patches, searches authorize each match and retain separate query authorization, and prompt loading uses the same entry point. Direct built-in file execution also checks permissions.
- `runtime.py`: plan mode exposes inspection tools; build adds editing tools. Local Shell is registered only with explicit opt-in.
- `prompting.py`: default runtime snapshots root-only workspace AGENTS.md at Agent creation (UTF-8, at most 32 KiB), with workspace/sensitive-path and read-permission checks including link targets. Missing instructions are optional; unsafe, oversized or unreadable instructions fail startup. No parent/nested instruction inheritance yet. Prompt includes actual OS, workspace, mode and local Shell availability/limitations.
- `cli/repl.py`: followups share a session; :new isolates a new conversation. One-shot failures return nonzero status; JSON mode is one-shot only and defaults to noninteractive approval denial. `--approval-mode interactive` enables one-time terminal approvals on stderr when stdin and stderr are terminals; without a terminal, ASK is denied.

## Verified on 2026-10-18

- `venv\Scripts\python.exe -m pytest -q`: **56 passed, 1 skipped**.
- The skipped test requires permission to create Windows symbolic links. Do not claim it passed.
- `venv\Scripts\python.exe -m pip check`: no broken requirements.
- `venv\Scripts\python.exe -m compileall -q myagent main.py`: passed.
- `venv\Scripts\python.exe main.py --help`: passed.
- `tests/test_provider_contract.py` exercises real SDK response models with mocked network calls for both providers, including replay, isolation and error mapping.
- `tests/test_workflow.py` uses scripted model decisions, real file tools and local Python assertions. It verifies read -> failing check -> failed edit -> corrected edit -> passing check -> followup.
- No real MiniMax or Qwen API call was performed. Do not infer real model success from scripted tests.

## Verified on 2026-10-26

- `venv\Scripts\python.exe -m pytest -q`: **111 passed**, no skipped tests in this environment.
- `pip check`, `compileall` and CLI `--help`: passed.
- Regression fixes cover the simplified ToolSpec constructor, exactly-once event storage/dispatch, and the duplicate cancellation callback declaration.
- Prompt tests cover root-only instruction scope, the byte limit, UTF-8/BOM, path/link/sensitive-file and permission boundaries, runtime facts, multi-turn replay and structured JSON startup errors. All provider responses are mocked; no real API call was made.

## Verified on 2026-10-29

- `venv\Scripts\python.exe -m pytest -q`: **145 passed**, no skipped tests in this environment.
- File-change tests use scratch workspaces, fake providers and injected failures; no real API call or real credential loading.
- Covered stale hashes, missing/empty files, raw-byte hashes, unique temporaries, cleanup on failure/interruption, preflight zero writes, staged same-file edits, partial commit reports, target permissions and model-visible hash recovery.

## Verified on 2026-10-30

- `venv\Scripts\python.exe -m pytest -q`: **214 passed**, no skipped tests in this environment; pip check, compileall and CLI --help passed.
- Tests cover relative/absolute/dotted/link target denial, alias denial, per-call/per-action approval boundaries, whole-patch DENY before prompting, link changes during approval, per-file search filtering, instruction loading and custom FileTool names. All are offline and use scratch files/fake approvals.
- Follow-up regressions cover absolute target/alias DENY rules reached through relative names, explicit absolute ASK, neutral unmatched absolute spellings, cached rejected/missing approvals, rejection through allowed aliases, call/action isolation and DENY checks after a cached approval.

## Development rules

- Keep Agent dependent on internal protocols/interfaces; no SDK types or provider-specific branches in Core.
- Add providers through LLMProvider, tools through Tool/ToolRegistry; do not dispatch by hard-coded tool names in Core.
- Session is the source of truth. Provider clients may be shared, conversation history may not be hidden in providers.
- Preserve call_id and protocol-required assistant/result ordering. Cancellation must close declared tool batches.
- Native tools are the default. Provider-specific text/XML parsing is a separately enabled fallback, never a generic regex scan over model text.
- All authorization goes through PermissionEngine; compound tools expose every target with resources(). FileTool uses file_resources() to opt into shared declared/normalized/actual-target authorization. Search results need per-file authorization too. Never persist a FileAccess approval scope across tool calls.
- All Shell execution goes through SandboxBackend. LocalProcessBackend is unsandboxed; never describe cwd, approval prompts or path filters as OS isolation.
- Shell is disabled by default. `--allow-unsandboxed-shell` enables local execution with one-time approval for every command.
- Current local execution has no network enforcement or environment isolation.
- Prefer exact replacements for small edits and structured patches for multi-file changes.
- Preserve existing comments and docstrings verbatim, including Chinese explanations and TODOs. Move them with the code they describe. If behavior changes, add a clarification alongside the original. Review the diff for removed comments before finishing.
- Use FakeProviders and scratch workspaces for reproducible regression tests. Do not load real secrets or invoke paid APIs for routine tests.
- Check git status before and after substantive work. No unsolicited commit, push, multi-agent delegation or recurring automation.

## Remaining limitations

- Sessions/events are memory-only; no disk resume, compaction, durable memory or token/cost accounting.
- No streaming, explicit application retry policy, repeated-call detection, background jobs, scheduler or team runtime.
- Ctrl+C is normalized by Core, but local subprocess cancellation does not yet guarantee termination of the entire process tree.
- apply_patch preflights all operations before any writes, then commits each final file sequentially. Commit-time I/O failure or conflict can leave earlier files changed (and directories created); modified_files reports successful replacements. No automatic rollback or multi-file transaction.
- Expected-hash/snapshot checks are optimistic, not file locks or OS compare-and-swap. External writers can still race between the final check and replacement; absent expected_hash does not detect stale reads from before tool execution.
- File authorization binds canonical paths, not OS file handles or inode identity. Different hard-link paths are not deduplicated, and path rechecks cannot eliminate every check/use race.
- Searches skip common generated directories, binary-looking files and oversized grep files, but do not implement full gitignore support or regex CPU timeouts.
- Per-tool output truncation is not a complete context-management system; large reads and subprocess capture still need work.
- The real smoke run covered the Qwen adapter with `deepseek-v4.1-flash-1017`. Other model and endpoint combinations require separate verification.

## Next step: S3 task Todo

S2 acceptance passed with a real Qwen run in a disposable Git repository. S3 tool execution Hooks and terminal summaries are implemented. Text mode shows a summary per tool result. `--verbose-tools` expands the returned body. JSON `tool_completed` events retain content and include the tool name and metadata. The 2026-12-30 full offline run passed 294 tests with no skips. See [Myagent_plan.md](Myagent_plan.md).

Add task Todo to show the steps and progress of one agent run. Add Skills in a separate step.
