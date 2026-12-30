"""Read, search, write, and exact-edit tools."""

from __future__ import annotations

import io
import os
import re
from typing import Any, Iterator

from jsonschema import Draft202012Validator, ValidationError

from .base import ExecutionContext, FileTool, Tool, ToolSpec, file_access_for
from .file_changes import (
    EDIT_PARAMETERS, WRITE_PARAMETERS, FileChange, FileConflictError,
    commit_change, content_hash, prepare_content, snapshot, validate_parent,
)
from myagent.protocol import ToolResult
from myagent.security.file_access import FileAccess, FileAccessDenied, FileTargetChangedError

"""
根据通配符找文件，校验权限，并返回相对路径
"""
def _search_files(pattern: str, access: FileAccess, action: str) -> Iterator[str]:
    resolver = access.resolver
    for path in resolver.iter_files(pattern, allow_sensitive=action == "list"):  # 按 pattern 找候选文件
        relative = str(path.relative_to(resolver.root))
        try:
            access.resolve(action, relative)    # 检查读取权限
        except (FileAccessDenied, FileTargetChangedError):
            continue
        yield relative                          # 返回相对路径

"""
文件读取工具
"""
class ReadFileTool(FileTool):
    allow_sensitive_read = True
    # 类属性赋值
    spec = ToolSpec("read_file", "Read UTF-8 text and return its full-file SHA-256 for expected_hash on edits, even when reading a line range.", {"type": "object", "properties": {"path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, "required": ["path"]}, "read")

    def execute(self, call_id: str, arguments: dict[str, Any], context: ExecutionContext) -> ToolResult:
        try:
            access = file_access_for(context, allow_sensitive_read=self.allow_sensitive_read)
            path = access.resolve("read", arguments["path"])
            data = path.read_bytes()
            digest = content_hash(data)
            lines = data.decode("utf-8").splitlines()
            start = max(1, int(arguments.get("start_line", 1)))
            end = min(len(lines), int(arguments.get("end_line", len(lines))))
            content = f"path={arguments['path']}\nsha256={digest}\n" + "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))
            return ToolResult(call_id, content[: context.max_output_chars], metadata={
                "sha256": digest, "path": arguments["path"],
                "start_line": start, "end_line": end,
                "truncated": len(content) > context.max_output_chars,
            })
        except (OSError, KeyError, ValueError) as exc:
            return ToolResult(call_id, f"read_file failed: {exc}", True)

    def resource(self, arguments: dict[str, Any]) -> str:
        return arguments.get("path", "")


def _search_result(call_id: str, items: list[str], limit: int, *, truncated: bool = False) -> ToolResult:
    content = "\n".join(items)
    return ToolResult(call_id, content[:limit], metadata={
        "count": len(items),
        "truncated": truncated or len(content) > limit,
    })


"""
文件路径搜索工具，按通配符查找工作区中的文件
"""
class GlobTool(Tool):
    spec = ToolSpec("glob", "List workspace file names matching a glob pattern.", {"type": "object", "properties": {"pattern": {"type": "string"}}, "required": ["pattern"]}, "list")

    def execute(self, call_id: str, arguments: dict[str, Any], context: ExecutionContext) -> ToolResult:
        try:
            access = file_access_for(context)
            paths: list[str] = []
            size = 0
            for relative in _search_files(arguments.get("pattern", "**/*"), access, self.spec.action):
                size += len(relative) + bool(paths)
                paths.append(relative)
                if len(paths) >= context.max_search_results or size > context.max_output_chars:
                    return _search_result(call_id, paths, context.max_output_chars, truncated=True)
            return _search_result(call_id, paths, context.max_output_chars)
        except (OSError, ValueError, KeyError) as exc:
            return ToolResult(call_id, f"glob failed: {exc}", True)

    def resource(self, arguments: dict[str, Any]) -> str:
        return arguments.get("pattern", "*")


"""
文件内容搜索工具，按正则表达式查找工作区中的匹配行
"""
class GrepTool(Tool):
    spec = ToolSpec("grep", "Search workspace text files with a regular expression.", {"type": "object", "properties": {"pattern": {"type": "string"}, "glob": {"type": "string"}}, "required": ["pattern"]}, "read")

    def execute(self, call_id: str, arguments: dict[str, Any], context: ExecutionContext) -> ToolResult:
        try:
            expression = re.compile(arguments["pattern"])       # 用于匹配内容
            access = file_access_for(context)
            matches: list[str] = []
            size = 0
            truncated = False
            for index, relative in enumerate(_search_files(arguments.get("glob", "**/*"), access, self.spec.action)):
                if index >= context.max_search_files:
                    return _search_result(call_id, matches, context.max_output_chars, truncated=True)
                try:
                    path = access.resolve("read", relative) # 获取实际目标路径
                    with path.open("rb") as raw:
                        if os.fstat(raw.fileno()).st_size > context.max_search_file_bytes:  # fileno获取文件描述符（数字编码），fstat获取文件元信息（通过fd访问，stat是通过路径访问）
                            continue
                        if b"\x00" in raw.read(8_192):   # TODO 是否有空字节，是则可能为二进制文件，跳过（不准确）
                            continue
                        raw.seek(0) # 指针挪到文件开头
                        with io.TextIOWrapper(raw, encoding="utf-8") as stream: # 二进制流转文本流
                            for number, line in enumerate(stream, 1):
                                if expression.search(line):     # 正则搜索内容
                                    text = line.rstrip()
                                    truncated |= len(text) > 1_000
                                    match = f"{relative}:{number}:{text[:1_000]}"
                                    size += len(match) + bool(matches)
                                    matches.append(match)
                                    if len(matches) >= context.max_search_results or size > context.max_output_chars:
                                        return _search_result(call_id, matches, context.max_output_chars, truncated=True)
                except (OSError, UnicodeDecodeError):
                    continue
            return _search_result(call_id, matches, context.max_output_chars, truncated=truncated)
        except (OSError, ValueError, KeyError, re.error) as exc:
            return ToolResult(call_id, f"grep failed: {exc}", True)

    def resource(self, arguments: dict[str, Any]) -> str:
        return arguments.get("glob", "*")


"""
文件编辑工具，精确替换文件中唯一匹配的文本
"""
class EditFileTool(FileTool):
    spec = ToolSpec("edit_file", "Replace one unique exact text range. Pass expected_hash from read_file to reject stale edits.", EDIT_PARAMETERS, "edit")

    def execute(self, call_id: str, arguments: dict[str, Any], context: ExecutionContext) -> ToolResult:
        return _execute_change(call_id, "edit", arguments, context, self.spec.parameters)

    def resource(self, arguments: dict[str, Any]) -> str:
        return arguments.get("path", "")


"""
文件写入工具，创建文件或覆盖已有文件内容
"""
class WriteFileTool(FileTool):
    spec = ToolSpec("write_file", "Create or replace UTF-8 text. Use expected_hash from read_file for replacement, or 'missing' for create-only.", WRITE_PARAMETERS, "edit")

    def execute(self, call_id: str, arguments: dict[str, Any], context: ExecutionContext) -> ToolResult:
        return _execute_change(call_id, "write", arguments, context, self.spec.parameters)

    def resource(self, arguments: dict[str, Any]) -> str:
        return arguments.get("path", "")


def _execute_change(call_id: str, kind: str, arguments: dict[str, Any], context: ExecutionContext, schema: dict) -> ToolResult:
    try:
        Draft202012Validator(schema).validate(arguments)    # 校验参数
        access = file_access_for(context)
        path = access.resolve("edit", arguments["path"])
        validate_parent(path)
        original = snapshot(path)
        content = prepare_content(kind, arguments, original)
        change = FileChange(path, original, content)
        # Detect a changed link/path before writing, in addition to content checks.
        access.resolve("edit", arguments["path"])
        changed = commit_change(change)
        digest = content_hash(content)
        verb = ("Updated" if kind == "edit" else "Wrote") if changed else "Unchanged"
        return ToolResult(call_id, f"{verb} {arguments['path']}\nsha256={digest}", metadata={
            "path": arguments["path"],
            "sha256": digest, "modified_files": [str(path.relative_to(access.resolver.root))] if changed else [],
        })
    except (OSError, KeyError, ValueError, ValidationError) as exc:
        error_kind = "file_error"
        if isinstance(exc, (FileConflictError, FileTargetChangedError)):
            error_kind = "conflict"
        elif isinstance(exc, FileAccessDenied):
            error_kind = "permission_denied"
        reason = exc.message if isinstance(exc, ValidationError) else str(exc)
        return ToolResult(call_id, f"{kind}_file failed: {reason}", True, {"kind": error_kind, "modified_files": []})
