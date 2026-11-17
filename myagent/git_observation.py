"""Best-effort, read-only Git snapshots scoped to one task's workspace."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .protocol import GitChangeSummary
from .security.file_access import FileAccess
from .security.permissions import PermissionEngine
from .security.workspace import WorkspaceResolver


_MAX_PATHS = 1_000
_MAX_FILE_BYTES = 8 * 1024 * 1024
_MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024
_GIT_TIMEOUT = 5


@dataclass(frozen=True)
class _FileState:
    status: bytes                             # Git 两位状态码（暂存区、工作树），如 b" M"。
    staged: bytes | None                      # 暂存条目（模式、对象 ID、阶段）的原始字节；未收集时为 None。
    worktree: tuple[int, bytes] | str | None  # 工作树指纹（执行位、SHA-256）；"missing" 为缺失，None 为未取得指纹。


@dataclass
class GitSnapshot:
    files: dict[str, _FileState] = field(default_factory=dict)  # 已纳入快照的文件：工作区相对路径 → 文件状态。
    omitted: set[str] = field(default_factory=set)              # 因权限或路径限制未纳入快照的相对路径。
    unavailable: str | None = None                              # 整个快照不可用的原因；可用时为 None。


class _GitUnavailable(Exception):
    pass


class GitObserver:
    """
    保存工作区路径解析器与权限引擎，供后续读取和过滤文件。
    """
    def __init__(self, resolver: WorkspaceResolver, permissions: PermissionEngine) -> None:
        self.resolver = resolver
        self.permissions = permissions

    """
    获取只读 Git 快照；查询失败时返回不可用原因，让任务继续。
    """
    def capture(self) -> GitSnapshot:
        try:
            return self._capture()
        except (OSError, subprocess.SubprocessError, ValueError, _GitUnavailable):
            return GitSnapshot(unavailable="Git 状态不可用：工作区不在 Git 仓库中、Git 不可用，或只读查询失败。")

    """
    比较任务前后的快照，区分已有改动、观察到的净变化和文件工具确认的写入。
    """
    def summarize(self, before: GitSnapshot, after: GitSnapshot, writes: Iterable[str]) -> GitChangeSummary:
        written = set()
        access = FileAccess(self.resolver, self.permissions, allow_ask=False)
        for name in writes:
            # Write results report canonical targets at the time of replacement.
            # Preserve that identity, and omit paths that cannot now be reported.
            path = self._permitted_path(access, name)   # 相当于做了一次校验，是否为目标路径？
            if path is not None:
                written.add(path.relative_to(self.resolver.root).as_posix()) # as_posix转为带/的字符串，存入set当中
        if before.unavailable or after.unavailable:
            return GitChangeSummary(
                "unavailable", tuple(sorted(before.files)), agent_written=tuple(sorted(written)),
                reason=before.unavailable or after.unavailable,
            )

        changed = []
        incomplete = bool(before.omitted or after.omitted)
        for name in sorted(before.files.keys() | after.files.keys()):
            if name in before.omitted or name in after.omitted:
                continue
            old, new = before.files.get(name), after.files.get(name)
            if old is None or new is None or (old.status, old.staged) != (new.status, new.staged):
                changed.append(name)
            elif old.worktree is not None and new.worktree is not None and old.worktree != new.worktree:
                changed.append(name)
            if (old is not None and old.worktree is None) or (new is not None and new.worktree is None):
                incomplete = True
        return GitChangeSummary(
            "partial" if incomplete else "available",
            tuple(sorted(before.files)), tuple(changed), tuple(sorted(written)),
            "部分路径因权限、文件类型或读取上限未能比较。" if incomplete else None,
        )

    """
    读取工作区的 Git 状态和暂存条目，在权限与读取上限内收集文件指纹。
    """
    def _capture(self) -> GitSnapshot:
        # rev-parse可以用作目录查询或解析哈希值，取决于后面跟什么内容，这里是目录查询
        prefix = self._git("rev-parse", "--show-prefix").rstrip(b"\r\n")    # 1. 当前工作目录相对于 Git 仓库根目录的路径前缀（逐级找.git，然后以这个为根目录，去除根目录获得路径前缀）
        # --name-only 只取配置名，不输出配置的值；--null用\0分隔，避免空格换行搞乱解析；--get-regexp 正则匹配；allowed_codes允许退出码为0/1
        filter_keys = self._git(                                            # 2. 找出需要临时禁用的过滤器
            "config", "--null", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process|required)$",
            allowed_codes=(0, 1),
        )
        filter_names = {key.rsplit(b".", 1)[0] for key in filter_keys.split(b"\0") if key}  # b是字节串，subprocess拿到的是bytes
        settings = tuple(   # 获取过滤配置组合
            option
            for name in sorted(filter_names)
            for value in ("clean=", "process=", "required=false")   # 清空配置，或者置为false
            for option in ("-c", f"{os.fsdecode(name)}.{value}")    # os.fsdecode转字符串
        )
        # `--porcelain=v1`：输出稳定机器可读格式，版本固定，不会随 git 版本变格式
        # `-z`：条目之间用 `\0` 分隔
        # `--no-renames`：不检测重命名，重命名文件不会显示成 R，简化解析逻辑
        # `--ignore-submodules=all`：子模块内部的变更全部忽略，不进结果
        # `--untracked-files=all`：把所有未跟踪文件都列出来
        # `-- .`：只查询当前仓库根目录（cwd）下的变更，`--` 防止文件名被误当成参数
        raw = self._git(   # 3. 获取稳定、安全、无歧义、适合代码解析的git status版本
            "status", "--porcelain=v1", "-z", "--no-renames", "--ignore-submodules=all",
            "--untracked-files=all", "--", ".", settings=settings,  # 关filter
        )
        rows = [row for row in raw.split(b"\0") if row]
        if len(rows) > _MAX_PATHS:
            return GitSnapshot(unavailable=f"变更文件超过 {_MAX_PATHS} 项，未生成 Git 快照。")

        staged = {}
        # `--porcelain=v1` 的格式：每一行开头是两个字符，格式：`XY 文件名`；X：索引区（暂存区）的状态，Y：工作区的状态
        # X=" "表示文件没有暂存的改动，？表示文件未跟踪
        if any(row[:1] not in (b" ", b"?") for row in rows):    # 如果暂存区有变更
            # `ls-files`：读取索引（暂存区）里登记的文件
            # `--stage`：输出完整 stage 信息，格式：<文件模式> <对象 ID> <暂存阶段><TAB><文件路径><NUL>
            # `--full-name`：输出相对于仓库根的完整路径，而不是当前目录的相对路径
            index = self._git("ls-files", "--stage", "--full-name", "-z", "--", ".")    # 4. 读取暂存区里当前目录所有被 git 跟踪文件的元信息
            for entry in index.split(b"\0"):
                if entry:
                    fields, _, name = entry.partition(b"\t")                # 文件模式、对象 ID、暂存阶段；分隔符；文件路径
                    staged[name] = staged.get(name, b"") + fields + b"\n"   # 追加到路径名下

        result = GitSnapshot()
        access = FileAccess(self.resolver, self.permissions, allow_ask=False)
        remaining = _MAX_SNAPSHOT_BYTES
        for row in rows:
            if len(row) < 4 or row[2:3] != b" " or not row[3:].startswith(prefix):  # row = b" M project/file.py"
                raise _GitUnavailable()
            repo_name = row[3:]
            name = os.fsdecode(repo_name[len(prefix):])
            path = self._permitted_path(access, name)
            if path is None:
                result.omitted.add(name)
                continue
            fingerprint, used = self._fingerprint(path, min(remaining, _MAX_FILE_BYTES))
            remaining -= used
            result.files[name] = _FileState(row[:2], staged.get(repo_name), fingerprint)
        return result

    """
    返回允许读取且不需要跟随链接的工作区路径，否则返回 None。
    """
    def _permitted_path(self, access: FileAccess, name: str) -> Path | None:
        try:
            declared = self.resolver.root / name        # 获取声明路径
            resolved = access.resolve("read", name)     # 获取目标路径
            return resolved if resolved == declared else None   # TODO 当前跳过符号链接的跟踪，后续需要优化
        except (OSError, RuntimeError, ValueError):
            return None

    """
    在字节上限内计算文件指纹，返回结果和读取预算消耗。
    """
    @staticmethod
    def _fingerprint(path: Path, limit: int) -> tuple[tuple[int, bytes] | str | None, int]:
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                return None, 0
            digest = hashlib.sha256()
            used = 0
            with path.open("rb") as stream:
                while chunk := stream.read(min(64 * 1024, limit - used + 1)):   # 多读一字节判断是否超限
                    used += len(chunk)
                    if used > limit:
                        return None, limit
                    digest.update(chunk)    # 多次update等于拼接后计算hash
                    # & 0o111对应三个权限位：文件所有者可执行；所属组可执行；其他用户可执行
            return (info.st_mode & 0o111, digest.digest()), used    # digest()获取原始hash字节
        except FileNotFoundError:
            return "missing", 0
        except OSError:
            return None, 0

    """
    在工作区执行只读 Git 查询，返回原始输出，并拒绝非预期的退出码。
    """
    def _git(
        self, *args: str, settings: tuple[str, ...] = (), allowed_codes: tuple[int, ...] = (0,),
    ) -> bytes:
        env = {
            key: value for key, value in os.environ.items()
            if key.upper() not in {     # 黑名单里都是 Git 控制仓库位置、配置、路径解析的环境变量（防止外部环境改变 Git 查询的对象和参数含义）（能够保证subprocess在cwd下执行git）
                "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
                "GIT_NAMESPACE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
            }
        }
        # --no-optional-locks 禁用可选锁，避免 git status 顺便刷新并写回暂存区（写操作需要锁，读不需要，因此禁用锁避免写操作）
        # `-c core.fsmonitor=false`：临时关闭 git 的文件系统监视器，fsmonitor 是用来加速状态查询的，关掉可以规避很多文件监听异常、缓存不一致问题
        # capture_output=True 捕获 stdout 和 stderr
        # check=False **不自动抛异常**。哪怕 git 返回非 0 退出码（命令失败），`subprocess.run` 也正常返回 CompletedProcess 对象，由上层自己判断 `result.returncode`
        result = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *settings, *args],
            cwd=self.resolver.root, env=env, capture_output=True, timeout=_GIT_TIMEOUT, check=False,
        )
        if result.returncode not in allowed_codes:
            raise _GitUnavailable()
        return result.stdout
