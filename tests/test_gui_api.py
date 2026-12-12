"""Desktop bridge tests use isolated roots, real scan validators and a simulated bin."""

from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from neat_keeper import gui_api
from neat_keeper import history as journal
from neat_keeper.config import Config, SmartRename, load_config
from neat_keeper.gui_api import DesktopAPI
from neat_keeper.history import History
from neat_keeper.safety import Safety
from neat_keeper.service import WatchStatus
from neat_keeper.system_clean import scan_view


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    downloads = home / "Downloads"
    downloads.mkdir()
    config = load_config()
    return replace(
        config,
        watch_dirs=(downloads,),
        ignore_names=("ignored",),
        global_cache_dirs={},
        temp_dirs=(),
        messenger_dirs=(),
        smart_rename=SmartRename(
            True, "https://example.invalid/v1", "test-secret", "test"
        ),
    )


@pytest.fixture
def recycled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []
    bin_dir = tmp_path / "simulated-bin"
    bin_dir.mkdir()

    def move_to_bin(source: str) -> None:
        path = Path(source)
        assert path.is_relative_to(tmp_path)
        path.rename(bin_dir / f"item-{len(calls)}")
        calls.append(path)

    monkeypatch.setattr(journal, "send2trash", move_to_bin)
    return calls


def test_overview_is_read_only_and_does_not_expose_credentials(cfg: Config) -> None:
    api = DesktopAPI(cfg)
    data: dict[str, Any] = api.overview()
    assert data["today"] == 0 and not data["recent"] and not data["watch"]["running"]
    assert data["theme"] == "light"
    assert data["config"]["default_root"] == str(cfg.watch_dirs[0])
    assert data["config"]["ai_rename"] and "test-secret" not in json.dumps(data)
    assert data["disk"]["total"] > 0 and data["disk"]["used"] >= 0
    assert set(cfg.state_dir.iterdir()) == {cfg.config_path}
    with pytest.raises(ValueError):
        api.choose_directory()


def test_theme_persists_and_rejects_unsafe_targets(cfg: Config, tmp_path: Path) -> None:
    api = DesktopAPI(cfg)
    assert api.set_theme("dark") == {"theme": "dark"}
    assert DesktopAPI(cfg).overview()["theme"] == "dark"
    with pytest.raises(ValueError):
        api.set_theme("indigo")
    assert api.set_theme("light") == {"theme": "light"}
    path = cfg.state_dir / "gui-theme.txt"
    path.unlink()
    original = tmp_path / "personal.txt"
    original.write_text("light", encoding="ascii")
    os.link(original, path)
    with pytest.raises(ValueError):
        api.set_theme("dark")
    assert original.read_text(encoding="ascii") == "light"
    assert api.overview()["theme"] == "light"


def test_recycle_previews_identity_and_revalidates_before_one_shot_execution(
    cfg: Config, recycled: list[Path]
) -> None:
    api = DesktopAPI(cfg)
    folder = cfg.watch_dirs[0]
    keep = folder / "changed.txt"
    target = (
        folder / "<image & quote>.txt"
        if os.name != "nt"
        else folder / "image & quote.txt"
    )
    keep.write_bytes(b"abcdef")
    target.write_bytes(b"x")
    scan: dict[str, Any] = api.scan("large", str(folder))
    assert scan["rows"][0]["path"] == str(keep)
    with pytest.raises(ValueError):
        api.preview_recycle(scan["snapshot"], [-1])
    with pytest.raises(ValueError):
        api.preview_recycle(scan["snapshot"], [True])
    approval: dict[str, Any] = api.preview_recycle(scan["snapshot"], [0, 1, 1])
    assert approval["size"] == 7 and approval["count"] == 2
    assert not recycled and not (cfg.state_dir / "history.sqlite").exists()
    assert target.exists()
    keep.write_bytes(b"replacement content")
    result: dict[str, Any] = api.confirm(approval["token"])
    assert recycled == [target] and keep.exists()
    assert result["count"] == 1 and result["issues"][0]["path"] == str(keep)
    with pytest.raises(ValueError):
        api.confirm(approval["token"])
    overview: dict[str, Any] = api.overview()
    assert "trash" in {entry["kind"] for entry in overview["recent"]}


def test_rescan_new_preview_and_cancel_revoke_prior_authority(cfg: Config) -> None:
    folder = cfg.watch_dirs[0]
    (folder / "photo.jpg").write_bytes(b"x")
    api = DesktopAPI(cfg)
    old: dict[str, Any] = api.scan("large", str(folder))
    first: dict[str, Any] = api.preview_recycle(old["snapshot"], [0])
    api.scan("dedup", str(folder))
    second: dict[str, Any] = api.preview_recycle(old["snapshot"], [0])
    with pytest.raises(ValueError):
        api.confirm(first["token"])
    api.cancel_confirmation(second["token"])
    with pytest.raises(ValueError):
        api.confirm(second["token"])
    pending: dict[str, Any] = api.preview_recycle(old["snapshot"], [0])
    api.scan("large", str(folder))
    with pytest.raises(ValueError):
        api.confirm(pending["token"])
    with pytest.raises(ValueError):
        api.preview_recycle(old["snapshot"], [0])
    with pytest.raises(ValueError):
        api.scan("large", str(cfg.state_dir))
    assert not (cfg.state_dir / "history.sqlite").exists()


