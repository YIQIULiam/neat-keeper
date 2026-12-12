from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml
from textual.widgets import Input, Select, Static, TabbedContent

from neat_keeper import history, tui
from neat_keeper.config import Config, default_yaml, load_config
from neat_keeper.service import WatchStatus
from neat_keeper.system_clean import ReviewRow
from neat_keeper.tui import Decision, KeeperApp, ReviewPane


@pytest.fixture
def settings(tmp_path: Path) -> Config:
    folder = tmp_path / "files"
    folder.mkdir()
    data = yaml.safe_load(default_yaml())
    data.update(
        watch_dirs=[str(folder)],
        ignore_paths=[str(tmp_path / "private")],
        system_clean={"global_cache_dirs": {}, "temp_dirs": [], "messenger_dirs": []},
    )
    return load_config(
        state_dir=tmp_path / "state", initial=yaml.safe_dump(data).encode()
    )


def test_large_keyboard_preview_default_cancel_and_explicit_recycle(
    settings: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = settings.watch_dirs[0]
    (root / "b").write_bytes(b"BB")
    (root / "a").write_bytes(b"a")
    bin_dir = tmp_path / "simulated-bin"
    bin_dir.mkdir()

    def simulated_trash(path: str) -> None:
        Path(path).rename(bin_dir / Path(path).name)

    monkeypatch.setattr(history, "send2trash", simulated_trash)

    async def run() -> None:
        app = KeeperApp(settings)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("f2")
            assert app.query_one(TabbedContent).active == "large"
            await pilot.click("#scan-large")
            await app.workers.wait_for_complete()
            pane = app.query_one("#view-large", ReviewPane)
            assert pane.table.row_count == 2
            pane.table.focus()
            await pilot.press("down", "space")
            assert pane.selected == {1}
            assert "1 B" in str(app.query_one("#total-large", Static).render())
            await pilot.press("enter")
            assert isinstance(app.screen, Decision) and app.focused is not None
            assert app.focused.id == "cancel"
            await pilot.press("tab")
            assert app.focused is not None and app.focused.id == "execute"
            await pilot.press("shift+tab")
            await pilot.press("enter")
            assert (root / "a").exists() and not app.history.db_path.exists()
            pane.table.focus()
            await pilot.press("enter")
            await pilot.click("#execute")
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert (bin_dir / "a").read_bytes() == b"a"
            assert (root / "b").read_bytes() == b"BB" and not pane.selected

    asyncio.run(run())


def test_dedup_bulk_select_excludes_keeper_and_editing_root_discards_selection(
    settings: Config,
) -> None:
    for name in ("a", "b", "c"):
        (settings.watch_dirs[0] / name).write_bytes(b"same")

    async def run() -> None:
        app = KeeperApp(settings)
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.press("f3")
            await pilot.click("#scan-dedup")
            await app.workers.wait_for_complete()
            pane = app.query_one("#view-dedup", ReviewPane)
            pane.table.focus()
            await pilot.press("a")
            assert len(pane.selected) == 2
            assert all(pane.records[i].selectable for i in pane.selected)
            pane.query_one("#filter-dedup", Input).value = "no match"
            await pilot.pause()
            assert pane.table.row_count == 0
            assert "筛选外 2" in str(pane.query_one("#total-dedup", Static).render())
            pane.query_one("#path-dedup", Input).value = str(settings.state_dir)
            await pilot.pause()
            assert not pane.selected and not pane.records
            assert not app.history.db_path.exists()

    asyncio.run(run())


def test_deep_group_selection_and_open_settings(
    settings: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [
        ReviewRow(
            settings.watch_dirs[0] / group, 100, "过期缓存", group, 0, lambda: True
        )
        for group in ("pip", "npm")
    ]
    monkeypatch.setattr(tui, "scan_view", lambda *a, **k: (records, []))
    opened: list[Path] = []
    monkeypatch.setattr(tui, "open_path", opened.append)

    async def run() -> None:
        app = KeeperApp(settings)
        async with app.run_test(size=(108, 30)) as pilot:
            await pilot.press("f4")
            await pilot.click("#scan-dev-system")
            await app.workers.wait_for_complete()
            pane = app.query_one("#view-dev-system", ReviewPane)
            pane.query_one(Select).value = "npm"
            await pilot.pause()
            await pilot.click("#all-dev-system")
            assert [pane.records[i].group for i in pane.selected] == ["npm"]
            await pilot.press("f5")
            await pilot.click("#open-config")
            assert opened == [settings.config_path]
            assert not app.history.db_path.exists()

    asyncio.run(run())


def test_watch_preview_and_undo_only_confirmed_batch_entries(
    settings: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    starts: list[bool] = []
    stops: list[bool] = []

    def start(config: Config, *, execute: bool) -> int:
        starts.append(execute)
        return 123

    monkeypatch.setattr(tui, "start_background", start)
    monkeypatch.setattr(
        tui, "watch_status", lambda config: WatchStatus(bool(starts) and not stops)
    )

    def stop(config: Config) -> bool:
        stops.append(True)
        return True

    monkeypatch.setattr(tui, "stop_watch", stop)
    root = settings.watch_dirs[0]
    first, second = root / "first", root / "second"
    first.touch()
    second.touch()

    async def run() -> None:
        app = KeeperApp(settings)
        batch = app.history.new_batch("watch")
        app.history.move(batch, first, root / "archive" / "first")
        async with app.run_test(size=(108, 30)) as pilot:
            await app.workers.wait_for_complete()
            assert "1 个文件" in str(app.query_one("#today", Static).render())
            assert await pilot.click("#start-watch")
            await pilot.pause()
            assert isinstance(app.screen, Decision)
            assert await pilot.click("#preview")
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert starts == [False]
            await pilot.click("#undo-batch")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, Decision)
            app.history.move(batch, second, root / "archive" / "second")
            await pilot.click("#execute")
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert first.is_file() and (root / "archive" / "second").is_file()
            assert stops == [True]

    asyncio.run(run())
