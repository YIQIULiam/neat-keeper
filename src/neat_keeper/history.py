"""Durable intent journal for local moves and system trash operations."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import sqlite3
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from .safety import plain_local_path


class PathPolicy(Protocol):
    def can_mutate(self, path: Path) -> bool: ...


@dataclass(frozen=True)
class UndoItem:
    batch: str
    source: Path
    destination: Path | None
    status: str
    message: str
    action_id: int


@dataclass(frozen=True)
class JournalEntry:
    local_time: str
    kind: str
    source: Path
    destination: Path | None
    state: str


def send2trash(path: str) -> None:
    """Use the Windows backend that explicitly requests recycling on deletion."""
    if sys.platform == "win32":
        try:
            from send2trash.win.modern import send2trash as recycle
        except ImportError as exc:
            raise OSError("Windows 回收站后端需要 pywin32") from exc
    else:
        from send2trash import send2trash as recycle
    recycle(path)


def _rename_exclusive(source: Path, destination: Path) -> None:
    """Rename on one filesystem. The kernel arbitrates destination collisions."""
    if sys.platform == "win32":
        os.rename(source, destination)
        return
    _rename_posix(source, destination)


def _rename_posix(source: Path, destination: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(destination)
    result: int
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(src, dst, 0x4)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        result = rename(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "当前系统不支持无覆盖重命名")
    if result != 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), str(destination))


def _signature(info: os.stat_result) -> str:
    # Store as text: inode numbers can exceed SQLite's signed integer range.
    return json.dumps(
        [
            info.st_dev,
            info.st_ino,
            stat.S_IFMT(info.st_mode),
            info.st_size,
            info.st_mtime_ns,
        ]
    )


def _current(path: Path) -> str | None:
    try:
        return _signature(path.lstat())
    except FileNotFoundError:
        return None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY, label TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY,
    batch TEXT NOT NULL REFERENCES batches(id),
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    destination TEXT,
    fingerprint TEXT NOT NULL,
    state TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS actions_batch ON actions(batch, id);
"""