def test_dedup_protects_keeper(cfg: Config) -> None:
    folder = cfg.watch_dirs[0]
    for fname in ("a.txt", "b.txt"):
        (folder / fname).write_bytes(b"same")
    api = DesktopAPI(cfg)
    result: dict[str, Any] = api.scan("dedup", str(folder))
    protected = [r["id"] for r in result["rows"] if not r["selectable"]]
    assert len(protected) == 1
    with pytest.raises(ValueError, match="保留"):
        api.preview_recycle(result["snapshot"], protected)


def test_undo_binds_batch_and_previewed_ids_and_stops_watch(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = cfg.watch_dirs[0]
    history = History(cfg.state_dir / "history.sqlite", Safety(cfg))
    batch = history.new_batch("test")
    target = folder / "scan.txt"
    target.write_bytes(b"scan")
    archived = folder / "Documents/scan.txt"
    history.move(batch, target, archived)
    api = DesktopAPI(cfg)
    undo: dict[str, Any] = api.preview_undo()
    assert undo["count"] == 1 and archived.exists()
    other = folder / "later.txt"
    other.write_bytes(b"later")
    history.move(batch, other, folder / "Documents/later.txt")
    stopped: list[Config] = []
    monkeypatch.setattr(gui_api, "watch_status", lambda _: WatchStatus(True, True, 82))
    monkeypatch.setattr(gui_api, "stop_watch", stopped.append)
    assert api.confirm(undo["token"])["count"] == 1 and stopped == [cfg]
    assert target.exists() and not other.exists()


def test_watch_modes_and_fixed_config_target(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    starts: list[bool] = []
    opened: list[Path] = []
    api = DesktopAPI(cfg, choose_directory=lambda: None)

    def start(config: Config, *, execute: bool) -> int:
        assert config is cfg
        starts.append(execute)
        return 42

    monkeypatch.setattr(gui_api, "start_background", start)
    monkeypatch.setattr(gui_api, "stop_watch", lambda _: False)
    monkeypatch.setattr(gui_api, "open_path", opened.append)
    assert api.choose_directory() == {"path": None}
    api.open_config()
    assert opened == [cfg.config_path]
    api.set_watch("preview")
    plan: dict[str, Any] = api.set_watch("execute")
    assert starts == [False] and plan["paths"] == [str(cfg.watch_dirs[0])]
    api.confirm(plan["token"])
    assert starts == [False, True]
    assert api.set_watch("stop")["message"] == "监听当前未运行。"
    with pytest.raises(ValueError):
        api.set_watch("true")


def test_slow_scan_cannot_replace_a_newer_snapshot(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = DesktopAPI(cfg)
    entered, finish = threading.Event(), threading.Event()
    slow = cfg.watch_dirs[0] / "slow"
    slow.mkdir()

    def scan(view: gui_api.View, directory: Path, *args: Any, **kwargs: Any) -> Any:
        if directory == slow:
            entered.set()
            assert finish.wait(5)
        return scan_view(view, directory, *args, **kwargs)

    monkeypatch.setattr(gui_api, "scan_view", scan)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(api.scan, "large", str(slow))
        try:
            assert entered.wait(5)
            api.scan("large", str(cfg.watch_dirs[0]))
        finally:
            finish.set()
        with pytest.raises(ValueError, match="更新"):
            job.result()


def test_close_retires_scan_and_queued_confirmations(
    cfg: Config,
    monkeypatch: pytest.MonkeyPatch,
    recycled: list[Path],
) -> None:
    folder = cfg.watch_dirs[0]
    (folder / "note.txt").write_text("content", encoding="utf-8")
    api = DesktopAPI(cfg)
    ready: dict[str, Any] = api.scan("large", str(folder))
    approval: dict[str, Any] = api.preview_recycle(ready["snapshot"], [0])
    entered, finish = threading.Event(), threading.Event()

    def waiting(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert finish.wait(5)
        return [], []

    monkeypatch.setattr(gui_api, "scan_view", waiting)
    with ThreadPoolExecutor(max_workers=1) as pool:
        scan = pool.submit(api.scan, "dedup", str(folder))
        try:
            assert entered.wait(5)
            api.close()
            api.close()
        finally:
            finish.set()
        with pytest.raises(ValueError, match="更新"):
            scan.result()
    with pytest.raises(ValueError, match="关闭"):
        api.confirm(approval["token"])
    with pytest.raises(ValueError, match="关闭"):
        api.scan("large", str(folder))
    with pytest.raises(ValueError, match="关闭"):
        api.set_watch("preview")
    with pytest.raises(ValueError, match="关闭"):
        api.set_theme("dark")
    assert not recycled
