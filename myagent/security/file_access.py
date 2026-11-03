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
    declared: str
    path: Path


class FileAccess:
    def __init__(self, resolver: WorkspaceResolver, permissions: PermissionEngine) -> None:
        self.resolver = resolver
        self.permissions = permissions
        self._targets: dict[tuple[str, str], AuthorizedFile] = {}
        self._ask_decisions: dict[tuple[str, Path], bool] = {}

    def authorize_many(self, action: str, values: list[str]) -> None:
        """Resolve the entire batch and reject explicit DENY before any prompt."""
        targets = []
        for value in values:
            path = self.resolve(action, value) if (action, value) in self._targets else self.resolver.resolve(value)
            targets.append(AuthorizedFile(value, path))
        groups: dict[Path, list[str]] = {}
        for target in targets:
            groups.setdefault(target.path, []).extend(self._names(action, target))
        for path, names in groups.items():
            # A later-discovered search alias must not discard the policy on an
            # earlier name of the same target. Only ASK decisions are reused.
            for (old_action, _), target in self._targets.items():
                if old_action == action and target.path == path:
                    names.extend(self._names(action, target))
            names.append(str(path.relative_to(self.resolver.root)))
            groups[path] = list(dict.fromkeys(names))
        effects = {path: self.permissions.evaluate_group(action, names) for path, names in groups.items()}
        for path, effect in effects.items():
            if effect is PermissionEffect.DENY:
                raise FileAccessDenied(f"Permission denied: {action} {self._display(path, groups[path])}")
        for path, effect in effects.items():
            key = (action, path)
            if effect is PermissionEffect.ASK and key not in self._ask_decisions:
                self._ask_decisions[key] = bool(self.permissions.check_group(action, groups[path], self._display(path, groups[path])))
            # A rejection also applies when a later alias would otherwise ALLOW
            # this path. It expires with this FileAccess, not with the session.
            if self._ask_decisions.get(key) is False:
                raise FileAccessDenied(f"Permission denied: {action} {self._display(path, groups[path])}")
        for target in targets:
            self._targets[(action, target.declared)] = target

    def resolve(self, action: str, value: str) -> Path:
        """Authorize new names, or recheck an approved name without reprompting."""
        if (action, value) not in self._targets:
            self.authorize_many(action, [value])
        target = self._targets[(action, value)]
        try:
            current = self.resolver.resolve(value)
        except (OSError, RuntimeError, ValueError) as exc:
            raise FileTargetChangedError(f"Authorized file target changed: {value}") from exc
        if current != target.path:
            raise FileTargetChangedError(f"Authorized file target changed: {value}")
        return target.path

    def _display(self, path: Path, names: list[str]) -> str:
        canonical = str(path.relative_to(self.resolver.root))
        aliases = [name for name in names if name != canonical]
        return f"{', '.join(aliases)} -> {canonical}" if aliases else canonical

    def _names(self, action: str, target: AuthorizedFile) -> list[str]:
        names = [target.declared]
        # Also check the workspace-relative spelling of an absolute or dotted
        # alias, before following links, so './alias' cannot bypass DENY alias.
        logical = Path(os.path.abspath(self.resolver.root / target.declared))
        try:
            names.append(str(logical.relative_to(self.resolver.root)))
        except ValueError:
            pass
        # Absolute rules must apply even when callers use relative names. An
        # unmatched equivalent spelling is neutral, rather than an extra ASK.
        # Do not clutter prompts with an absolute ASK already required by the
        # declared/relative names; explicit absolute DENY must always participate.
        base_effect = self.permissions.evaluate_group(action, [*names, str(target.path.relative_to(self.resolver.root))])
        for absolute in dict.fromkeys((str(logical), str(target.path))):
            restriction = self.permissions.evaluate(action, absolute, default=PermissionEffect.ALLOW)
            if restriction is PermissionEffect.DENY or (
                restriction is PermissionEffect.ASK and base_effect is PermissionEffect.ALLOW
            ):
                names.append(absolute)
        return names
