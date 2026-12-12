"""Read-only scanners and mutation-time checks shared by the CLI commands."""

from __future__ import annotations

import hashlib
import heapq
import os
import stat
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TypeAlias

if TYPE_CHECKING:
    from .safety import Safety

Progress: TypeAlias = Callable[[Path], None]
_Stamp: TypeAlias = tuple[int, int, int, int, int, int, int]


def _stamp(info: os.stat_result) -> _Stamp:
    # Reading a file may update atime. It must not invalidate a read-only scan.
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


@dataclass(frozen=True)
class FileRecord:
    path: Path
    size: int
    mtime_ns: int
    _stamp: _Stamp

    @property
    def link_count(self) -> int:
        return self._stamp[3]

    @classmethod
    def from_stat(cls, path: Path, info: os.stat_result) -> FileRecord:
        return cls(path, info.st_size, info.st_mtime_ns, _stamp(info))


@dataclass(frozen=True)
class Issue:
    path: Path
    message: str


@dataclass(frozen=True)
class Cache:
    path: Path
    size: int
    newest_mtime_ns: int
    fingerprint: bytes


@dataclass(frozen=True)
class DuplicateGroup:
    keeper: FileRecord
    copies: tuple[FileRecord, ...]
    digest: str


@dataclass(frozen=True)
class _Directory:
    path: Path
    info: os.stat_result


@dataclass(frozen=True)
class _End:
    directory: _Directory
    empty: bool


@dataclass(frozen=True)
class _Skipped:
    path: Path
    issue: str | None = None


_Event: TypeAlias = _Directory | _End | FileRecord | _Skipped


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _walk(root: Path, safety: Safety, progress: Progress | None) -> Iterator[_Event]:
    """Emit paired enter/leave events. A skipped child makes its parent incomplete."""
    root = root.absolute()
    tasks: list[Path | _End] = [root]
    device: int | None = None
    while tasks:
        task = tasks.pop()
        if isinstance(task, _End):
            directory = task.directory
            try:
                if not safety.allowed(directory.path) or _stamp(
                    directory.path.lstat()
                ) != _stamp(directory.info):
                    raise OSError("目录在扫描过程中发生变化")
            except OSError as exc:
                yield _Skipped(directory.path, str(exc))
                yield _End(directory, False)
            else:
                yield task
            continue

        path = task
        if progress is not None:
            progress(path)
        try:
            if not safety.allowed(path):
                yield _Skipped(
                    path, "扫描目录受保护、已忽略或无法访问" if path == root else None
                )
                continue
            info = path.lstat()
            is_dir = stat.S_ISDIR(info.st_mode)
            if _linked(info) or (
                path != root
                and (info.st_dev != device or (is_dir and os.path.ismount(path)))
            ):
                yield _Skipped(
                    path, "扫描目录是链接或重解析点" if path == root else None
                )
                continue
            if path == root:
                if not is_dir:
                    yield _Skipped(path, "扫描起点必须是目录")
                    continue
                device = info.st_dev
            if stat.S_ISREG(info.st_mode):
                yield FileRecord.from_stat(path, info)
            elif is_dir:
                directory = _Directory(path, info)
                yield directory
                try:
                    with os.scandir(path) as entries:
                        names = sorted(entry.name for entry in entries)
                except OSError as exc:
                    yield _Skipped(path, str(exc))
                    yield _End(directory, False)
                    continue
                tasks.append(_End(directory, not names))
                tasks.extend(path / name for name in reversed(names))
            else:
                yield _Skipped(path)
        except OSError as exc:
            yield _Skipped(path, str(exc))


class _CacheFrame:
    """Incremental subtree digest. Only allocate inside a candidate cache."""

    def __init__(
        self, directory: _Directory, result_start: int, is_candidate: bool
    ) -> None:
        self.result_start = result_start
        self.is_candidate = is_candidate
        self.size = 0
        self.newest = directory.info.st_mtime_ns
        self.complete = True
        self.hasher = hashlib.sha256(repr(_stamp(directory.info)).encode("ascii"))

    def add(self, name: str, size: int, newest: int, evidence: bytes) -> None:
        self.size += size
        self.newest = max(self.newest, newest)
        component = os.fsencode(name)
        self.hasher.update(len(component).to_bytes(8, "big"))
        self.hasher.update(component)
        self.hasher.update(len(evidence).to_bytes(8, "big"))
        self.hasher.update(evidence)


def find_caches(
    root: Path,
    names: Collection[str],
    cutoff: float,
    safety: Safety,
    *,
    progress: Progress | None = None,
) -> tuple[list[Cache], list[Issue]]:
    """Find disjoint, fully inspected cache trees older than a Unix timestamp."""
    limit_ns = int(cutoff * 1_000_000_000)
    configured = {os.path.normcase(name) for name in names}
    matches: list[Cache] = []
    issues: list[Issue] = []
    frames: list[_CacheFrame | None] = []
    for event in _walk(root, safety, progress):
        frame = frames[-1] if frames else None
        if isinstance(event, _Skipped):
            if frame is not None:
                frame.complete = False
            if event.issue is not None:
                issues.append(Issue(event.path, event.issue))
        elif isinstance(event, _Directory):
            candidate = os.path.normcase(event.path.name) in configured
            child = (
                _CacheFrame(event, len(matches), candidate)
                if candidate or frame
                else None
            )
            frames.append(child)
        elif isinstance(event, FileRecord):
            if frame is not None:
                frame.add(
                    event.path.name,
                    event.size,
                    event.mtime_ns,
                    repr(event._stamp).encode("ascii"),
                )
        else:
            frames.pop()
            if frame is None:
                continue
            path = event.directory.path
            digest = frame.hasher.digest()
            if (
                frame.is_candidate
                and frame.complete
                and frame.newest < limit_ns
                and safety.can_mutate(path)
            ):
                # A stale enclosing cache covers any stale children already found.
                del matches[frame.result_start :]
                matches.append(Cache(path, frame.size, frame.newest, digest))
            parent = frames[-1] if frames else None
            if parent is not None:
                parent.complete &= frame.complete
                parent.add(path.name, frame.size, frame.newest, digest)
    return matches, issues


