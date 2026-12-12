"""First-run configuration and schema validation."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit

import yaml
from yaml.nodes import MappingNode

from .locations import default_caches, default_temp, known_folder
from .safety import reserved_name, valid_state_path


class _ConfigLoader(yaml.SafeLoader):
    def construct_mapping(
        self, node: MappingNode, deep: bool = False
    ) -> dict[object, object]:
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ValueError(f"Duplicate YAML key near line {node.start_mark.line + 1}")
        return mapping


@dataclass(frozen=True)
class SmartRename:
    enabled: bool = True
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    model: str = ""
    timeout_seconds: float = 2.0

    @property
    def credential(self) -> str:
        if self.api_key in {
            "",
            "$OPENAI_API_KEY",
            "${OPENAI_API_KEY}",
            "%OPENAI_API_KEY%",
        }:
            return os.environ.get("OPENAI_API_KEY", "")
        return self.api_key


@dataclass(frozen=True)
class Config:
    config_path: Path
    state_dir: Path
    watch_dirs: tuple[Path, ...]
    categories: Mapping[str, tuple[str, ...]]
    installers: frozenset[str]
    cache_names: frozenset[str]
    expiry_days: int
    stable_seconds: float
    sweep_seconds: float
    ignore_paths: tuple[Path, ...]
    ignore_names: tuple[str, ...]
    smart_rename: SmartRename
    global_cache_dirs: Mapping[str, tuple[Path, ...]]
    temp_dirs: tuple[Path, ...]
    messenger_dirs: tuple[Path, ...]
    messenger_min_bytes: int


def _strings(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(
        not isinstance(v, str) or not v.strip() or "\0" in v for v in value
    ):
        raise ValueError(f"{key} must be a list of non-empty strings")
    return tuple(value)


def _component(name: object) -> str:
    if (
        not isinstance(name, str)
        or not name
        or name.casefold() in {".", "..", ".git"}
        or name.endswith((" ", "."))
        or re.search(r'[\\/:*?"<>|\x00-\x1f]', name)
        or reserved_name(name)
    ):
        raise ValueError(f"Unsafe directory name: {name!r}")
    return name


def _suffixes(value: object, key: str) -> tuple[str, ...]:
    result = tuple(s.casefold() for s in _strings(value, key))
    if any(not re.fullmatch(r"\.[\w+-]+(?:\.[\w+-]+)*", s) for s in result):
        raise ValueError(f"{key} contains an invalid suffix (example: .tar.gz)")
    return result


def _local(value: str, base: Path) -> Path:
    expanded = Path(os.path.expandvars(value)).expanduser()
    if ".." in expanded.parts or (expanded.anchor and not expanded.is_absolute()):
        raise ValueError(f"Invalid path: {value}")
    return base / expanded


def _watch_folder(value: str, base: Path) -> Path:
    return (
        known_folder(value[1:])
        if value in {"@Desktop", "@Downloads"}
        else _local(value, base)
    )


def _seconds(value: object, key: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (float, int))
        or not 0 < value <= 2**31
    ):
        raise ValueError(f"{key} must be a positive number (maximum 2147483648)")
    return float(value)


def _section(raw: object, keys: set[str], label: str) -> dict[str, object]:
    if not isinstance(raw, dict) or not raw.keys() <= keys:
        raise ValueError(
            f"Invalid {label} section; supported keys: {', '.join(sorted(keys))}"
        )
    return raw


def _rename_settings(raw: object) -> SmartRename:
    values = _section(raw, {"enabled", "ai"}, "smart_rename")
    ai = _section(
        values.get("ai", {}),
        {"base_url", "api_key", "model", "timeout_seconds"},
        "smart_rename.ai",
    )
    enabled = values.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("smart_rename.enabled must be true or false")  # noqa: TRY004 -- Invalid YAML value.

    def string(key: str) -> str:
        val = ai.get(key, "")
        if not isinstance(val, str):
            raise ValueError(f"smart_rename.ai.{key} must be text")  # noqa: TRY004 -- Invalid YAML value.
        return val.strip()

    base = string("base_url").rstrip("/")
    if base:
        url = urlsplit(base)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.query
            or url.fragment
            or url.username
        ):
            raise ValueError("Invalid smart_rename.ai.base_url")
    timeout = _seconds(ai.get("timeout_seconds", 2.0), "ai.timeout_seconds")
    if timeout > 30:
        raise ValueError("AI timeout must be at most 30 seconds")
    return SmartRename(enabled, base, string("api_key"), string("model"), timeout)


def default_yaml() -> bytes:
    return files("neat_keeper").joinpath("default_config.yaml").read_bytes()


def load_config(
    path: Path | None = None,
    *,
    state_dir: Path | None = None,
    initial: bytes | None = None,
) -> Config:
    state = (state_dir or Path.home() / ".neat-keeper").expanduser().absolute()
    path = (path or state / "config.yaml").expanduser().absolute()
    if not valid_state_path(state) or not valid_state_path(path):
        raise ValueError(
            "Configuration and state must use unprotected local paths without links"
        )
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        template = initial if initial is not None else default_yaml()
        try:
            with path.open("xb") as stream:
                stream.write(template)
        except FileExistsError:
            pass
    if not path.is_file():
        raise ValueError(f"Expected a regular config file: {path}")
    contents = path.read_text(encoding="utf-8-sig")
    # Another first run may still hold the newly created, empty file.
    deadline = time.monotonic() + 1
    while not contents and time.monotonic() < deadline:
        time.sleep(0.02)
        contents = path.read_text(encoding="utf-8-sig")
    try:
        data = yaml.load(contents, Loader=_ConfigLoader)
    except yaml.YAMLError as error:
        raise ValueError(f"Invalid YAML in {path}: {error}") from error
    required = {
        "watch_dirs",
        "categories",
        "installers",
        "cache_names",
        "expiry_days",
        "stable_seconds",
        "sweep_seconds",
        "ignore_paths",
        "ignore_names",
    }
    optional = {"smart_rename", "system_clean"}
    if not isinstance(data, dict) or not required <= data.keys() <= required | optional:
        raise ValueError(f"Expected these config keys: {', '.join(sorted(required))}")
    if not isinstance(data["categories"], dict):
        raise ValueError("categories must map directory names to suffix lists")  # noqa: TRY004 -- Invalid YAML value.
    groups: dict[str, tuple[str, ...]] = {}
    seen: set[str] = set()
    for folder, values in data["categories"].items():
        folder = _component(folder)
        suffixes = _suffixes(values, folder)
        if folder.casefold() in {key.casefold() for key in groups} or seen.intersection(
            suffixes
        ):
            raise ValueError(f"Ambiguous category name or suffix in {folder}")
        groups[folder] = suffixes
        seen.update(suffixes)
    days = data["expiry_days"]
    if type(days) is not int or not 0 <= days <= 365000:
        raise ValueError("expiry_days must be an integer between 0 and 365000")
    watch = tuple(
        dict.fromkeys(
            _watch_folder(v, path.parent)
            for v in _strings(data["watch_dirs"], "watch_dirs")
        )
    )
    system = _section(
        data.get("system_clean", {}),
        {"global_cache_dirs", "temp_dirs", "messenger_dirs", "messenger_min_bytes"},
        "system_clean",
    )

    def paths(value: object, key: str) -> tuple[Path, ...]:
        return tuple(_local(v, path.parent) for v in _strings(value, key))

    cache_roots = system.get("global_cache_dirs", "auto")
    if cache_roots == "auto":
        caches = default_caches()
    else:
        cache_map = _section(
            cache_roots, {"pip", "npm", "uv", "yarn"}, "global_cache_dirs"
        )
        caches = {key: paths(v, key) for key, v in cache_map.items()}
    minimum = system.get("messenger_min_bytes", 100 * 1024**2)
    if type(minimum) is not int or minimum < 0:
        raise ValueError("messenger_min_bytes must be a nonnegative integer")
    temps = system.get("temp_dirs", "auto")
    return Config(
        config_path=path,
        state_dir=state,
        watch_dirs=watch,
        categories=MappingProxyType(groups),
        installers=frozenset(_suffixes(data["installers"], "installers")),
        cache_names=frozenset(
            _component(v) for v in _strings(data["cache_names"], "cache_names")
        ),
        expiry_days=days,
        stable_seconds=_seconds(data["stable_seconds"], "stable_seconds"),
        sweep_seconds=_seconds(data["sweep_seconds"], "sweep_seconds"),
        ignore_paths=tuple(
            _local(v, path.parent)
            for v in _strings(data["ignore_paths"], "ignore_paths")
        ),
        ignore_names=_strings(data["ignore_names"], "ignore_names"),
        smart_rename=_rename_settings(data.get("smart_rename", {})),
        global_cache_dirs=MappingProxyType(caches),
        temp_dirs=default_temp() if temps == "auto" else paths(temps, "temp_dirs"),
        messenger_dirs=paths(system.get("messenger_dirs", []), "messenger_dirs"),
        messenger_min_bytes=minimum,
    )
