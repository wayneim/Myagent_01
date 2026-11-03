"""Resource-level allow, ask, and deny policy evaluation."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from fnmatch import fnmatch


class PermissionEffect(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class PermissionRule:
    action: str                 # 操作类别（read，write...)
    resource: str               # 操作目标或匹配模式（README.md,"docs/*"...)
    effect: PermissionEffect    # 匹配后的处理方式（允许？拒绝？）


class ApprovalHandler:
    def approve(self, action: str, resource: str) -> bool:
        return False


class CliApprovalHandler(ApprovalHandler):
    """Ask for one-time approval through a terminal prompt."""

    def __init__(self, input_fn=input, output_fn=print) -> None:
        self._input = input_fn
        self._output = output_fn

    def approve(self, action: str, resource: str) -> bool:
        self._output(f"Permission required: {action} {resource}")
        try:
            answer = self._input("Allow this action? [y/N] ").strip().lower()
        except EOFError:
            return False
        return answer in {"y", "yes"}


class PermissionEngine:
    def __init__(self, rules: list[PermissionRule], approval_handler: ApprovalHandler | None = None) -> None:
        self._rules = rules
        self._approval_handler = approval_handler or ApprovalHandler()

    def evaluate(
        self, action: str, resource: str, *, default: PermissionEffect = PermissionEffect.ASK,
    ) -> PermissionEffect:
        """Compute policy; equivalent spellings may use a neutral unmatched default.

        Actual resource checks still default to ASK. DENY always wins.
        """
        effect = default
        for rule in self._rules:
            if rule.action in ("*", action) and fnmatch(resource, rule.resource):   # 匹配对应规则的操作和资源（fnmatch通配符匹配）
                if rule.effect is PermissionEffect.DENY:       # 拒绝直接返回
                    return PermissionEffect.DENY
                effect = rule.effect
        return effect

    def evaluate_group(self, action: str, resources: list[str]) -> PermissionEffect:
        """Every name of one target participates; ASK cannot mask a DENY."""
        effects = [self.evaluate(action, resource) for resource in resources]
        if PermissionEffect.DENY in effects:
            return PermissionEffect.DENY
        if PermissionEffect.ASK in effects or not effects:
            return PermissionEffect.ASK
        return PermissionEffect.ALLOW

    def check_group(self, action: str, resources: list[str], display: str) -> bool:
        effect = self.evaluate_group(action, resources)
        if effect is PermissionEffect.DENY:
            return False
        if effect is PermissionEffect.ALLOW:
            return True
        return self._approval_handler.approve(action, display)

    def check(self, action: str, resource: str) -> bool:
        return self.check_group(action, [resource], resource)
