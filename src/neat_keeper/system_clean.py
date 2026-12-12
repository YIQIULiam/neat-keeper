"""Read-only review rows and journaled, individually revalidated TUI actions."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Literal

from . import scan
from .config import Config
from .history import History
from .safety import Safety
from .scan import FileRecord, Issue, Progress

View = Literal["large", "dedup", "dev", "system", "dev-system"]


@dataclass(frozen=True)
class ReviewRow:
    path: Path
    size: int
    label: str
    group: str
    mtime_ns: int
    validate: Callable[[], bool] | None = field(repr=False)
    _policy: Safety | None = field(default=None, repr=False)
    _uv_lock: Path | None = field(default=None, repr=False)
    _scope_origin: Safety | None = field(default=None, repr=False)

    @property
    def selectable(self) -> bool:
        return self.validate is not None


@dataclass(frozen=True)
class RecycleResult:
    batch: str | None
    completed: tuple[Path, ...]
    issues: tuple[Issue, ...]


def _same_file(
    record: FileRecord,
    policy: Safety,
    used_before_ns: int | None,
    *,
    check_open: bool = False,
) -> bool:
    try:
        if not policy.can_mutate(record.path):
            return False
        info = record.path.lstat()
        return (
            FileRecord.from_stat(record.path, info) == record
            and (used_before_ns is None or info.st_atime_ns < used_before_ns)
            and (not check_open or _idle_on_windows(record.path))
        )
    except OSError:
        return False


def _idle_on_windows(path: Path) -> bool:
    """Probe for active handles immediately before recycling TEMP or receipt files."""
    if sys.platform == "win32":
        import pywintypes
        import win32file

        try:
            handle = win32file.CreateFile(
                str(path),
                win32file.GENERIC_READ,
                0,
                None,
                win32file.OPEN_EXISTING,
                win32file.FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
        except pywintypes.error:
            return False
        handle.Close()
    return True


def _same_empty(path: Path, expected: os.stat_result, policy: Safety) -> bool:
    try:
        if not policy.can_mutate(path) or scan._stamp(path.lstat()) != scan._stamp(
            expected
        ):
            return False
        with os.scandir(path) as children:
            return next(children, None) is None and scan._stamp(
                path.lstat()
            ) == scan._stamp(expected)
    except OSError:
        return False


@contextmanager
def _lock_uv(path: Path | None, policy: Safety) -> Iterator[None]:
    """Coordinate metadata recycling with uv's root .lock. Never create a lock file."""
    if path is None:
        yield
        return
    if not policy.allowed(path):
        raise PermissionError("uv 缓存锁受保护")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
        raise OSError("无法验证 uv 缓存锁")
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "r+b", buffering=0) as lock:
        if not os.path.samestat(info, os.fstat(lock.fileno())):
            raise OSError("uv 缓存锁已变化")
        try:
            if sys.platform == "win32":
                import msvcrt

                # The first byte overlaps uv's whole-file LockFileEx range.
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise OSError("uv 缓存正在使用或不支持加锁") from exc
        if not policy.allowed(path) or not os.path.samestat(info, path.lstat()):
            raise OSError("uv 缓存锁已变化")
        yield


def recycle_rows(
    rows: Sequence[ReviewRow],
    history: History,
    *,
    progress: Progress | None = None,
) -> RecycleResult:
    """Execute only explicitly selected rows. History verifies each validator under its write lock."""
    batch: str | None = None
    completed: list[Path] = []
    issues: list[Issue] = []
    seen: set[Path] = set()
    for row in rows:
        if row.path in seen:
            continue
        seen.add(row.path)
        if row.validate is None or row._policy is None:
            issues.append(Issue(row.path, "此项标记为保留"))
            continue
        if progress is not None:
            progress(row.path)
        try:
            with _lock_uv(row._uv_lock, row._policy):
                if batch is None:
                    batch = history.new_batch("TUI")
                writer = history
                if (
                    row._scope_origin is history.safety
                    and not history.safety.can_mutate(row.path)
                    and row._policy.can_mutate(row.path)
                ):
                    writer = History(history.db_path, row._policy)
                writer.trash(batch, row.path, validate=row.validate)
        except (ValueError, OSError, sqlite3.Error) as exc:
            issues.append(Issue(row.path, str(exc)))
        else:
            completed.append(row.path)
    return RecycleResult(batch, tuple(completed), tuple(issues))


