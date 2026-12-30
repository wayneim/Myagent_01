"""Resource-level allow, ask, and deny policy evaluation."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from fnmatch import fnmatch
import os
from pathlib import Path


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
    """
    保存终端输入和输出函数，供审批时读取回答和显示提示。
    """
    def __init__(self, input_fn=input, output_fn=print) -> None:
        self._input = input_fn
        self._output = output_fn

    """
    询问是否批准本次操作，仅接受 y 或 yes；输入结束时拒绝。
    """
    def approve(self, action: str, resource: str) -> bool:
        self._output(f"Permission required: {action} {resource}")
        try:
            answer = self._input("Allow this action? [y/N] ").strip().lower()
        except EOFError:
            return False
        return answer in {"y", "yes"}


class PermissionEngine:
    """
    保存权限规则和审批处理器；未提供处理器时，默认拒绝需要询问的操作。
    """
    def __init__(self, rules: list[PermissionRule], approval_handler: ApprovalHandler | None = None) -> None:
        self._rules = rules
        self._approval_handler = approval_handler or ApprovalHandler()

    """
    评估单个资源的权限，不发起审批；拒绝优先，否则采用最后匹配的规则或默认值。
    """
    def evaluate(
        self, action: str, resource: str, *, default: PermissionEffect = PermissionEffect.ASK,
        workspace_root: Path | None = None,
    ) -> PermissionEffect:
        """Evaluate one resource; file rules compare normalized path spellings."""
        absolute = relative = None
        if workspace_root is not None:
            absolute = os.path.abspath(workspace_root / resource)   # 绝对路径不跟随符号链接
            try:
                relative = os.path.relpath(absolute, workspace_root)  # 相对路径
            except ValueError:
                pass  # Different Windows drives have no relative spelling.
        effect = default
        if action == "list":
            # Preserve existing read restrictions unless a list rule overrides ASK or ALLOW.
            effect = self.evaluate("read", resource, default=PermissionEffect.ALLOW, workspace_root=workspace_root)
            if effect is PermissionEffect.DENY:
                return effect
        for rule in self._rules:    # 按action匹配规则
            if rule.action not in ("*", action):
                continue
            name, pattern = resource, rule.resource
            if workspace_root is not None:
                if Path(pattern).anchor:    # 路径根：`Path("C:/a/b/c.txt").anchor` → `"C:\\"`
                    name, pattern = absolute, os.path.abspath(workspace_root / pattern) # 绝对或带盘符的规则，先整理成绝对形式，再与请求的绝对路径匹配。
                else:
                    name, pattern = relative, os.path.normpath(pattern) # 相对规则也要整理：例如 ./file.txt 变成 file.txt，通配符保留。
            if name is not None and fnmatch(name, pattern):
                if rule.effect is PermissionEffect.DENY:       # 拒绝直接返回
                    return PermissionEffect.DENY
                effect = rule.effect
        return effect

    """
    汇总一组资源名称的权限：拒绝优先，其次是询问；空组也返回询问。
    """
    def evaluate_group(
        self, action: str, resources: list[str], *, workspace_root: Path | None = None,
    ) -> PermissionEffect:
        """Every name of one target participates; ASK cannot mask a DENY."""
        effects = [self.evaluate(action, resource, workspace_root=workspace_root) for resource in resources]
        if PermissionEffect.DENY in effects:
            return PermissionEffect.DENY
        if PermissionEffect.ASK in effects or not effects:
            return PermissionEffect.ASK
        return PermissionEffect.ALLOW

    """
    判断整组资源是否获准，仅在评估结果为 ASK 时请求审批。
    """
    def check_group(
        self, action: str, resources: list[str], display: str, *, workspace_root: Path | None = None,
    ) -> bool:
        effect = self.evaluate_group(action, resources, workspace_root=workspace_root)
        if effect is PermissionEffect.DENY:
            return False
        if effect is PermissionEffect.ALLOW:
            return True
        return self.request_approval(action, display)

    def request_approval(self, action: str, display: str) -> bool:
        """Ask for a decision after the caller has evaluated the policy as ASK."""
        return bool(self._approval_handler.approve(action, display))

    """
    将单个资源交给组检查流程，返回是否获准。
    """
    def check(self, action: str, resource: str) -> bool:
        return self.check_group(action, [resource], resource)
