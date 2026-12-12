"""Organize stable downloads and expire installers within the watched folders."""

from __future__ import annotations

import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from watchdog.events import (
    FileSystemEvent,
    FileSystemEventHandler,
    FileSystemMovedEvent,
)
from watchdog.observers import Observer

from .config import Config
from .history import History
from .renamer import RenamePlanner
from .safety import Safety


@dataclass(frozen=True)
class _Plan:
    """The file identity and exact action must agree across stability samples."""

    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int
    # None means recycle this expired installer.
    archive_folder: Path | None


@dataclass(frozen=True)
class _Pending:
    plan: _Plan
    since: float


class WatchWorker:
    """Single-threaded reconciliation. The OS observer only queues event paths."""

    def __init__(
        self,
        config: Config,
        safety: Safety,
        history: History | None,
        roots: Iterable[Path],
        *,
        execute: bool,
        report: Callable[[str], None],
        monotonic: Callable[[], float] = time.monotonic,
        wall_time: Callable[[], float] = time.time,
        archive_only: bool = False,
    ) -> None:
        if execute and history is None:
            raise ValueError("执行模式需要操作历史数据库。")
        self.config = config
        self.safety = safety
        self.history = history
        self.execute = execute
        self.report = report
        self.monotonic = monotonic
        self.wall_time = wall_time
        self.archive_only = archive_only
        self._once_batch: str | None = None
        self.naming = RenamePlanner(config.smart_rename, monotonic)
        self._roots = frozenset(roots)
        self._owners: dict[Path, Path] = {}
        for root in self._roots:
            for folder in config.categories:
                self._owners[root / folder] = root
        self._owners.update((root, root) for root in self._roots)
        self._rules = sorted(
            (
                (suffix, folder)
                for folder, suffixes in config.categories.items()
                for suffix in suffixes
            ),
            key=lambda rule: len(rule[0]),
            reverse=True,
        )
        self._installers = tuple(config.installers)
        self._pending: dict[Path, _Pending] = {}
        self._previewed: dict[Path, _Plan] = {}

    def _sample(self, path: Path) -> _Plan | None:
        root = self._owners.get(path.parent)
        if root is None:
            return None
        name = path.name.casefold()
        installer = name.endswith(self._installers)
        folder = None
        if path.parent == root:
            folder = next(
                (folder for ext, folder in self._rules if name.endswith(ext)), None
            )
        if not installer and folder is None:
            return None
        if not self.safety.can_mutate(path):
            return None
        try:
            info = path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or not info.st_ino
                or info.st_dev != root.lstat().st_dev
            ):
                return None
        except FileNotFoundError:
            return None
        cutoff = self.wall_time() - self.config.expiry_days * 86400
        if installer and not self.archive_only and info.st_atime < cutoff:
            target = None
        elif folder is not None:
            target = root / folder
            if not self.safety.allowed(target):
                return None
        else:
            return None
        return _Plan(
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            target,
        )

    def consider(self, path: Path, *, event: bool = False) -> None:
        try:
            plan = self._sample(path)
        except OSError as error:
            self.report(f"跳过 {path}（{error}）")
            plan = None
        if plan is None or self._previewed.get(path) == plan:
            self._pending.pop(path, None)
            if plan is None:
                self._previewed.pop(path, None)
                self.naming.forget(path)
            return
        self._previewed.pop(path, None)
        pending = self._pending.get(path)
        if event or pending is None or pending.plan != plan:
            self._pending[path] = _Pending(plan, self.monotonic())

    def reconcile(self, should_stop: Callable[[], bool] | None = None) -> None:
        """Discover missed events and archived installers without entering other trees."""
        missing = set(self._previewed)
        for folder, root in self._owners.items():
            if not self.safety.allowed(folder):
                continue
            try:
                directory = folder.lstat()
                if (
                    not stat.S_ISDIR(directory.st_mode)
                    or directory.st_dev != root.lstat().st_dev
                ):
                    continue
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if should_stop is not None and should_stop():
                            return
                        path = folder / entry.name
                        missing.discard(path)
                        self.consider(path)
            except FileNotFoundError:
                continue
            except OSError as error:
                self.report(f"跳过目录 {folder}（{error}）")
        for path in missing:
            self._previewed.pop(path, None)

    def _destination(self, source: Path, folder: Path, plan: _Plan) -> Path | None:
        """Choose a collision suffix; the move itself also enforces no-overwrite."""
        suffix = next(
            ext for ext, _ in self._rules if source.name.casefold().endswith(ext)
        )
        # Use original characters even when Unicode case folding changes their length.
        stem = source.name.rsplit(".", suffix.count("."))[0]
        ending = source.name[len(stem) :]
        proposed = self.naming.suggest(
            source,
            ending,
            plan,
            network=self.execute,
            valid=lambda: self._sample(source) == plan,
        )
        if proposed is None:
            return None
        original = folder / proposed
        stem = proposed[: -len(ending)]
        candidate = original
        counter = 0
        while os.path.lexists(candidate):
            counter += 1
            candidate = folder / f"{stem} ({counter}){ending}"
        if not self.safety.can_mutate(candidate):
            raise PermissionError(f"归档位置受保护 {candidate}")
        return candidate

    def tick(self, should_stop: Callable[[], bool] | None = None) -> None:
        """Finish candidates after a second sample and revalidate inside the journal operation."""
        batch = self._once_batch
        for path in sorted(self._pending):
            if should_stop is not None and should_stop():
                break
            self.consider(path)
            pending = self._pending.get(path)
            if (
                pending is None
                or self.monotonic() - pending.since < self.config.stable_seconds
            ):
                continue
            plan = pending.plan
            try:
                destination = (
                    self._destination(path, plan.archive_folder, plan)
                    if plan.archive_folder
                    else None
                )
                if plan.archive_folder is not None and destination is None:
                    continue  # Pending AI; other paths are ready to process.
                del self._pending[path]
                action = (
                    f"归档 {path} → {destination}"
                    if destination
                    else f"回收安装包 {path}"
                )
                if not self.execute:
                    self.report(f"预览 · {action}（{plan.size:,} B）")
                    self._previewed[path] = plan
                    continue
                assert self.history is not None
                if batch is None:
                    batch = self.history.new_batch(
                        "organize" if self.archive_only else "watch"
                    )
                    if self.archive_only:
                        self._once_batch = batch

                def validate(source: Path = path, expected: _Plan = plan) -> bool:
                    return self._sample(source) == expected

                if destination is None:
                    self.history.trash(batch, path, validate=validate)
                else:
                    self.history.move(batch, path, destination, validate=validate)
                self.report(f"已{action}（{plan.size:,} B，批次 {batch}）")
            except (OSError, ValueError, sqlite3.Error) as error:
                self._pending.pop(path, None)
                self.report(f"跳过 {path}（{error}）")

    @property
    def has_pending(self) -> bool:
        return bool(self._pending)