class _Review:
    def __init__(
        self, root: Path, config: Config, safety: Safety, progress: Progress | None
    ) -> None:
        self.root = root.absolute()
        self.config = config
        self.safety = safety
        self.progress = progress
        self.cutoff = time.time() - config.expiry_days * 86400
        self.cutoff_ns = int(self.cutoff * 1_000_000_000)
        self.tool_roots = {
            p for paths in config.global_cache_dirs.values() for p in paths
        }
        self.scopes = set(self.tool_roots)
        self.scopes.update((*config.temp_dirs, *config.messenger_dirs))
        self.rows: dict[Path, ReviewRow] = {}
        self.issues: list[Issue] = []

    def file(
        self,
        record: FileRecord,
        label: str,
        group: str,
        policy: Safety,
        *,
        used_before_ns: int | None = None,
        uv_lock: Path | None = None,
    ) -> None:
        if _same_file(record, policy, used_before_ns):
            check = partial(
                _same_file,
                record,
                policy,
                used_before_ns,
                check_open=used_before_ns is not None,
            )
            self.rows.setdefault(
                record.path,
                ReviewRow(
                    record.path,
                    record.size,
                    label,
                    group,
                    record.mtime_ns,
                    check,
                    policy,
                    uv_lock,
                    self.safety if policy is not self.safety else None,
                ),
            )

    def large(self) -> None:
        files, empty, issues = scan.find_large(
            self.root, self.safety, limit=50, progress=self.progress
        )
        self.issues.extend(issues)
        for item in files:
            if self.owned_by_tool(item.path):
                self.rows[item.path] = ReviewRow(
                    item.path,
                    item.size,
                    "由工具缓存管理",
                    "Top 50",
                    item.mtime_ns,
                    None,
                )
            else:
                self.file(item, "大文件", "Top 50", self.safety)
        for path in empty:
            try:
                info = path.lstat()
                check = partial(_same_empty, path, info, self.safety)
                if (
                    stat.S_ISDIR(info.st_mode)
                    and not self.owned_by_tool(path)
                    and check()
                ):
                    self.rows[path] = ReviewRow(
                        path,
                        0,
                        "空目录",
                        "空目录",
                        info.st_mtime_ns,
                        check,
                        self.safety,
                    )
            except OSError as exc:
                self.issues.append(Issue(path, str(exc)))

    def dedup(self) -> None:
        groups, issues = scan.find_duplicates(
            self.root, self.safety, progress=self.progress
        )
        self.issues.extend(issues)
        for number, group in enumerate(groups, 1):
            title = f"重复组 {number}"
            keep = group.keeper
            self.rows[keep.path] = ReviewRow(
                keep.path, keep.size, "保留最新", title, keep.mtime_ns, None
            )
            for item in group.copies:
                if self.owned_by_tool(item.path):
                    self.rows[item.path] = ReviewRow(
                        item.path,
                        item.size,
                        "由工具缓存管理",
                        title,
                        item.mtime_ns,
                        None,
                    )
                    continue
                check = partial(scan.duplicate_still_safe, group, item, self.safety)
                self.rows[item.path] = ReviewRow(
                    item.path,
                    item.size,
                    "副本",
                    title,
                    item.mtime_ns,
                    check,
                    self.safety,
                )

    def cache(self, cache: scan.Cache, label: str, policy: Safety) -> None:
        self.rows.setdefault(
            cache.path,
            ReviewRow(
                cache.path,
                cache.size,
                "过期缓存",
                label,
                cache.newest_mtime_ns,
                partial(scan.cache_still_safe, cache, self.cutoff, policy),
                policy,
                _scope_origin=self.safety if policy is not self.safety else None,
            ),
        )

    def owned_by_tool(self, path: Path) -> bool:
        return any(path.is_relative_to(scope) for scope in self.tool_roots)

    def project(self) -> None:
        caches, issues = scan.find_caches(
            self.root,
            self.config.cache_names,
            self.cutoff,
            self.safety,
            progress=self.progress,
        )
        self.issues.extend(issues)
        for cache in caches:
            if cache.path != self.root and not any(
                cache.path.is_relative_to(scope) or scope.is_relative_to(cache.path)
                for scope in self.scopes
            ):
                self.cache(cache, "项目构建缓存", self.safety)

    def directory(self, root: Path, policy: Safety) -> bool:
        """Configured cleanup scopes may never be the user's home, its parents or a volume root."""
        if (
            not root.is_absolute()
            or Path.home().is_relative_to(root)
            or root == root.parent
            or not policy.allowed(root)
        ):
            self.issues.append(Issue(root, "已跳过受保护或范围过大的清理位置"))
            return False
        try:
            return stat.S_ISDIR(root.lstat().st_mode)
        except FileNotFoundError:
            return False
        except OSError as exc:
            self.issues.append(Issue(root, str(exc)))
            return False

    def entries(self, root: Path) -> list[Path]:
        try:
            with os.scandir(root) as children:
                return sorted(root / child.name for child in children)
        except OSError as exc:
            self.issues.append(Issue(root, str(exc)))
            return []

    def stale(self, root: Path, policy: Safety) -> Iterator[FileRecord]:
        for event in scan._walk(root, policy, self.progress):
            if isinstance(event, FileRecord) and event.mtime_ns < self.cutoff_ns:
                if event.link_count == 1 and policy.can_mutate(event.path):
                    yield event
            elif isinstance(event, scan._Skipped) and event.issue is not None:
                self.issues.append(Issue(event.path, event.issue))

    def system(self) -> None:
        for root in (*self.config.temp_dirs, *self.config.messenger_dirs):
            if not self.directory(root, self.safety):
                continue
            messenger = root in self.config.messenger_dirs
            group = "聊天接收文件" if messenger else "系统临时文件"
            minimum = self.config.messenger_min_bytes if messenger else 0
            for item in self.stale(root, self.safety):
                if (
                    item.size < minimum
                    or _control_file(item.path)
                    or self.owned_by_tool(item.path)
                    or any(
                        other != root
                        and other.is_relative_to(root)
                        and item.path.is_relative_to(other)
                        for other in self.scopes
                    )
                ):
                    continue
                if messenger and item.path.suffix.casefold() in {
                    ".db",
                    ".sqlite",
                    ".sqlite3",
                }:
                    continue
                self.file(
                    item, "过期文件", group, self.safety, used_before_ns=self.cutoff_ns
                )

    def tool_caches(self) -> None:
        policy = self.safety.for_tool_caches()
        for tool, paths in self.config.global_cache_dirs.items():
            for root in paths:
                if not self.directory(root, policy):
                    continue
                kind = tool.casefold()
                if kind == "yarn" and _berry_root(root):
                    self.berry_archives(root, policy)
                    continue
                buckets = [root] if _bucket(kind, root.name) else self.entries(root)
                for bucket in buckets:
                    if not _bucket(kind, bucket.name) or not self.directory(
                        bucket, policy
                    ):
                        continue
                    try:
                        if bucket != root and (
                            os.path.ismount(bucket)
                            or bucket.lstat().st_dev != root.lstat().st_dev
                        ):
                            continue
                        self.tool_bucket(kind, root, bucket, policy)
                    except OSError as exc:
                        self.issues.append(Issue(bucket, str(exc)))

    def berry_archives(self, root: Path, policy: Safety) -> None:
        # Yarn Berry's global ZIP store is flat. Project-local cache trees
        # must not be discovered recursively from another Yarn cache location.
        for path in self.entries(root):
            if path.suffix.casefold() != ".zip" or not policy.can_mutate(path):
                continue
            if self.progress is not None:
                self.progress(path)
            try:
                info = path.lstat()
                if (
                    stat.S_ISREG(info.st_mode)
                    and not scan._linked(info)
                    and info.st_nlink == 1
                    and info.st_mtime_ns < self.cutoff_ns
                ):
                    self.file(
                        FileRecord.from_stat(path, info),
                        "过期 ZIP（PnP 可引用）",
                        "yarn 全局缓存",
                        policy,
                        used_before_ns=self.cutoff_ns,
                    )
            except OSError as exc:
                self.issues.append(Issue(path, str(exc)))

    def tool_bucket(self, kind: str, root: Path, bucket: Path, policy: Safety) -> None:
        group = f"{kind} 全局缓存"
        if kind == "yarn":
            # Yarn Classic tests package directory existence on cache hits. Recycle
            # complete package entries, never selected files from an unpacked package.
            for package in self.entries(bucket):
                if not package.name.startswith("npm-") or not self.directory(
                    package, policy
                ):
                    continue
                if (
                    os.path.ismount(package)
                    or package.lstat().st_dev != bucket.lstat().st_dev
                ):
                    continue
                caches, issues = scan.find_caches(
                    package, {package.name}, self.cutoff, policy, progress=self.progress
                )
                self.issues.extend(issues)
                for cache in caches:
                    if cache.path == package:
                        self.cache(cache, group, policy)
            return
        uv_lock = None
        if kind == "uv":
            uv_lock = (root.parent if bucket == root else root) / ".lock"
            if not policy.allowed(uv_lock) or not uv_lock.is_file():
                self.issues.append(Issue(bucket, "缺少可验证的 uv 缓存锁"))
                return
        for item in self.stale(bucket, policy):
            if _control_file(item.path):
                continue
            if kind == "uv" and item.path.suffix.casefold() not in {
                ".rkyv",
                ".msgpack",
            }:
                continue
            if (
                kind == "npm"
                and bucket.name == "_cacache"
                and item.path.relative_to(bucket).parts[0] != "content-v2"
            ):
                continue
            if (
                kind == "pip"
                and bucket.name == "wheels"
                and item.path.suffix.lower() != ".whl"
            ):
                continue
            self.file(item, "过期缓存", group, policy, uv_lock=uv_lock)


