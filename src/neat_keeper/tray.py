"""Native tray controls. File operations share the CLI's organiser and journal."""

from __future__ import annotations

import argparse
import ctypes
import importlib
import os
import queue
import shlex
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Protocol

from PIL import Image, ImageDraw

from .config import Config, load_config
from .history import History
from .safety import Safety
from .service import (
    WatchStatus,
    idle_watch,
    start_background,
    stop_watch,
    tray_instance,
    watch_log_path,
    watch_status,
)


def open_path(path: Path) -> None:
    """Open a directory in the file manager or a configuration file in a text editor."""
    path = path.absolute()
    if sys.platform == "win32":
        if path.is_dir():
            os.startfile(str(path))
        else:
            editor = Path(os.environ["SystemRoot"]) / "System32/notepad.exe"
            subprocess.Popen([str(editor), str(path)])
    elif sys.platform == "darwin":
        subprocess.run(
            ["/usr/bin/open", *([] if path.is_dir() else ["-t"]), str(path)], check=True
        )
    else:
        raise OSError("打开桌面文件仅支持 macOS 和 Windows。")


def open_desktop(config: Config) -> None:
    """Start the graphical window directly, keeping the tray event loop free."""
    python = Path(sys.executable).absolute()
    if getattr(sys, "frozen", False):
        gui_exe = python.with_name("neat-keeper-gui.exe")
        if gui_exe.is_file():
            subprocess.Popen([str(gui_exe), "--config", str(config.config_path)])
            return
    if sys.platform == "win32":
        python = python.with_name("pythonw.exe")
    subprocess.Popen(
        [str(python), "-m", "neat_keeper.gui", "--config", str(config.config_path)]
    )


def open_panel(config: Config) -> None:
    """Launch an interactive terminal, preserving custom paths as single arguments."""
    python = Path(sys.executable).absolute()
    frozen_cli = (
        python.with_name("neat-keeper.exe") if getattr(sys, "frozen", False) else None
    )
    if frozen_cli is not None and frozen_cli.is_file():
        argv = [str(frozen_cli), "--config", str(config.config_path), "ui"]
    else:
        if sys.platform == "win32":
            python = python.with_name("python.exe")
        argv = [str(python), "-m", "neat_keeper", "--config", str(config.config_path), "ui"]
    if sys.platform == "win32":
        subprocess.Popen(argv, creationflags=subprocess.CREATE_NEW_CONSOLE)
    elif sys.platform == "darwin":
        script = (
            "on run argv\n"
            'tell application id "com.apple.Terminal"\n'
            "activate\n"
            "do script (item 1 of argv)\n"
            "end tell\n"
            "end run"
        )
        subprocess.run(
            ["/usr/bin/osascript", "-e", script, "exec " + shlex.join(argv)], check=True
        )
    else:
        raise OSError("打开交互终端仅支持 macOS 和 Windows。")


def icon_image(running: bool) -> Image.Image:
    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    fill = "#18825b" if running else "#747b84"
    draw.rounded_rectangle((3, 9, 31, 42), radius=6, fill=fill)
    draw.rounded_rectangle((3, 18, 61, 56), radius=8, fill=fill)
    if running:
        draw.line([(19, 37), (28, 45), (46, 27)], fill="white", width=5)
    else:
        for x in (24, 36):
            draw.rounded_rectangle((x, 27, x + 5, 46), radius=1, fill="white")
    return image


class TrayActions:
    def __init__(self, config: Config, *, execute: bool) -> None:
        self.config = config
        self.resume_execute = execute

    def start(self) -> None:
        status = watch_status(self.config)
        if status.running:
            self.resume_execute = bool(status.execute)
        else:
            start_background(self.config, execute=self.resume_execute)

    def toggle(self) -> None:
        status = watch_status(self.config)
        if status.running:
            self.resume_execute = bool(status.execute)
            stop_watch(self.config)
        else:
            start_background(self.config, execute=self.resume_execute)

    def organize(self) -> str:
        from .watch import organize_once

        cfg = load_config(self.config.config_path, state_dir=self.config.state_dir)
        status = watch_status(cfg)
        if status.running:
            stop_watch(cfg)
        try:
            with (
                idle_watch(cfg),
                watch_log_path(cfg).open("a", encoding="utf-8") as stream,
            ):

                def report(message: str) -> None:
                    print(message, file=stream, flush=True)

                organize_once(cfg, execute=True, report=report)
        finally:
            if status.running and not watch_status(cfg).running:
                start_background(cfg, execute=bool(status.execute))
        return "本次整理已结束，可在交互面板查看日志。"

    def undo(self) -> str:
        cfg = load_config(self.config.config_path, state_dir=self.config.state_dir)
        status = watch_status(cfg)
        if status.running:
            self.resume_execute = bool(status.execute)
            stop_watch(cfg)
        with idle_watch(cfg):
            history = History(cfg.state_dir / "history.sqlite", Safety(cfg))
            rows = history.undo(execute=True)
        restored = sum(row.status == "restored" for row in rows)
        skipped = sum(row.status == "skipped" for row in rows)
        return f"已恢复 {restored} 项，冲突跳过 {skipped} 项。自动整理已暂停。"


