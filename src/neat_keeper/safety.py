"""Path policy shared by enumeration, mutation and undo."""

from __future__ import annotations

import fnmatch
import ntpath
import os
import stat
import sys
import unicodedata
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import Config


def _key(path: Path) -> tuple[str, ...]:
    # Also protect common case-insensitive APFS/HFS volumes.
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in path.parts)


def reserved_name(name: str) -> bool:
    check = getattr(ntpath, "isreserved", None)
    return (
        bool(check(name)) if check is not None else PureWindowsPath(name).is_reserved()
    )


def _under(path: tuple[str, ...], parent: tuple[str, ...]) -> bool:
    return path[: len(parent)] == parent


def plain_local_path(path: Path) -> bool:
    """Check all existing components with lstat, allowing a missing destination."""
    if not path.is_absolute() or ".." in path.parts or "\0" in str(path):
        return False
    if os.name == "nt" and (
        path.drive.startswith("\\\\")
        or any(
            part.endswith((" ", ".")) or ":" in part or reserved_name(part)
            for part in path.parts[1:]
        )
    ):
        return False
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            break
        except (OSError, ValueError):
            return False
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return False
    return True


_SPECIAL = {
    ".git",
    ".trash",
    ".trashes",
    "$recycle.bin",
    "system volume information",
    ".fseventsd",
    ".spotlight-v100",
    ".documentrevisions-v100",
}
_WINDOWS_ROOT_NAMES = {
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "boot",
    "recovery",
    "efi",
    "$windows.~bt",
    "$windows.~ws",
    "windows.old",
    "bootmgr",
    "pagefile.sys",
    "hiberfil.sys",
    "swapfile.sys",
}


def _system_paths() -> list[Path]:
    if os.name == "nt":
        paths = [Path.home() / "AppData/Local/Microsoft/Windows"]
        for name in (
            "SystemRoot",
            "ProgramData",
            "ProgramFiles",
            "ProgramFiles(x86)",
            "ProgramW6432",
            "CommonProgramFiles",
        ):
            if value := os.environ.get(name):
                paths.append(Path(value))
        return paths
    paths = [
        Path("/") / name
        for name in (
            "System",
            "Library",
            "Applications",
            "private",
            "dev",
            "proc",
            "sys",
            "etc",
            "usr",
            "bin",
            "sbin",
            "var",
            "boot",
            "run",
            "root",
            "cores",
            ".vol",
        )
    ]
    if sys.platform == "darwin":
        paths.append(Path.home() / "Library")
    return paths


def _system_name(parts: tuple[str, ...]) -> bool:
    return any(p in _SPECIAL for p in parts[1:]) or (
        os.name == "nt" and len(parts) > 1 and parts[1] in _WINDOWS_ROOT_NAMES
    )


def valid_state_path(path: Path) -> bool:
    if not plain_local_path(path):
        return False
    parts = _key(Path(os.path.realpath(path)))
    return not _system_name(parts) and not any(
        _under(parts, _key(p)) for p in _system_paths()
    )


class Safety:
    def __init__(self, config: Config, *, _cache_review: bool = False) -> None:
        home = Path.home()
        self._config = config
        self._library = _key(home / "Library")
        self._cache_exceptions: tuple[tuple[str, ...], ...] = ()
        system = _system_paths()
        cache_roots = [
            root for roots in config.global_cache_dirs.values() for root in roots
        ]
        if sys.platform == "darwin" and _cache_review:
            # Only the tool's own cache may be reached explicitly. Walking Library
            # or Caches, or overriding a user ignore, is still forbidden.
            known = {
                _key(home / "Library/Caches" / name)
                for name in ("pip", "npm", "uv", "Yarn")
            }
            self._cache_exceptions = tuple(
                _key(p) for p in cache_roots if _key(p) in known
            )
            if self._cache_exceptions:
                system = [p for p in system if _key(p) != self._library]
        protected = [
            *system,
            config.state_dir,
            config.config_path,
            *config.ignore_paths,
        ]
        self._protected = self._aliases(protected)
        self._anchors = self._aliases(
            [
                home,
                *config.watch_dirs,
                *cache_roots,
                *config.temp_dirs,
                *config.messenger_dirs,
            ]
        )
        self._patterns = tuple(
            unicodedata.normalize("NFC", p).casefold() for p in config.ignore_names
        )

    def for_tool_caches(self) -> Safety:
        return (
            Safety(self._config, _cache_review=True)
            if sys.platform == "darwin"
            else self
        )

    @staticmethod
    def _aliases(paths: list[Path]) -> tuple[tuple[str, ...], ...]:
        aliases = {_key(path) for path in paths}
        aliases.update(_key(Path(os.path.realpath(path))) for path in paths)
        return tuple(aliases)

    def _permitted_name(self, path: Path) -> bool:
        parts = _key(path)
        if (
            self._cache_exceptions
            and _under(parts, self._library)
            and not any(_under(parts, allowed) for allowed in self._cache_exceptions)
        ):
            return False
        if _system_name(parts):
            return False
        if any(
            any(fnmatch.fnmatchcase(p, pat) for pat in self._patterns)
            for p in parts[1:]
        ):
            return False
        return not any(_under(parts, blocked) for blocked in self._protected)

    def allowed(self, path: Path) -> bool:
        if not self._permitted_name(path) or not plain_local_path(path):
            return False
        # Expand DOS 8.3 aliases before comparing with protected directory names.
        if os.name == "nt" and "~" in str(path):
            return self._permitted_name(Path(os.path.realpath(path)))
        return True

    def can_mutate(self, path: Path) -> bool:
        if not self.allowed(path) or path == path.parent:
            return False
        variants = [_key(path)]
        if os.name == "nt" and "~" in str(path):
            variants.append(_key(Path(os.path.realpath(path))))
        return not any(
            _under(anchor, parts)
            for parts in variants
            for anchor in (*self._protected, *self._anchors)
        )
