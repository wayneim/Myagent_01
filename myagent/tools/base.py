"""Tool extension contract."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from myagent.protocol import ToolResult
from myagent.security.file_access import FileAccess
from myagent.security.workspace import WorkspaceResolver


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]      # 要按照json scheme进行编写，方便校验
    action: str                     # 工具执行时需要检查的权限类别，例如 "read"、"edit"、"shell"


@dataclass
class ExecutionContext:
    workspace: Any
    permission_engine: Any
    cancellation_requested: Any = lambda: False     # Core 通过该回调查询取消状态，默认不请求取消
    max_output_chars: int = 20_000
    audit_events: list[dict[str, Any]] = field(default_factory=list) # [] 会让所有实例共享同一个列表，default_factory 确保每个实例创建时都生成新的空列表。
    workspace_resolver: Any = None
    sandbox_backend: Any = None
    max_search_files: int = 1_000
    max_search_results: int = 200
    max_search_file_bytes: int = 2_000_000
    file_access: FileAccess | None = None  # Per-call authorization, supplied by ToolExecutor.


def file_access_for(context: ExecutionContext, *, allow_sensitive_read: bool = False) -> FileAccess:
    """Direct callers get a fresh operation scope; do not cache it on shared context."""
    if context.file_access is not None:
        return context.file_access
    resolver = context.workspace_resolver or WorkspaceResolver(Path(context.workspace))
    return FileAccess(resolver, context.permission_engine, allow_sensitive_read=allow_sensitive_read)


class Tool(ABC):
    spec: ToolSpec

    @abstractmethod
    def execute(self, call_id: str, arguments: dict[str, Any], context: ExecutionContext) -> ToolResult:
        """Run the tool only after the agent has checked permission."""

    def resource(self, arguments: dict[str, Any]) -> str:       # 本次工具调用准备操作哪些资源，供权限系统在执行前检查
        return "*"

    def resources(self, arguments: dict[str, Any]) -> list[str]:
        """Compound tools must expose every resource for individual authorization."""
        return [self.resource(arguments)]

    def file_resources(self, arguments: dict[str, Any]) -> list[str] | None:
        """None uses ordinary resources; concrete file tools opt into path authorization."""
        return None


class FileTool(Tool):
    allow_sensitive_read = False

    def file_resources(self, arguments: dict[str, Any]) -> list[str]:
        return self.resources(arguments)
