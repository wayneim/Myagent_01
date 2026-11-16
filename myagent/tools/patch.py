"""Small structured patch tool for multi-file changes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, ValidationError

from .base import ExecutionContext, FileTool, ToolSpec, file_access_for
from .file_changes import (
    EDIT_PARAMETERS, EXPECTED_HASH_SCHEMA, WRITE_PARAMETERS, FileChange, FileConflictError,
    apply_content, check_expected_hash, check_unchanged, commit_change, content_hash,
    snapshot, validate_parent,
)
from myagent.protocol import ToolResult
from myagent.security.file_access import FileAccess, FileAccessDenied, FileTargetChangedError


_PATCH_EXPECTED_HASH = {
    **EXPECTED_HASH_SCHEMA,
    "description": "Expected SHA-256 of the file before any operation in this patch, or 'missing' if it did not exist. Reuse the same initial hash for later operations on the same file.",
}


class ApplyPatchTool(FileTool):
    """先在内存顺序模拟全部操作，再按文件提交；预检失败零写入，提交失败不回滚。"""

    # kind/path/content or old_string/new_string are described and validated before reads.
    spec = ToolSpec("apply_patch", "Preflight all operations in memory, then commit each final file once. Same-file operations see earlier staged results, but expected_hash always refers to the initial disk snapshot. Commit failure may leave reported earlier files changed; no rollback.", {
        "type": "object",
        "properties": {"operations": {
            "type": "array", "minItems": 1,
            "items": {"oneOf": [
                {**EDIT_PARAMETERS, "properties": {**EDIT_PARAMETERS["properties"], "kind": {"const": "edit"}, "expected_hash": _PATCH_EXPECTED_HASH}, "required": ["kind", *EDIT_PARAMETERS["required"]]},
                {**WRITE_PARAMETERS, "properties": {**WRITE_PARAMETERS["properties"], "kind": {"const": "write"}, "expected_hash": _PATCH_EXPECTED_HASH}, "required": ["kind", *WRITE_PARAMETERS["required"]]},
            ]},
        }},
        "required": ["operations"], "additionalProperties": False,
    }, "edit")

    def execute(self, call_id: str, arguments: dict[str, Any], context: ExecutionContext) -> ToolResult:
        phase = "preflight"
        modified: list[str] = []
        current_file: str | None = None
        changes: dict[Path, FileChange] = {}    # 实际路径-最终修改对应表
        aliases: dict[str, Path] = {}           # 声明路径-实际路径对应表
        try:
            Draft202012Validator(self.spec.parameters).validate(arguments)
            operations = arguments["operations"]
            access = file_access_for(context)
            root = access.resolver.root
            access.authorize_many("edit", self.resources(arguments))
            for operation in operations:
                current_file = operation["path"]
                path = access.resolve("edit", current_file)
                if current_file in aliases and aliases[current_file] != path:
                    raise FileConflictError(f"File target changed during preflight: {current_file}")
                validate_parent(path)
                aliases[current_file] = path
                previous = changes.get(path)
                baseline = snapshot(path) if previous is None else previous.original    # 同个文件只与最初传入的内容比较
                current = baseline if previous is None else previous.content
                check_expected_hash(operation, baseline)
                content = apply_content(operation["kind"], operation, current)          # 按照新内容进行逐步更新
                changes[path] = FileChange(path, baseline, content)
            # A planned file cannot also be a parent directory of another target.
            for path in changes:
                if any(parent in changes for parent in path.parents):   # 补丁是否把同一个路径既当成文件，又当成目录
                    current_file = str(path.relative_to(root))          # 记录当前文件，给except用
                    raise ValueError(f"Patch targets conflict as file and directory: {current_file}")
            for path, change in changes.items():
                current_file = str(path.relative_to(root))
                self._check_targets(access, {name: target for name, target in aliases.items() if target == path})   # 检查路径是否发生变化
                check_unchanged(change) # 检查内容是否发生变化
            phase = "commit"
            hashes = {}
            for path, change in changes.items():
                current_file = str(path.relative_to(root))
                self._check_targets(access, {name: target for name, target in aliases.items() if target == path})
                if commit_change(change):
                    modified.append(current_file)
                hashes[current_file] = content_hash(change.content)
            content = f"Applied {len(operations)} operations; modified {len(modified)} files.\n" + "\n".join(
                f"{name}: sha256={digest}" for name, digest in hashes.items()
            )
            return ToolResult(call_id, content, metadata={"modified_files": modified, "hashes": hashes})
        except (OSError, KeyError, ValueError, ValidationError) as exc:
            kind = "patch_error"
            if isinstance(exc, (FileConflictError, FileTargetChangedError)):
                kind = "conflict"
            elif isinstance(exc, FileAccessDenied):
                kind = "permission_denied"
            reason = exc.message if isinstance(exc, ValidationError) else str(exc)
            message = f"Patch {phase} failed.\nModified files: {modified}.\nFailed file: {current_file or 'schema validation'}.\nNo rollback performed.\nReason: {reason}"
            return ToolResult(call_id, message, True, {
                "kind": kind, "phase": phase, "modified_files": modified, "failed_file": current_file,
            })

    @staticmethod
    def _check_targets(access: FileAccess, aliases: dict[str, Path]) -> None:
        for name, path in aliases.items():
            if access.resolve("edit", name) != path:
                raise FileConflictError(f"File target changed after preparation: {name}")

    def resource(self, arguments: dict[str, Any]) -> str:
        return ",".join(str(item.get("path", "")) for item in arguments.get("operations", []))

    def resources(self, arguments: dict[str, Any]) -> list[str]:
        return [str(item.get("path", "")) for item in arguments.get("operations", [])]
