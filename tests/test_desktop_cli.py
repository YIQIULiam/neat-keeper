from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from neat_keeper import autostart, cli, onboarding, tray, tui
from neat_keeper import safety as safety_module
from neat_keeper.config import Config, default_yaml, load_config
from neat_keeper.locations import messenger_folders

runner = CliRunner()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "测试 用户"
    profile.mkdir()
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setattr(onboarding, "known_folder", lambda name: profile / name)
    return profile


def test_init_collects_confirmed_receipt_folders_and_preserves_existing(
    home: Path,
) -> None:
    folder = home / "Documents/WeChat Files/wxid_test/FileStorage/File"
    folder.mkdir(parents=True)
    qq = home / "Documents/Tencent Files/1000000/FileRecv"
    qq.mkdir(parents=True)
    assert set(messenger_folders(home / "Documents")) == {folder, qq}
    dest = home / ".neat-keeper/config.yaml"
    result = runner.invoke(cli.app, ["init"], input="y\nn\n")
    assert result.exit_code != 0 and not dest.exists()
    result = runner.invoke(cli.app, ["init"], input="y\ny\n")
    assert result.exit_code == 0, result.exception
    assert set(load_config().messenger_dirs) == {folder, qq}
    previous = dest.read_bytes()
    result = runner.invoke(cli.app, ["init"])
    assert result.exit_code == 0 and dest.read_bytes() == previous


def test_bare_tty_and_ui_launch_same_panel(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Path] = []
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr(tui, "run_ui", lambda cfg: opened.append(cfg.config_path))
    first = runner.invoke(cli.app, [], input="y\n")
    assert first.exit_code == 0, first.exception
    assert runner.invoke(cli.app, ["ui"]).exit_code == 0
    assert opened == [home / ".neat-keeper/config.yaml"] * 2


def test_existing_v01_config_keeps_custom_rules(home: Path) -> None:
    data = yaml.safe_load(default_yaml())
    del data["system_clean"], data["smart_rename"]
    data.update(expiry_days=61, categories={"Custom": [".zzz"]}, ignore_names=["*.tmp"])
    location = home / "old.yaml"
    contents = yaml.safe_dump(data).encode()
    location.write_bytes(contents)
    config = load_config(location, state_dir=home / "state")
    assert config.smart_rename.enabled and not config.smart_rename.model
    assert config.categories == {"Custom": (".zzz",)} and config.expiry_days == 61
    assert config.ignore_names == ("*.tmp",)
    assert location.read_bytes() == contents


def test_desktop_commands_default_to_preview(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, bool]] = []

    def enable(cfg: Config, *, execute: bool = False) -> str:
        calls.append(("enable", execute))
        return "mock-registration"

    monkeypatch.setattr(autostart, "enable", enable)
    monkeypatch.setattr(autostart, "disable", lambda _: True)
    monkeypatch.setattr(autostart, "is_enabled", lambda _: False)
    monkeypatch.setattr(
        tray, "run_tray", lambda cfg, *, execute: calls.append(("tray", execute))
    )
    for args in (
        ["tray"],
        ["tray", "--execute"],
        ["autostart", "--status"],
        ["autostart", "--enable"],
        ["autostart", "--disable"],
    ):
        result = runner.invoke(cli.app, args)
        assert result.exit_code == 0, result.exception
    assert calls == [("tray", False), ("tray", True), ("enable", False)]
    assert runner.invoke(cli.app, ["autostart", "--disable", "--enable"]).exit_code != 0
    assert runner.invoke(cli.app, ["tray", "--execute", "--dry-run"]).exit_code != 0


@pytest.mark.parametrize(
    "options",
    [
        {"smart_rename": {"enabled": "false"}},
        {"smart_rename": {"ai": {"timeout_seconds": 0}}},
        {"smart_rename": {"ai": {"base_url": "file:///local"}}},
        {"system_clean": {"global_cache_dirs": {"bad": ["~"]}}},
        {"system_clean": {"messenger_min_bytes": -1}},
    ],
)
def test_new_config_policies_reject_invalid_values(
    home: Path, options: dict[str, object]
) -> None:
    data = yaml.safe_load(default_yaml())
    data.update(options)
    with pytest.raises(ValueError):
        load_config(home / "test.yaml", initial=yaml.safe_dump(data).encode())


def test_scoped_mac_user_cache_never_bypasses_user_ignores(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config()
    library = home / "Library"
    pip = library / "Caches/pip"
    secret = pip / "keep"
    arbitrary = library / "Preferences"
    protected = home / "System"
    cfg = replace(
        cfg,
        global_cache_dirs={"pip": (pip,), "uv": (arbitrary,)},
        ignore_paths=(secret,),
    )
    monkeypatch.setattr(safety_module.sys, "platform", "darwin")
    monkeypatch.setattr(safety_module, "_system_paths", lambda: [library, protected])
    normal = safety_module.Safety(cfg)
    scoped = normal.for_tool_caches()
    assert not normal.allowed(pip) and scoped.allowed(pip)
    assert not scoped.can_mutate(pip)
    assert scoped.can_mutate(pip / "http-v2/data")
    for path in (
        secret / "data",
        arbitrary / "data",
        pip / ".git/index",
        protected / "anything",
        library,
    ):
        assert not scoped.allowed(path)
