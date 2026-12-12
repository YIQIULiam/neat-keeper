"""Manage this user's login item. Registration takes effect at the next login."""

from __future__ import annotations

import importlib
import os
import plistlib
import stat
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

from send2trash import send2trash

from .config import Config
from .safety import plain_local_path

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_NAME = "neat-keeper-tray"
_LABEL = "com.neat-keeper.tray"


def _command(config: Config, execute: bool) -> list[str]:
    interpreter = Path(sys.executable).absolute()  # Keep virtual-environment symlinks.
    options = (
        []
        if config.config_path == Path.home() / ".neat-keeper/config.yaml"
        else [
            "--config",
            str(config.config_path),
        ]
    )
    mode = ["--execute"] if execute else []
    if sys.platform == "darwin":
        launcher = Path(sysconfig.get_path("scripts")) / "neat-keeper-tray"
        if launcher.is_file() and os.access(launcher, os.X_OK):
            return [str(launcher), *options, *mode]
    if sys.platform == "win32":
        if getattr(sys, "frozen", False):
            frozen_tray = interpreter.with_name("neat-keeper-tray.exe")
            if frozen_tray.is_file():
                return [str(frozen_tray), *options, *mode]
        launcher = Path(sysconfig.get_path("scripts")) / "neat-keeper-tray.exe"
        if launcher.is_file():
            return [str(launcher), *options, *mode]
        interpreter = interpreter.with_name("pythonw.exe")
        if not interpreter.is_file():
            raise FileNotFoundError("找不到 neat-keeper-tray.exe 或 pythonw.exe")
    return [str(interpreter), "-m", "neat_keeper", *options, "tray", *mode]


def _plist_path() -> Path:
    path = Path.home() / "Library/LaunchAgents" / f"{_LABEL}.plist"
    if not plain_local_path(path):
        raise ValueError(f"登录项路径含链接或无法验证 · {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"登录项必须是独立的普通文件 · {path}")
    with path.open("rb") as stream:
        try:
            existing = plistlib.load(stream)
        except (ValueError, plistlib.InvalidFileException) as error:
            raise ValueError(f"该位置已有其他文件 · {path}") from error
    if not isinstance(existing, dict) or existing.get("Label") != _LABEL:
        raise ValueError(f"登录项标识不匹配 · {path}")
    return path


def enable(config: Config, *, execute: bool = False) -> Path | str:
    """Register the tray using a stable interpreter/launcher and explicit arguments."""
    argv = _command(config, execute)
    if sys.platform == "win32":
        reg = importlib.import_module("winreg")
        command = subprocess.list2cmdline(argv)
        if len(command.encode("utf-16-le")) // 2 > 260:
            raise ValueError(
                "登录项命令超过 Windows Run 的 260 字符限制，请缩短安装或配置路径。"
            )
        with reg.CreateKeyEx(
            reg.HKEY_CURRENT_USER, _RUN_KEY, 0, reg.KEY_SET_VALUE
        ) as key:
            reg.SetValueEx(key, _RUN_NAME, 0, reg.REG_SZ, command)
        return f"HKCU\\{_RUN_KEY}\\{_RUN_NAME}"
    if sys.platform != "darwin":
        raise OSError("登录启动项仅支持 macOS 和 Windows。")
    path = _plist_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = plistlib.dumps(
        {
            "Label": _LABEL,
            "ProgramArguments": argv,
            "RunAtLoad": True,
            "LimitLoadToSessionType": "Aqua",
        }
    )
    if path.exists() and path.read_bytes() == data:
        return path
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".neat-keeper-", delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except OSError:
            stream.close()
            send2trash(str(temporary))
            raise
    try:
        os.replace(temporary, _plist_path())
    except (ValueError, OSError):
        send2trash(str(temporary))
        raise
    return path


def disable(config: Config) -> bool:
    """Remove only neat-keeper's per-user login registration."""
    if sys.platform == "win32":
        reg = importlib.import_module("winreg")
        try:
            with reg.OpenKey(
                reg.HKEY_CURRENT_USER, _RUN_KEY, 0, reg.KEY_SET_VALUE
            ) as key:
                reg.DeleteValue(key, _RUN_NAME)
        except FileNotFoundError:
            return False
        return True
    if sys.platform != "darwin":
        raise OSError("登录启动项仅支持 macOS 和 Windows。")
    path = _plist_path()
    if not path.exists():
        return False
    send2trash(str(path))
    return True


def is_enabled(config: Config) -> bool:
    """Check registration without changing it or starting a process."""
    if sys.platform == "win32":
        reg = importlib.import_module("winreg")
        try:
            with reg.OpenKey(
                reg.HKEY_CURRENT_USER, _RUN_KEY, 0, reg.KEY_QUERY_VALUE
            ) as key:
                value, kind = reg.QueryValueEx(key, _RUN_NAME)
        except FileNotFoundError:
            return False
        return kind == reg.REG_SZ and isinstance(value, str) and bool(value.strip())
    if sys.platform != "darwin":
        raise OSError("登录启动项仅支持 macOS 和 Windows。")
    return _plist_path().exists()