class History:
    """Archive moves are reversible by batch. OS trash is restored through the OS."""

    def __init__(self, db_path: Path, safety: PathPolicy) -> None:
        self.db_path = db_path.absolute()
        self.safety = safety

    def _check_db_path(self) -> None:
        for suffix in ("", "-journal", "-wal", "-shm"):
            path = self.db_path.with_name(self.db_path.name + suffix)
            if not plain_local_path(path):
                raise PermissionError(f"历史数据库路径无法验证：{path}")
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                raise PermissionError(f"历史数据库路径必须为独立的普通文件：{path}")

    @contextmanager
    def _connect(self, mode: str) -> Iterator[sqlite3.Connection]:
        self._check_db_path()
        uri = f"{self.db_path.as_uri()}?mode={mode}"
        with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def new_batch(self, label: str) -> str:
        self._check_db_path()
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        batch = uuid4().hex
        with self._connect("rwc") as db:
            db.executescript(_SCHEMA)
            with db:
                db.execute(
                    "INSERT INTO batches(id, label) VALUES (?, ?)", (batch, label)
                )
        return batch

    def _guard(self, path: Path) -> None:
        if not self.safety.can_mutate(path):
            raise PermissionError(f"路径受保护或无法验证：{path}")

    def move(
        self,
        batch: str,
        source: Path,
        destination: Path,
        *,
        validate: Callable[[], bool] | None = None,
    ) -> None:
        """Archive one regular file, creating the category directory if necessary."""
        self._apply(batch, source.absolute(), destination.absolute(), validate)

    def trash(
        self,
        batch: str,
        path: Path,
        *,
        validate: Callable[[], bool] | None = None,
    ) -> None:
        """Recycle one item. Directory validators must check the entire subtree."""
        self._apply(batch, path.absolute(), None, validate)

    def _apply(
        self,
        batch: str,
        source: Path,
        destination: Path | None,
        validate: Callable[[], bool] | None,
    ) -> None:
        self._guard(source)
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode) and (
            destination is not None
            or not stat.S_ISDIR(info.st_mode)
            or validate is None
        ):
            raise ValueError(f"仅支持普通文件或已检查的缓存目录：{source}")
        if destination is not None:
            self._guard(destination)
            if not info.st_ino:
                raise OSError(f"文件系统未提供稳定的文件标识：{source}")
        expected = _signature(info)
        kind = "move" if destination is not None else "trash"
        with self._connect("rw") as db:
            with db:
                cur = db.execute(
                    """INSERT INTO actions(batch, kind, source, destination, fingerprint, state)
                       VALUES (?, ?, ?, ?, ?, 'pending')""",
                    (
                        batch,
                        kind,
                        str(source),
                        str(destination) if destination else None,
                        expected,
                    ),
                )
                action = cur.lastrowid
            # Intent is durable. Serialize the check, filesystem call and final
            # update against other writers, including an overlapping undo.
            with db:
                db.execute("BEGIN IMMEDIATE")
                state = db.execute(
                    "SELECT state FROM actions WHERE id=?", (action,)
                ).fetchone()[0]
                if state != "pending":
                    raise OSError("批次已回滚")
                try:
                    self._guard(source)
                    if validate is not None and not validate():
                        raise OSError(f"文件或清理条件已变化：{source}")
                    self._guard(source)
                    if _current(source) != expected:
                        raise OSError(f"文件已变化：{source}")
                    if destination is None:
                        send2trash(str(source))
                        if os.path.lexists(source):
                            raise OSError(f"回收站操作未完成：{source}")
                    else:
                        self._guard(destination)
                        destination.parent.mkdir(exist_ok=True)
                        self._guard(destination)
                        _rename_exclusive(source, destination)
                except (OSError, ValueError) as exc:
                    db.execute(
                        "UPDATE actions SET state='failed', error=? WHERE id=?",
                        (str(exc), action),
                    )
                    db.commit()
                    raise
                db.execute("UPDATE actions SET state='done' WHERE id=?", (action,))

    def overview(self) -> tuple[int, tuple[JournalEntry, ...]]:
        """Count today's archived files in local time and return recent journal entries."""
        self._check_db_path()
        if not self.db_path.exists():
            return 0, ()
        with self._connect("ro") as db:
            total = db.execute(
                """SELECT COUNT(*) FROM actions WHERE kind='move' AND state IN
                   ('done','undoing','undone') AND created_at >=
                   datetime('now', 'localtime', 'start of day', 'utc')"""
            ).fetchone()[0]
            rows = db.execute(
                """SELECT datetime(created_at, 'localtime'), kind, source, destination, state
                   FROM actions ORDER BY id DESC LIMIT 12"""
            )
            return total, tuple(
                JournalEntry(t, k, Path(s), Path(d) if d else None, state)
                for t, k, s, d, state in rows
            )

    def undo(
        self,
        batch: str | None = None,
        *,
        execute: bool = False,
        only_ids: frozenset[int] | None = None,
    ) -> list[UndoItem]:
        """Preview or reverse moves in reverse order, skipping conflicts per file."""
        self._check_db_path()
        if not self.db_path.exists():
            if batch is not None:
                raise ValueError(f"找不到批次：{batch}")
            return []
        with self._connect("rw" if execute else "ro") as db:
            if batch is None:
                last = db.execute(
                    """SELECT batch FROM actions WHERE kind='move'
                       AND state IN ('pending','done','undoing') ORDER BY id DESC LIMIT 1"""
                ).fetchone()
                if last is None:
                    return []
                batch = last[0]
            elif not db.execute(
                "SELECT 1 FROM batches WHERE id=?", (batch,)
            ).fetchone():
                raise ValueError(f"找不到批次：{batch}")
            rows = db.execute(
                "SELECT * FROM actions WHERE batch=? ORDER BY id DESC", (batch,)
            ).fetchall()
            results: list[UndoItem] = []
            # During preview, later reverse moves change the simulated paths
            # of earlier ones (e.g. a -> b -> c in the same batch).
            projected: dict[Path, str | None] = {}
            for row in rows:
                if only_ids is not None and row["id"] not in only_ids:
                    continue
                if row["state"] == "failed":
                    continue
                if row["kind"] == "trash":
                    message = (
                        "请在系统回收站恢复"
                        if row["state"] == "done"
                        else "回收状态未确认，请核对原路径和系统回收站"
                    )
                    results.append(
                        UndoItem(
                            batch,
                            Path(row["source"]),
                            None,
                            "trash",
                            message,
                            row["id"],
                        )
                    )
                    continue
                results.append(self._undo_move(db, row, execute, projected))
            return results

    def _undo_move(
        self,
        db: sqlite3.Connection,
        row: sqlite3.Row,
        execute: bool,
        projected: dict[Path, str | None],
    ) -> UndoItem:
        archived, original = Path(row["destination"]), Path(row["source"])
        batch, action, expected = row["batch"], row["id"], row["fingerprint"]

        def result(status: str, message: str) -> UndoItem:
            return UndoItem(batch, archived, original, status, message, action)

        def current(path: Path) -> str | None:
            if path in projected:
                return projected[path]
            return _current(path)

        try:
            with db:
                if execute:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute(
                        "SELECT * FROM actions WHERE id=?", (action,)
                    ).fetchone()
                if row["state"] in ("undone", "failed"):
                    return result("already", "操作已结束")
                self._guard(archived)
                self._guard(original)
                here, there = current(archived), current(original)
                if there == expected and here != expected:
                    if execute:
                        db.execute(
                            "UPDATE actions SET state='undone' WHERE id=?", (action,)
                        )
                    return result("already", "文件已在原路径")
                if here != expected:
                    return result("skipped", "归档文件已变化或找不到")
                if there is not None:
                    return result("skipped", "原路径已被占用")
                if not original.parent.is_dir():
                    return result("skipped", "原目录已不存在")
                if not execute:
                    projected[archived] = None
                    projected[original] = expected
                    return result("preview", "可恢复")
                db.execute("UPDATE actions SET state='undoing' WHERE id=?", (action,))
            # Persist inverse intent as well; a retry can reconcile either side.
            with db:
                db.execute("BEGIN IMMEDIATE")
                state = db.execute(
                    "SELECT state FROM actions WHERE id=?", (action,)
                ).fetchone()[0]
                if state == "undone":
                    return result("already", "文件已恢复")
                self._guard(original)
                self._guard(archived)
                if _current(archived) != expected:
                    return result("skipped", "归档文件已变化或找不到")
                _rename_exclusive(archived, original)
                db.execute("UPDATE actions SET state='undone' WHERE id=?", (action,))
                return result("restored", "已恢复")
        except OSError as exc:
            return result("skipped", str(exc))