def cache_still_safe(cache: Cache, cutoff: float, safety: Safety) -> bool:
    """Recheck every recorded descendant, its metadata and exclusions before trashing."""
    current, issues = find_caches(cache.path, {cache.path.name}, cutoff, safety)
    return not issues and cache in current


def _unchanged(record: FileRecord, safety: Safety) -> bool:
    return safety.allowed(record.path) and _stamp(record.path.lstat()) == record._stamp


def _hash(record: FileRecord, safety: Safety, *, prefix: bool) -> str:
    if not _unchanged(record, safety):
        raise OSError("文件在计算哈希前已变化")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(record.path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        # Windows synthesizes executable bits from the pathname and can expose
        # different ctime semantics through fstat. Compare shared fields here.
        device, inode = record._stamp[:2]
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_dev != device
            or opened.st_ino != inode
            or opened.st_nlink != record.link_count
            or opened.st_size != record.size
            or opened.st_mtime_ns != record.mtime_ns
        ):
            raise OSError("文件在计算哈希前已被替换")
        digest = hashlib.sha256()
        if prefix:
            digest.update(stream.read(4096))
        else:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
        if _stamp(os.fstat(stream.fileno())) != _stamp(opened) or not _unchanged(
            record, safety
        ):
            raise OSError("文件在计算哈希时发生变化")
    return digest.hexdigest()


def _by_hash(
    files: list[FileRecord],
    safety: Safety,
    issues: list[Issue],
    *,
    prefix: bool,
) -> dict[str, list[FileRecord]]:
    buckets: dict[str, list[FileRecord]] = defaultdict(list)
    for record in files:
        try:
            digest = _hash(record, safety, prefix=prefix)
        except OSError as exc:
            issues.append(Issue(record.path, str(exc)))
        else:
            buckets[digest].append(record)
    return buckets


def find_duplicates(
    root: Path,
    safety: Safety,
    *,
    progress: Progress | None = None,
) -> tuple[list[DuplicateGroup], list[Issue]]:
    """Group singly linked regular files by size, prefix SHA256, then full SHA256."""
    sizes: dict[int, list[FileRecord]] = defaultdict(list)
    issues: list[Issue] = []
    for event in _walk(root, safety, progress):
        if isinstance(event, FileRecord):
            if event.link_count == 1:
                sizes[event.size].append(event)
        elif isinstance(event, _Skipped) and event.issue is not None:
            issues.append(Issue(event.path, event.issue))
    groups: list[DuplicateGroup] = []
    for files in sizes.values():
        if len(files) < 2:
            continue
        for bucket in _by_hash(files, safety, issues, prefix=True).values():
            if len(bucket) < 2:
                continue
            for digest, copies in _by_hash(
                bucket, safety, issues, prefix=False
            ).items():
                if len(copies) >= 2:
                    copies.sort(key=lambda item: (-item.mtime_ns, str(item.path)))
                    groups.append(DuplicateGroup(copies[0], tuple(copies[1:]), digest))
    groups.sort(key=lambda group: (-group.keeper.size, str(group.keeper.path)))
    return groups, issues


def duplicate_still_safe(
    group: DuplicateGroup, copy: FileRecord, safety: Safety
) -> bool:
    """Verify the selected copy and its retained counterpart immediately before trashing."""
    keeper = group.keeper
    if (
        copy.path == keeper.path
        or copy not in group.copies
        or not safety.can_mutate(copy.path)
    ):
        return False
    try:
        return (
            _hash(copy, safety, prefix=False) == group.digest
            and _hash(keeper, safety, prefix=False) == group.digest
            and _unchanged(copy, safety)
            and _unchanged(keeper, safety)
        )
    except OSError:
        return False


def find_large(
    root: Path,
    safety: Safety,
    *,
    limit: int = 30,
    progress: Progress | None = None,
) -> tuple[list[FileRecord], list[Path], list[Issue]]:
    """Stream a bounded top-N and collect physically empty subdirectories."""
    if limit < 1:
        raise ValueError("显示数量必须大于零")
    root = root.absolute()
    issues: list[Issue] = []
    empty: list[Path] = []

    def regular_files() -> Iterator[FileRecord]:
        for event in _walk(root, safety, progress):
            if isinstance(event, FileRecord):
                yield event
            elif (
                isinstance(event, _End) and event.empty and event.directory.path != root
            ):
                empty.append(event.directory.path)
            elif isinstance(event, _Skipped) and event.issue is not None:
                issues.append(Issue(event.path, event.issue))

    files = heapq.nsmallest(
        limit, regular_files(), key=lambda item: (-item.size, str(item.path))
    )
    return files, sorted(empty), issues