class _Icon(Protocol):
    visible: bool
    title: str
    icon: Image.Image

    def update_menu(self) -> None: ...
    def notify(self, message: str, title: str) -> None: ...
    def stop(self) -> None: ...


def _on_ui(action: Callable[[], None]) -> None:
    if sys.platform == "darwin":
        importlib.import_module("PyObjCTools.AppHelper").callAfter(action)
    else:
        action()


def run_tray(config: Config, *, execute: bool = False) -> None:
    import pystray

    actions = TrayActions(config, execute=execute)
    requests: queue.Queue[str] = queue.Queue()
    closed = threading.Event()
    status = WatchStatus(False)
    images = {active: icon_image(active) for active in (False, True)}

    def enqueue(name: str) -> Callable[[], None]:
        def clicked() -> None:
            requests.put(name)

        return clicked

    def toggle_label(_: object) -> str:
        mode = "执行" if actions.resume_execute else "预览"
        return "暂停自动整理" if status.running else f"恢复自动整理（{mode}）"

    item = pystray.MenuItem
    menu = pystray.Menu(
        item(toggle_label, enqueue("toggle")),
        item("打开交互面板", enqueue("desktop"), default=True),
        item("打开终端面板", enqueue("panel")),
        item("立即整理一次（执行）", enqueue("organize")),
        item("撤销最近一次归档（执行并暂停）", enqueue("undo")),
        item("打开配置文件夹", enqueue("folder")),
        pystray.Menu.SEPARATOR,
        item("退出", enqueue("quit")),
    )

    def setup(icon: _Icon) -> None:
        nonlocal status

        def show(state: WatchStatus) -> None:
            if state.running and state.execute is None:
                label = "监听中"
            else:
                label = (
                    ("执行监听" if state.execute else "预览监听")
                    if state.running
                    else "已暂停"
                )
            icon.icon = images[state.running]
            icon.title = f"neat-keeper · {label}"
            icon.visible = True
            icon.update_menu()

        def notice(message: str) -> None:
            try:
                icon.notify(message, "neat-keeper")
            except (NotImplementedError, OSError, subprocess.SubprocessError):
                icon.title = "neat-keeper · " + message

        _on_ui(lambda: show(status))
        requests.put("start")
        while not closed.is_set():
            try:
                name = requests.get(timeout=1)
            except queue.Empty:
                name = ""
            try:
                message = ""
                if name == "quit":
                    stop_watch(config)
                    _on_ui(icon.stop)
                    return
                if name == "start":
                    actions.start()
                elif name == "toggle":
                    actions.toggle()
                elif name == "desktop":
                    open_desktop(config)
                elif name == "panel":
                    open_panel(config)
                elif name == "organize":
                    message = actions.organize()
                elif name == "undo":
                    message = actions.undo()
                elif name == "folder":
                    open_path(config.state_dir)
                current = watch_status(config)
                if status != current or name:
                    status = current
                    _on_ui(partial(show, current))
                if message:
                    _on_ui(partial(notice, message))
            except (
                OSError,
                ValueError,
                RuntimeError,
                sqlite3.Error,
                subprocess.SubprocessError,
            ) as error:
                message = str(error)
                if name:
                    _on_ui(partial(notice, message))

    with tray_instance(config):
        icon = pystray.Icon("neat-keeper", images[False], "neat-keeper", menu)
        try:
            icon.run(setup)
        finally:
            closed.set()


def main() -> None:
    """Windowed entry point used by the Windows GUI launcher and login item."""
    parser = argparse.ArgumentParser(prog="neat-keeper-tray")
    parser.add_argument("--config", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--execute", action="store_true")
    modes.add_argument("--dry-run", action="store_true")
    options = parser.parse_args()
    try:
        run_tray(load_config(options.config), execute=options.execute)
    except (ImportError, OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        if sys.platform == "win32" and sys.stderr is None:
            ctypes.windll.user32.MessageBoxW(None, str(error), "neat-keeper", 0x10)
            raise SystemExit(1) from error
        raise SystemExit(str(error)) from error
