"""File authorization shared by tools and project-instruction loading.

One FileAccess belongs to one operation, never a session. It binds permission to
both the declared name and canonical workspace target, then rechecks that target.
This is an application-level check, not protection against all filesystem races.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from .permissions import PermissionEffect, PermissionEngine
from .workspace import WorkspaceResolver


class FileAccessDenied(ValueError):
    """A declared name or its actual target was not authorized."""


class FileTargetChangedError(ValueError):
    """A previously authorized name no longer points to its approved target."""


@dataclass(frozen=True)
class AuthorizedFile:
    declared: str  # 调用方原样传入的路径字符串，例如 "./alias.txt"。
    path: Path     # 授权时解析出的目标绝对路径；符号链接会解析到其目标。


class FileAccess:
    """
    初始化本次操作的路径解析器、权限引擎和授权记录。
    """
    def __init__(
        self, resolver: WorkspaceResolver, permissions: PermissionEngine, *,
        allow_ask: bool = True, allow_sensitive_read: bool = False,
    ) -> None:
        self.resolver = resolver                                   # 解析文件路径，并检查工作区边界和敏感路径。
        self.permissions = permissions                             # 评估权限规则，必要时请求用户审批。
        self._allow_ask = allow_ask                                # 自动观察只读取明确允许的文件，不弹出审批。
        self._allow_sensitive_read = allow_sensitive_read
        self._targets: dict[tuple[str, str], AuthorizedFile] = {}  # 本次操作内：(操作类别, 原始路径) -> 已授权目标，用于复核。（不存deny的目标）
        self._ask_decisions: dict[tuple[str, Path], bool] = {}     # 本次操作内：(操作类别, 目标绝对路径) -> 批准或拒绝，同目标别名共享。（存入ask的结果）

    """
    批量解析并授权文件路径，先检查整批拒绝规则，再处理审批。
    """
    def authorize_many(self, action: str, values: list[str]) -> None:
        """Resolve the entire batch and reject explicit DENY before any prompt."""
        targets = []
        for value in values:    # 1. 遍历传入的路径，获取目标绝对路径并存入target当中
            path = self.resolve(action, value) if (action, value) in self._targets else self._resolve_path(action, value)
            targets.append(AuthorizedFile(value, path))
        groups: dict[Path, list[str]] = {}   # 存放目标的绝对路径与这次所有指向这个路径的相对路径的映射关系
        for target in targets:  # 2. 遍历target，以目标路径为key，声明路径为value存入group
            groups.setdefault(target.path, []).append(self._logical_name(target))
        for path, names in groups.items():
            names.append(str(path.relative_to(self.resolver.root))) # 只存入本次声明路径和解析后的实际目标（均为相对路径）
            groups[path] = list(dict.fromkeys(names))   # fromkeys转字典{key:none}
        root = self.resolver.root
        effects = {
            path: self.permissions.evaluate_group(action, names, workspace_root=root)
            for path, names in groups.items()
        }
        for path, effect in effects.items():
            if effect is PermissionEffect.DENY:
                raise FileAccessDenied(f"Permission denied: {action} {self._display(path, groups[path])}")  # apply_patch需要全部目标都校验通过，否则deny，这是工具性质
        for path, effect in effects.items():
            key = (action, path)
            sensitive_read = action == "read" and any(
                self.resolver.is_sensitive(Path(name)) for name in groups[path]
            )
            if sensitive_read:
                effect = PermissionEffect.ASK
            if effect is PermissionEffect.ASK and key not in self._ask_decisions:
                display = self._display(path, groups[path])
                if sensitive_read:
                    display += "（敏感文件，内容将发送给当前模型，仅授权本次调用）"
                self._ask_decisions[key] = self._allow_ask and self.permissions.request_approval(action, display)
            # A rejection also applies when a later alias would otherwise ALLOW
            # this path. It expires with this FileAccess, not with the session.
            if self._ask_decisions.get(key) is False:
                raise FileAccessDenied(f"Permission denied: {action} {self._display(path, groups[path])}")
        for target in targets:
            self._targets[(action, target.declared)] = target

    """
    按需授权并复核当前目标，返回已授权的目标路径。
    """
    def resolve(self, action: str, value: str) -> Path:
        """Authorize new names, or recheck an approved name without reprompting."""
        if (action, value) not in self._targets:
            self.authorize_many(action, [value])
        target = self._targets[(action, value)]
        try:
            current = self._resolve_path(action, value)
        except (OSError, RuntimeError, ValueError) as exc:
            raise FileTargetChangedError(f"Authorized file target changed: {value}") from exc
        if current != target.path:
            raise FileTargetChangedError(f"Authorized file target changed: {value}")
        return target.path

    def _resolve_path(self, action: str, value: str) -> Path:
        if action == "list" or (action == "read" and self._allow_sensitive_read):
            return self.resolver.resolve(value, allow_sensitive=True)
        return self.resolver.resolve(value)

    """
    为审批或错误提示格式化文件别名与目标路径。
    """
    def _display(self, path: Path, names: list[str]) -> str:
        canonical = str(path.relative_to(self.resolver.root))
        aliases = [name for name in names if name != canonical]
        return f"{', '.join(aliases)} -> {canonical}" if aliases else canonical

    """
    规范化声明路径但不跟随链接；实际目标由外层单独加入分组。
    """
    def _logical_name(self, target: AuthorizedFile) -> str:
        # 整理调用方写的路径，保留链接名；target.path 才是解析链接后的实际目标。
        logical = Path(os.path.abspath(self.resolver.root / target.declared))
        try:
            return str(logical.relative_to(self.resolver.root))
        except ValueError:
            return str(logical)
