"""Exercise graphical entry points without opening a window or modifying user files."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from typer.testing import CliRunner

from neat_keeper import cli, gui, tray
from neat_keeper.config import load_config


def test_document_inlines_packaged_assets() -> None:
    html = gui._document()
    metatag = re.search(r'<meta http-equiv="Content-Security-Policy"[^>]+>', html)
    assert metatag is not None
    nonce = re.search(r"'nonce-([^']+)'", metatag.group())
    assert nonce and f'<script nonce="{nonce[1]}">' in html
    assert '<script src="app.js"' not in html and 'href="style.css"' not in html
    assert 'data-nav="dedup"' in html and "backdrop-filter:" in html


def test_gui_cli_passes_custom_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = tmp_path / "home"
    profile.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    run = Mock()
    monkeypatch.setattr(gui, "run_gui", run)
    config_path = profile / "custom panel.yaml"
    result = CliRunner().invoke(cli.app, ["--config", str(config_path), "gui"])
    assert result.exit_code == 0, result.exception
    assert run.call_count == 1 and run.call_args.args[0].config_path == config_path


@pytest.mark.parametrize(
    "platform,renderer", [("win32", "edgechromium"), ("darwin", "cocoa")]
)
def test_graphical_window_and_native_folder_picker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    renderer: str,
) -> None:
    config = load_config(tmp_path / "config.yaml", state_dir=tmp_path)
    window = Mock()
    closed = MagicMock()
    window.events = SimpleNamespace(closed=closed, shown=MagicMock())
    api = SimpleNamespace(
        settings={},
        create_window=Mock(return_value=window),
        FileDialog=SimpleNamespace(FOLDER=2),
        start=Mock(),
    )
    monkeypatch.setitem(sys.modules, "webview", api)
    monkeypatch.setattr(gui.sys, "platform", platform)
    gui.run_gui(config)
    assert api.settings["ALLOW_FILE_URLS"] is False
    assert api.start.call_args.kwargs["gui"] == renderer
    assert api.start.call_args.kwargs["private_mode"] is True
    callables = {fn.__name__: fn for fn in window.expose.call_args.args}
    assert {
        "overview",
        "preview_recycle",
        "confirm",
        "cancel_confirmation",
    } <= callables.keys()
    assert "close" not in callables
    closed.__iadd__.assert_called_once()
    window.create_file_dialog.return_value = (str(tmp_path),)
    assert callables["choose_directory"]() == {"path": str(tmp_path)}
    window.create_file_dialog.return_value = None
    assert callables["choose_directory"]() == {"path": None}


def test_tray_opens_gui_with_one_config_argument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(tmp_path / "R&D 'one'.yaml", state_dir=tmp_path)
    launch = Mock()
    monkeypatch.setattr(tray.subprocess, "Popen", launch)
    monkeypatch.setattr(tray.sys, "platform", "win32")
    tray.open_desktop(cfg)
    arguments = launch.call_args.args[0]
    assert Path(arguments[0]).name == "pythonw.exe"
    assert arguments[1:] == ["-m", "neat_keeper.gui", "--config", str(cfg.config_path)]
