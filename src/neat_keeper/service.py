"""Single-instance watcher and detached-process control for macOS and Windows."""

from __future__ import annotations

import errno
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .config import Config
from .history import History
from .safety import Safety, valid_state_path
from .watch import run_watch


def _control_path(config: Config, name: str) -> Path:
    path = config.state_dir / name
    if str(path).casefold() == str(config.config_path).casefold():
        raise ValueError(f"配置文件与监听控制文件重名 {path}")
    if not valid_state_path(path):
        raise ValueError(f"监听控制文件路径受保护 {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"监听控制文件必须是独立的普通文件 {path}")
    return path


@contextmanager
def _lock(
    config: Config, *, create: bool = True, name: str = "watch.lock"
) -> Iterator[bool]:
    """Kernel lock released even on crashes. Never unlink a possibly locked inode."""
    path = _control_path(config, name)
    if create:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a+b" if create else "rb") as stream:
        stream.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            yield False
        else:
            yield True  # Closing the descriptor releases the OS lock.


def _connect(config: Config) -> sqlite3.Connection:
    for suffix in ("-journal", "-wal", "-shm"):
        _control_path(config, f"watch.sqlite{suffix}")
    db = sqlite3.connect(_control_path(config, "watch.sqlite"), timeout=5)
    try:
        db.execute(
            """CREATE TABLE IF NOT EXISTS runs (
                   token TEXT PRIMARY KEY, pid INTEGER, phase TEXT NOT NULL,
                   stop INTEGER NOT NULL DEFAULT 0
               )"""
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS watch_modes (token TEXT PRIMARY KEY, execute INTEGER NOT NULL)"
        )
    except sqlite3.Error:
        db.close()
        raise
    return db


def serve(
    config: Config,
    safety: Safety,
    history: History | None,
    *,
    execute: bool,
    report: Callable[[str], None],
    token: str | None = None,
) -> None:
    session = token or uuid4().hex
    with _lock(config) as acquired:
        if not acquired:
            raise ValueError("已有监听实例正在运行。")
        with closing(_connect(config)) as db:
            with db:
                # We hold the OS lock. Any previous owner left in these states crashed.
                db.execute(
                    "UPDATE runs SET phase='stopped' WHERE phase IN ('starting','ready')"
                )
                previous = db.execute(
                    "SELECT phase, stop FROM runs WHERE token=?", (session,)
                ).fetchone()
                if previous is not None and (previous[0] != "launching" or previous[1]):
                    raise ValueError("监听启动请求已结束。")
                db.execute(
                    """INSERT INTO runs(token, pid, phase) VALUES (?, ?, 'starting')
                       ON CONFLICT(token) DO UPDATE SET pid=excluded.pid, phase=excluded.phase""",
                    (session, os.getpid()),
                )
                db.execute("INSERT INTO watch_modes VALUES (?, ?)", (session, execute))

            def ready() -> None:
                with db:
                    db.execute(
                        "UPDATE runs SET phase='ready' WHERE token=?", (session,)
                    )

            last_check = float("-inf")
            stopping = False

            def should_stop() -> bool:
                nonlocal last_check, stopping
                now = time.monotonic()
                if not stopping and now - last_check >= 0.2:
                    stopping = bool(
                        db.execute(
                            "SELECT stop FROM runs WHERE token=?", (session,)
                        ).fetchone()[0]
                    )
                    last_check = now
                return stopping

            try:
                run_watch(
                    config,
                    safety,
                    history,
                    execute=execute,
                    report=report,
                    ready=ready,
                    should_stop=should_stop,
                )
            finally:
                with db:
                    db.execute(
                        "UPDATE runs SET phase='stopped' WHERE token=?", (session,)
                    )


def start_background(config: Config, *, execute: bool) -> int:
    """Return a PID when this invocation's child has actually started watching."""
    session = uuid4().hex
    with _lock(config) as acquired:
        if not acquired:
            raise ValueError("已有监听实例正在运行。")
        with closing(_connect(config)) as db, db:
            db.execute(
                "INSERT INTO runs(token, phase) VALUES (?, 'launching')", (session,)
            )
    log_path = _control_path(config, "watch.log")
    frozen_cli = (
        Path(sys.executable).with_name("neat-keeper.exe")
        if getattr(sys, "frozen", False)
        else None
    )
    if frozen_cli is not None and frozen_cli.is_file():
        command = [
            str(frozen_cli),
            "--config",
            str(config.config_path),
            "watch",
            "--execute" if execute else "--dry-run",
        ]
    else:
        command = [
            sys.executable,
            "-m",
            "neat_keeper",
            "--config",
            str(config.config_path),
            "watch",
            "--execute" if execute else "--dry-run",
        ]
    env = {
        **os.environ,
        "NEAT_KEEPER_WATCH_TOKEN": session,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
        "NO_COLOR": "1",
    }
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    with closing(_connect(config)) as db:
        try:
            with log_path.open("ab") as log:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    env=env,
                    close_fds=True,
                    creationflags=flags,
                    start_new_session=os.name != "nt",
                )
            # Embedded callers can outlive the child, including on startup timeout.
            threading.Thread(target=process.wait, daemon=True).start()
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise OSError(
                        f"后台监听启动失败（退出码 {process.returncode}），日志 {log_path}"
                    )
                row = db.execute(
                    "SELECT phase, pid FROM runs WHERE token=?", (session,)
                ).fetchone()
                if row is not None and row[0] == "ready" and row[1] is not None:
                    # A Windows venv launcher has a different PID from its interpreter.
                    return int(row[1])
                time.sleep(0.05)
            raise TimeoutError(f"后台监听启动超时，已请求取消，日志 {log_path}")
        except BaseException:
            # A delayed child sees this flag even if it hasn't registered its PID yet.
            with db:
                db.execute("UPDATE runs SET stop=1 WHERE token=?", (session,))
            raise