def _bucket(kind: str, name: str) -> bool:
    if kind == "pip":
        return name in {"http", "http-v2", "wheels"}
    if kind == "npm":
        return name in {"_cacache", "_logs"}
    if kind == "uv":
        return (
            re.fullmatch(r"(?:simple|flat-index|interpreter)-v[0-9]+", name) is not None
        )
    return kind == "yarn" and name in {"v4", "v5", "v6"}


def _berry_root(path: Path) -> bool:
    if path.name.casefold() != "cache":
        return False
    custom = os.environ.get("YARN_GLOBAL_FOLDER")
    return path.parent.name.casefold() == "berry" or (
        custom is not None and path.parent == Path(custom)
    )


def _control_file(path: Path) -> bool:
    name = path.name.casefold()
    return name in {
        ".lock",
        ".gitignore",
        ".ds_store",
        "cachedir.tag",
        "desktop.ini",
    } or name.endswith((".lock", "-wal", "-shm", "-journal"))


def scan_view(
    view: View,
    root: Path,
    config: Config,
    safety: Safety,
    *,
    progress: Progress | None = None,
) -> tuple[list[ReviewRow], list[Issue]]:
    review = _Review(root, config, safety, progress)
    if view == "large":
        review.large()
    elif view == "dedup":
        review.dedup()
    elif view in {"dev", "system", "dev-system"}:
        if view != "system":
            review.project()
            review.tool_caches()
        if view != "dev":
            review.system()
    else:
        raise ValueError(f"未知的扫描类型 {view}")
    return list(review.rows.values()), review.issues
