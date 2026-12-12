"""Local folder discovery. No external tools or full-disk searches."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .safety import plain_local_path, valid_state_path


def known_folder(name: str) -> Path:
    ids = {
        "Desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
        "Downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
        "Documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    }
    if sys.platform == "win32":
        import pywintypes
        from win32com.shell import shell

        try:
            return Path(shell.SHGetKnownFolderPath(pywintypes.IID(ids[name]), 0, None))
        except pywintypes.com_error:
            pass
    return Path.home() / name


def _env_path(key: str, fallback: Path) -> Path:
    configured = Path(os.environ.get(key) or fallback).expanduser()
    return configured if configured.is_absolute() else fallback


def default_caches() -> dict[str, tuple[Path, ...]]:
    home = Path.home()
    if sys.platform == "win32":
        base = _env_path("LOCALAPPDATA", home / "AppData/Local")
        roots = {
            "pip": base / "pip/Cache",
            "npm": base / "npm-cache",
            "uv": base / "uv/cache",
            "yarn": base / "Yarn/Cache",
        }
    else:
        base = _env_path("XDG_CACHE_HOME", home / ".cache")
        roots = {
            "pip": (
                home / "Library/Caches/pip"
                if sys.platform == "darwin"
                else base / "pip"
            ),
            "npm": home / ".npm",
            "uv": base / "uv",
            "yarn": (
                home / "Library/Caches/Yarn"
                if sys.platform == "darwin"
                else base / "yarn"
            ),
        }
    keys = {
        "pip": "PIP_CACHE_DIR",
        "npm": "npm_config_cache",
        "uv": "UV_CACHE_DIR",
        "yarn": "YARN_CACHE_FOLDER",
    }
    result: dict[str, tuple[Path, ...]] = {
        tool: (_env_path(keys[tool], path),) for tool, path in roots.items()
    }
    berry = base / "Yarn/Berry" if sys.platform == "win32" else home / ".yarn/berry"
    berry_cache = _env_path("YARN_GLOBAL_FOLDER", berry) / "cache"
    if berry_cache != result["yarn"][0]:
        return {**result, "yarn": (*result["yarn"], berry_cache)}
    return result


def default_temp() -> tuple[Path, ...]:
    if sys.platform != "win32":
        return ()
    return (_env_path("TEMP", Path.home() / "AppData/Local/Temp"),)


def messenger_folders(documents: Path) -> tuple[Path, ...]:
    layouts = (
        ("WeChat Files", "FileStorage/File"),
        ("xwechat_files", "msg/file"),
        ("Tencent Files", "FileRecv"),
        ("Tencent Files", "nt_qq/nt_data/File"),
    )
    discovered: list[Path] = []
    for parent, suffix in layouts:
        base = documents / parent
        if not valid_state_path(base):
            continue
        try:
            for account in base.iterdir():
                if account.name.startswith("."):
                    continue
                folder = account / suffix
                if plain_local_path(folder) and folder.is_dir():
                    discovered.append(folder)
        except OSError:
            continue
    return tuple(sorted(discovered))