def organize_once(
    config: Config, *, execute: bool, report: Callable[[str], None]
) -> None:
    """One snapshot of the watched roots, with the same stable-write gate as the daemon."""
    safety = Safety(config)
    roots = [
        root for root in config.watch_dirs if safety.allowed(root) and root.is_dir()
    ]
    if not roots:
        raise ValueError("没有可用的监听目录。")
    journal = History(config.state_dir / "history.sqlite", safety) if execute else None
    worker = WatchWorker(
        config,
        safety,
        journal,
        roots,
        execute=execute,
        report=report,
        archive_only=True,
    )
    worker.reconcile()
    if worker.has_pending:
        time.sleep(config.stable_seconds)
        worker.tick()
        deadline = time.monotonic() + config.smart_rename.timeout_seconds + 0.1
        while worker.has_pending and time.monotonic() < deadline:
            time.sleep(0.05)
            worker.tick()
        if worker.has_pending:
            report("本次略过仍在写入的文件。")
    report("单次整理检查已结束。")


class _EventInbox(FileSystemEventHandler):
    """Coalesce noisy OS events. Reconciliation covers losses or queue overflows."""

    def __init__(self) -> None:
        super().__init__()
        self._condition = threading.Condition()
        self._paths: set[Path] = set()

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.is_directory or event.event_type not in {
            "created",
            "modified",
            "moved",
            "closed",
        }:
            return
        name = (
            event.dest_path
            if isinstance(event, FileSystemMovedEvent)
            else event.src_path
        )
        if name:
            with self._condition:
                self._paths.add(Path(os.fsdecode(name)))
                self._condition.notify()

    def drain(self, timeout: float) -> set[Path]:
        with self._condition:
            self._condition.wait_for(lambda: bool(self._paths), timeout)
            paths = self._paths
            self._paths = set()
            return paths


def run_watch(
    config: Config,
    safety: Safety,
    history: History | None,
    *,
    execute: bool,
    report: Callable[[str], None],
    ready: Callable[[], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> None:
    roots: list[Path] = []
    for root in config.watch_dirs:
        if safety.allowed(root) and root.is_dir():
            if root not in roots:
                roots.append(root)
        else:
            report(f"跳过不可监听的目录 {root}")
    if not roots:
        raise ValueError("没有可监听的目录，请检查 config.yaml 中的监听路径。")
    worker = WatchWorker(config, safety, history, roots, execute=execute, report=report)
    observer = Observer()
    inbox = _EventInbox()
    for root in roots:
        observer.schedule(inbox, str(root), recursive=False)
    try:
        observer.start()
        worker.reconcile(should_stop)
        report(f"{'执行' if execute else '预览'}监听 · {', '.join(map(str, roots))}")
        if ready is not None:
            ready()
        tick_interval = min(1.0, config.stable_seconds)
        next_tick = time.monotonic() + tick_interval
        next_sweep = time.monotonic() + config.sweep_seconds
        while should_stop is None or not should_stop():
            timeout = max(0.0, min(next_tick, next_sweep) - time.monotonic())
            paths = inbox.drain(timeout)
            if should_stop is not None and should_stop():
                break
            for path in paths:
                worker.consider(path, event=True)
            if time.monotonic() >= next_sweep:
                worker.reconcile(should_stop)
                next_sweep = time.monotonic() + config.sweep_seconds
            if time.monotonic() >= next_tick:
                worker.tick(should_stop)
                next_tick = time.monotonic() + tick_interval
    finally:
        observer.stop()
        if observer.is_alive():
            observer.join()
