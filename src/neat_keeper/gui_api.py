"""Python boundary for the local desktop panel. File actions use journaled snapshots."""

from __future__ import annotations

import os
import secrets
import shutil
import stat
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import mkstemp
from typing import Literal

from .config import Config
from .history import History
from .safety import Safety, valid_state_path
from .scan import Issue
from .service import idle_watch, start_background, stop_watch, watch_status
from .system_clean import ReviewRow, recycle_rows, scan_view
from .tray import open_path

Payload = dict[str, object]
View = Literal["large", "dedup", "dev-system"]


@dataclass
class _Snapshot:
    id: str = field(default_factory=lambda: secrets.token_hex(16))
    cancelled: threading.Event = field(default_factory=threading.Event)
    rows: tuple[ReviewRow, ...] | None = None

    def check(self, _: Path) -> None:
        if self.cancelled.is_set():
            raise ValueError("扫描已更新，请使用最新结果。")


@dataclass
class _Approval:
    run: Callable[[], Payload]
    snapshot: _Snapshot | None
    token: str = field(default_factory=lambda: secrets.token_hex(24))


def _issues(issues: Sequence[Issue]) -> list[Payload]:
    return [{"path": str(issue.path), "message": issue.message} for issue in issues]


class DesktopAPI:
    """Public methods comprise the entire browser bridge. Each window owns one instance."""

    def __init__(
        self, config: Config, choose_directory: Callable[[], str | None] | None = None
    ) -> None:
        self._config = config
        self._choose = choose_directory
        self._policy = Safety(config)
        self._history = History(config.state_dir / "history.sqlite", self._policy)
        self._lock = threading.Lock()
        self._scans: dict[View, _Snapshot] = {}
        self._pending: _Approval | None = None
        self._changing = False
        self._closed = False

    def _discard_scans(self) -> None:
        for scan in self._scans.values():
            scan.cancelled.set()
        self._scans.clear()

    def close(self) -> None:
        """Retire this window's outstanding reviews. Already confirmed work can finish."""
        with self._lock:
            self._closed = True
            self._pending = None
            self._discard_scans()

    def _require_open(self) -> None:
        if self._closed:
            raise ValueError("面板已关闭。")

    def _theme_path(self) -> Path:
        path = self._config.state_dir / "gui-theme.txt"
        if path == self._config.config_path or not valid_state_path(path):
            raise ValueError("外观设置路径受保护。")
        return path

    def _read_theme(self, path: Path) -> str:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return "light"
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("外观设置必须是独立的普通文件。")
        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValueError("外观设置文件已变化。")
            data = stream.read(8)
        if data not in (b"light", b"dark"):
            raise ValueError("外观设置文件内容无效。")
        return data.decode("ascii")

    def theme(self) -> str:
        try:
            return self._read_theme(self._theme_path())
        except (OSError, ValueError):
            return "light"

    def set_theme(self, theme: str) -> Payload:
        if theme not in ("light", "dark"):
            raise ValueError("请选择浅色或深色外观。")
        with self._lock:
            self._require_open()
            path = self._theme_path()
            if theme != self._read_theme(path):
                path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                descriptor, filename = mkstemp(dir=path.parent, prefix=".gui-theme-")
                temporary = Path(filename)
                identity = os.fstat(descriptor)
                try:
                    with os.fdopen(descriptor, "wb") as stream:
                        stream.write(theme.encode("ascii"))
                    self._theme_path()
                    self._read_theme(path)
                    if not os.path.samestat(identity, temporary.lstat()):
                        raise ValueError("外观设置临时文件已变化。")
                    os.replace(temporary, path)
                finally:
                    # Release only our own, unpublished staging file.
                    if (
                        valid_state_path(temporary)
                        and temporary.exists()
                        and os.path.samestat(identity, temporary.lstat())
                    ):
                        temporary.unlink()
        return {"theme": theme}

    def overview(self) -> Payload:
        cfg = self._config
        watch = watch_status(cfg)
        today, recent = self._history.overview()
        home = Path.home()
        disk = shutil.disk_usage(home)
        default_root = next((p for p in reversed(cfg.watch_dirs) if p.is_dir()), home)
        return {
            "theme": self.theme(),
            "today": today,
            "watch": {
                "running": watch.running,
                "execute": watch.execute,
                "pid": watch.pid,
            },
            "disk": {
                "path": str(home),
                "total": disk.total,
                "used": disk.used,
                "free": disk.free,
            },
            "recent": [
                {
                    "time": entry.local_time,
                    "kind": entry.kind,
                    "state": entry.state,
                    "name": entry.source.name,
                    "source": str(entry.source),
                    "destination": str(entry.destination)
                    if entry.destination
                    else None,
                }
                for entry in recent
            ],
            "config": {
                "path": str(cfg.config_path),
                "watch_dirs": [str(p) for p in cfg.watch_dirs],
                "default_root": str(default_root),
                "ignore_paths": [str(p) for p in cfg.ignore_paths],
                "ignore_names": list(cfg.ignore_names),
                "expiry_days": cfg.expiry_days,
                "categories": {
                    name: list(exts) for name, exts in cfg.categories.items()
                },
                "smart_rename": cfg.smart_rename.enabled,
                "ai_rename": bool(
                    cfg.smart_rename.enabled
                    and cfg.smart_rename.base_url
                    and cfg.smart_rename.model
                    and cfg.smart_rename.credential
                ),
            },
        }

    def choose_directory(self) -> Payload:
        with self._lock:
            self._require_open()
        if self._choose is None:
            raise ValueError("当前窗口无法打开目录选择器。")
        return {"path": self._choose()}

    def open_config(self) -> Payload:
        with self._lock:
            self._require_open()
        path = self._config.config_path
        if not valid_state_path(path) or not path.is_file():
            raise ValueError("找不到可安全打开的配置文件。")
        open_path(path)
        return {"message": "已打开配置文件。"}

    def _available(self) -> None:
        self._require_open()
        if self._changing:
            raise ValueError("正在完成上一个操作。")

    def scan(self, view: View, root: str) -> Payload:
        if view not in ("large", "dedup", "dev-system"):
            raise ValueError("未知的扫描类型。")
        current = _Snapshot()
        with self._lock:
            self._available()
            previous = self._scans.get(view)
            if previous:
                previous.cancelled.set()
                if self._pending and self._pending.snapshot is previous:
                    self._pending = None
            self._scans[view] = current
        if not isinstance(root, str) or not root.strip():
            raise ValueError("请选择扫描目录。")
        directory = Path(root).expanduser().absolute()
        if not self._policy.allowed(directory) or not directory.is_dir():
            raise ValueError("目录不存在、受保护或已忽略。")
        rows, issues = scan_view(
            view, directory, self._config, self._policy, progress=current.check
        )
        with self._lock:
            current.check(directory)
            current.rows = tuple(rows)
        return {
            "snapshot": current.id,
            "root": str(directory),
            "rows": [
                {
                    "id": i,
                    "name": r.path.name,
                    "path": str(r.path),
                    "size": r.size,
                    "label": r.label,
                    "group": r.group,
                    "mtime_ms": r.mtime_ns // 1_000_000,
                    "selectable": r.selectable,
                }
                for i, r in enumerate(rows)
            ],
            "issues": _issues(issues),
        }

    def _approve(
        self,
        run: Callable[[], Payload],
        paths: list[str],
        count: int,
        size: int,
        message: str,
        *,
        snapshot: _Snapshot | None = None,
    ) -> Payload:
        # Caller holds _lock. Only the reviewed inputs are retained for execution.
        self._pending = _Approval(run, snapshot)
        return {
            "token": self._pending.token,
            "count": count,
            "size": size,
            "paths": paths,
            "message": message,
        }

    def preview_recycle(self, snapshot: str, ids: list[int]) -> Payload:
        with self._lock:
            self._available()
            self._pending = None
            scan = next((s for s in self._scans.values() if s.id == snapshot), None)
            if scan is None or scan.rows is None:
                raise ValueError("扫描结果已过期，请重新扫描。")
            if not isinstance(ids, list) or not ids:
                raise ValueError("请先勾选文件。")
            if any(type(i) is not int or not 0 <= i < len(scan.rows) for i in ids):
                raise ValueError("勾选项无效。")
            rows = tuple(scan.rows[i] for i in dict.fromkeys(ids))
            if any(not row.selectable for row in rows):
                raise ValueError("勾选内容包含必须保留的文件。")
            return self._approve(
                lambda: self._recycle(rows),
                [str(r.path) for r in rows],
                len(rows),
                sum(r.size for r in rows),
                "清空系统回收站后才可能释放磁盘空间。",
                snapshot=scan,
            )

    def _recycle(self, rows: tuple[ReviewRow, ...]) -> Payload:
        result = recycle_rows(rows, self._history)
        count = len(result.completed)
        message = f"已移入回收站 {count} 项。"
        if result.issues:
            message += f"跳过 {len(result.issues)} 项。"
        return {"count": count, "message": message, "issues": _issues(result.issues)}

    def preview_undo(self) -> Payload:
        with self._lock:
            self._available()
            self._pending = None
            rows = self._history.undo()
            actionable = [r for r in rows if r.status == "preview"]
            if not actionable:
                detail = f" {rows[0].message}" if rows else ""
                return {
                    "token": None,
                    "count": 0,
                    "size": 0,
                    "paths": [],
                    "message": "没有可恢复的归档文件。" + detail,
                }
            batch = actionable[0].batch
            ids = frozenset(r.action_id for r in actionable)
            return self._approve(
                lambda: self._restore(batch, ids),
                [f"{r.source} → {r.destination}" for r in actionable],
                len(ids),
                0,
                "恢复前会暂停运行中的监听；恢复后可手动启动。",
            )

    def _restore(self, batch: str, ids: frozenset[int]) -> Payload:
        if watch_status(self._config).running:
            stop_watch(self._config)
        with idle_watch(self._config):
            results = self._history.undo(batch, execute=True, only_ids=ids)
        count = sum(r.status == "restored" for r in results)
        issues = [Issue(r.source, r.message) for r in results if r.status == "skipped"]
        return {
            "count": count,
            "message": f"已恢复 {count} 项，跳过 {len(issues)} 项。",
            "issues": _issues(issues),
        }

    def cancel_confirmation(self, token: str) -> Payload:
        with self._lock:
            if self._pending and self._pending.token == token:
                self._pending = None
        return {}

    def confirm(self, token: str) -> Payload:
        with self._lock:
            self._available()
            if self._pending is None or self._pending.token != token:
                raise ValueError("确认已失效，请重新预览。")
            action = self._pending.run
            self._pending = None
            self._changing = True
            self._discard_scans()
        try:
            return action()
        finally:
            with self._lock:
                self._changing = False

    def set_watch(self, mode: str) -> Payload:
        with self._lock:
            self._available()
            self._pending = None
            if mode == "execute":
                paths = [str(p) for p in self._config.watch_dirs]
                return self._approve(
                    lambda: self._start_watch(True),
                    paths,
                    len(paths),
                    0,
                    "执行监听会归档稳定文件，并将过期安装包移入回收站。",
                )
            if mode not in ("preview", "stop"):
                raise ValueError("未知的监听模式。")
            self._changing = True
        try:
            if mode == "stop":
                stopped = stop_watch(self._config)
                return {"message": "监听已停止。" if stopped else "监听当前未运行。"}
            return self._start_watch(False)
        finally:
            with self._lock:
                self._changing = False

    def _start_watch(self, execute: bool) -> Payload:
        pid = start_background(self._config, execute=execute)
        mode = "执行" if execute else "预览"
        return {"count": 0, "issues": [], "message": f"{mode}监听已启动 · PID {pid}"}