def stop_watch(config: Config) -> bool:
    """Request a specific run to stop, using the kernel lock to identify stale state."""
    if not _control_path(config, "watch.lock").exists():
        return False
    with _lock(config) as acquired:
        if acquired:
            return False
    with closing(_connect(config)) as db:
        row = db.execute(
            "SELECT token FROM runs WHERE phase IN ('starting','ready') ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return False
        session = row[0]
        with db:
            db.execute("UPDATE runs SET stop=1 WHERE token=?", (session,))
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with _lock(config) as acquired:
                if acquired:
                    return True
            successor = db.execute(
                "SELECT 1 FROM runs WHERE token != ? AND phase IN ('starting','ready')",
                (session,),
            ).fetchone()
            if successor:
                return True
            time.sleep(0.05)
        raise TimeoutError("已请求停止，监听器仍在结束当前操作。")


@dataclass(frozen=True)
class WatchStatus:
    running: bool
    execute: bool | None = None
    pid: int | None = None


def watch_status(config: Config) -> WatchStatus:
    """Read the live lock and control row; opening a dashboard creates no files."""
    idle = WatchStatus(False)
    database = _control_path(config, "watch.sqlite")
    if not database.exists() or not _control_path(config, "watch.lock").exists():
        return idle
    for suffix in ("-journal", "-wal", "-shm"):
        _control_path(config, f"watch.sqlite{suffix}")
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT token, pid FROM runs WHERE phase IN ('starting','ready') ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return idle
        with _lock(config, create=False) as acquired:
            if acquired:
                return idle
        mode = None
        # A running v0.1 instance doesn't publish its mode.
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='watch_modes'"
        ).fetchone():
            mode = db.execute(
                "SELECT execute FROM watch_modes WHERE token=?", (row[0],)
            ).fetchone()
        return WatchStatus(True, bool(mode[0]) if mode else None, int(row[1]))


@contextmanager
def idle_watch(config: Config) -> Iterator[None]:
    """Prevent a watcher from starting while a tray action operates on its paths."""
    with _lock(config) as acquired:
        if not acquired:
            raise ValueError("监听器正在运行，请先暂停自动整理。")
        yield


@contextmanager
def tray_instance(config: Config) -> Iterator[None]:
    with _lock(config, name="tray.lock") as acquired:
        if not acquired:
            raise ValueError("neat-keeper 托盘已在运行。")
        yield


def watch_log_path(config: Config) -> Path:
    return _control_path(config, "watch.log")
