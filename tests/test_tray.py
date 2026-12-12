from __future__ import annotations

import shlex
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from neat_keeper import service, tray, watch
from neat_keeper.config import Config, load_config
from neat_keeper.history import History
from neat_keeper.safety import Safety


@pytest.fixture
def config(tmp_path: Path) -> Config:
    state = tmp_path / "state"
    return load_config(state / "config.yaml", state_dir=state)


def test_live_status_readonly_and_legacy_mode(config: Config) -> None:
    before = list(config.state_dir.iterdir())
    assert not service.watch_status(config).running
    assert list(config.state_dir.iterdir()) == before
    with closing(sqlite3.connect(config.state_dir / "watch.sqlite")) as db, db:
        db.execute("CREATE TABLE runs (token TEXT, phase TEXT, pid INTEGER)")
        db.execute("INSERT INTO runs VALUES ('session', 'ready', 123)")
    with service._lock(config) as held:
        assert held
        assert service.watch_status(config) == service.WatchStatus(True, None, 123)
        with closing(sqlite3.connect(config.state_dir / "watch.sqlite")) as db, db:
            db.execute("CREATE TABLE watch_modes (token TEXT, execute INTEGER)")
            db.execute("INSERT INTO watch_modes VALUES ('session', 1)")
        assert service.watch_status(config) == service.WatchStatus(True, True, 123)
    assert not service.watch_status(config).running


def test_organize_resumes_mode_and_undo_stays_paused(
    config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[bool] = []
    state = service.WatchStatus(True, True, 123)

    def stop(cfg: Config) -> bool:
        nonlocal state
        state = service.WatchStatus(False)
        return True

    def start(cfg: Config, *, execute: bool) -> int:
        nonlocal state
        state = service.WatchStatus(True, execute, 321)
        started.append(execute)
        return 321

    monkeypatch.setattr(tray, "watch_status", lambda _: state)
    monkeypatch.setattr(tray, "start_background", start)
    monkeypatch.setattr(tray, "stop_watch", stop)
    original, archived = tmp_path / "example.pdf", tmp_path / "Books/example.pdf"
    original.write_bytes(b"document")

    def organize(cfg: Config, *, execute: bool, report: Callable[[str], None]) -> None:
        assert execute and not state.running
        journal = History(cfg.state_dir / "history.sqlite", Safety(cfg))
        journal.move(journal.new_batch("organize"), original, archived)
        report(str(archived))

    monkeypatch.setattr(watch, "organize_once", organize, raising=False)
    actions = tray.TrayActions(config, execute=False)
    actions.organize()
    assert started == [True] and archived.is_file()
    assert str(archived) in (config.state_dir / "watch.log").read_text(encoding="utf-8")
    actions.undo()
    assert original.read_bytes() == b"document" and not state.running
    actions.toggle()
    assert started == [True, True]


def test_open_panel_passes_file_paths_as_single_arguments(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = replace(
        config, config_path=config.config_path.with_name("O'Brien & work.yaml")
    )
    windows = Mock()
    monkeypatch.setattr(subprocess, "Popen", windows)
    monkeypatch.setattr(subprocess, "CREATE_NEW_CONSOLE", 16, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    tray.open_panel(cfg)
    argv = windows.call_args.args[0]
    assert Path(argv[0]).name == "python.exe"
    assert argv[1:] == ["-m", "neat_keeper", "--config", str(cfg.config_path), "ui"]
    assert windows.call_args.kwargs == {"creationflags": 16}
    mac = Mock()
    monkeypatch.setattr(subprocess, "run", mac)
    monkeypatch.setattr(sys, "platform", "darwin")
    tray.open_panel(cfg)
    args = mac.call_args.args[0]
    assert str(cfg.config_path) not in args[2]
    assert shlex.split(args[-1]) == [
        "exec",
        sys.executable,
        "-m",
        "neat_keeper",
        "--config",
        str(cfg.config_path),
        "ui",
    ]


def test_tray_menu_dynamic_badge_and_preview_start(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tray, "_on_ui", lambda callback: callback())
    monkeypatch.setattr(tray, "tray_instance", lambda _: nullcontext())
    started = threading.Event()
    mode: list[bool] = []
    labels: dict[str, Callable[[], None]] = {}
    state = service.WatchStatus(False)

    def start(cfg: Config, *, execute: bool) -> int:
        nonlocal state
        mode.append(execute)
        state = service.WatchStatus(True, execute, 123)
        started.set()
        return 123

    def item(
        text: str | Callable[[object], str], action: Callable[[], None], **kwargs: bool
    ) -> None:
        labels[text(None) if callable(text) else text] = action

    class Menu:
        SEPARATOR = object()

        def __init__(self, *args: object) -> None:
            pass

    class Icon:
        visible = False
        title = ""
        icon = tray.icon_image(False)

        def __init__(self, *args: object) -> None:
            self.stopped = False
            self.green = threading.Event()

        def run(self, setup: Callable[[Icon], None]) -> None:
            thread = threading.Thread(target=setup, args=(self,), daemon=True)
            thread.start()
            try:
                assert started.wait(5) and self.green.wait(5)
                assert self.icon.tobytes() == tray.icon_image(True).tobytes()
            finally:
                labels["退出"]()
                thread.join(5)
            assert self.stopped and not thread.is_alive()

        def stop(self) -> None:
            self.stopped = True

        def update_menu(self) -> None:
            if self.title.endswith("预览监听"):
                self.green.set()

        def notify(self, message: str, title: str) -> None:
            raise AssertionError(message)

    monkeypatch.setattr(tray, "start_background", start)
    monkeypatch.setattr(tray, "stop_watch", lambda _: True)
    monkeypatch.setattr(tray, "watch_status", lambda _: state)
    monkeypatch.setitem(
        sys.modules, "pystray", SimpleNamespace(Menu=Menu, MenuItem=item, Icon=Icon)
    )
    tray.run_tray(config)
    assert mode == [False]
    assert {
        "打开交互面板",
        "立即整理一次（执行）",
        "撤销最近一次归档（执行并暂停）",
        "打开配置文件夹",
        "退出",
    } <= labels.keys()
    assert tray.icon_image(True).tobytes() != tray.icon_image(False).tobytes()
