from __future__ import annotations

import plistlib
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from neat_keeper import autostart
from neat_keeper.config import Config, load_config


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    home = tmp_path / "test home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return load_config(home / "custom config.yaml", state_dir=home / ".neat-keeper")


def test_mac_registers_safe_argv_and_recycles_only_its_own_plist(
    config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(autostart.sysconfig, "get_path", lambda _: str(tmp_path))
    trash = tmp_path / "mock-trash.plist"
    monkeypatch.setattr(autostart, "send2trash", lambda path: Path(path).rename(trash))
    assert not autostart.is_enabled(config)
    path = autostart.enable(config)
    assert isinstance(path, Path) and path.name == "com.neat-keeper.tray.plist"
    record = plistlib.loads(path.read_bytes())
    assert record["Label"] == "com.neat-keeper.tray" and record["RunAtLoad"] is True
    assert record["ProgramArguments"] == [
        sys.executable,
        "-m",
        "neat_keeper",
        "--config",
        str(config.config_path),
        "tray",
    ]
    assert autostart.is_enabled(config)
    launcher = tmp_path / "neat-keeper-tray"
    launcher.touch(mode=0o700)
    assert autostart.enable(config, execute=True) == path
    assert plistlib.loads(path.read_bytes())["ProgramArguments"] == [
        str(launcher),
        "--config",
        str(config.config_path),
        "--execute",
    ]
    assert autostart.disable(config) and trash.is_file()
    assert not autostart.disable(config)
    path.write_bytes(plistlib.dumps({"Label": "someone.else"}))
    with pytest.raises(ValueError):
        autostart.enable(config)
    with pytest.raises(ValueError):
        autostart.disable(config)
    assert path.exists()


def test_windows_run_value_is_quoted_and_per_user(
    config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    # Use short representative paths so the test is independent of checkout path length.
    command = [
        r"C:\Apps With Spaces\neat-keeper-tray.exe",
        "--config",
        r"C:\My Files\config.yaml",
    ]
    monkeypatch.setattr(
        autostart,
        "_command",
        lambda cfg, execute: command + (["--execute"] if execute else []),
    )
    values: dict[str, tuple[str, int]] = {"unrelated": ("untouched", 1)}

    def open_key(root: str, key: str, reserved: int, access: int) -> nullcontext[str]:
        assert (
            root == "HKCU" and key == r"Software\Microsoft\Windows\CurrentVersion\Run"
        )
        return nullcontext(key)

    def read(key: str, name: str) -> tuple[str, int]:
        if name not in values:
            raise FileNotFoundError(name)
        return values[name]

    def remove(key: str, name: str) -> None:
        read(key, name)
        del values[name]

    reg = SimpleNamespace(
        HKEY_CURRENT_USER="HKCU",
        KEY_SET_VALUE=2,
        KEY_QUERY_VALUE=1,
        REG_SZ=1,
        OpenKey=open_key,
        CreateKeyEx=open_key,
        QueryValueEx=read,
        DeleteValue=remove,
        SetValueEx=lambda key, name, reserved, kind, data: values.update(
            {name: (data, kind)}
        ),
    )
    monkeypatch.setitem(sys.modules, "winreg", reg)
    assert not autostart.is_enabled(config)
    autostart.enable(config)
    assert values["neat-keeper-tray"] == (subprocess.list2cmdline(command), 1)
    assert autostart.is_enabled(config)
    assert autostart.disable(config) and not autostart.disable(config)
    assert values == {"unrelated": ("untouched", 1)}
    command.append("a" * 260)
    with pytest.raises(ValueError, match="260"):
        autostart.enable(config)
    assert values == {"unrelated": ("untouched", 1)}


def test_installed_gui_launcher_takes_priority_over_interpreter(
    config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    scripts = tmp_path / "virtual environment"
    scripts.mkdir()
    launcher = scripts / "neat-keeper-tray.exe"
    launcher.touch()
    monkeypatch.setattr(autostart.sysconfig, "get_path", lambda _: str(scripts))
    assert autostart._command(config, True) == [
        str(launcher),
        "--config",
        str(config.config_path),
        "--execute",
    ]
