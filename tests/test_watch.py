from __future__ import annotations

import os
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from neat_keeper.config import Config, load_config
from neat_keeper.history import History
from neat_keeper.safety import Safety
from neat_keeper.watch import WatchWorker, run_watch


@pytest.fixture
def config(tmp_path: Path) -> Config:
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    state = tmp_path / "state"
    cfg = load_config(state / "config.yaml", state_dir=state)
    return replace(
        cfg,
        watch_dirs=(downloads,),
        categories={"Books": (".pdf",), "Packages": (".zip",)},
        installers=frozenset({".zip"}),
        stable_seconds=5.0,
        sweep_seconds=600.0,
    )


class Clock:
    def __init__(self) -> None:
        self.elapsed = 0.0

    def __call__(self) -> float:
        return self.elapsed


def test_dry_run_waits_for_two_stable_samples_and_creates_nothing(
    config: Config,
) -> None:
    (root,) = config.watch_dirs
    book = root / "manual.PDF"
    book.write_bytes(b"a")
    clock = Clock()
    log: list[str] = []
    worker = WatchWorker(
        config,
        Safety(config),
        None,
        [root],
        execute=False,
        report=log.append,
        monotonic=clock,
    )
    worker.reconcile()
    clock.elapsed = 5
    book.write_bytes(b"more")
    worker.tick()  # A missed write event is detected by the size/mtime sample.
    clock.elapsed = 7
    worker.consider(book, event=True)
    clock.elapsed = 11
    worker.tick()
    assert not log
    clock.elapsed = 12
    worker.tick()
    worker.reconcile()
    clock.elapsed = 30
    worker.tick()
    assert (
        len(log) == 1 and "4 B" in log[0] and str(root / "Books" / book.name) in log[0]
    )
    assert list(root.iterdir()) == [book]
    assert not (config.state_dir / "history.sqlite").exists()


def test_archive_avoids_collisions_and_undo_restores_original(config: Config) -> None:
    (root,) = config.watch_dirs
    book = root / "notes.PDF"
    book.write_text("new", encoding="utf-8")
    books = root / "Books"
    books.mkdir()
    existing = books / book.name
    existing.write_text("old", encoding="utf-8")
    clock = Clock()
    guard = Safety(config)
    history = History(config.state_dir / "history.sqlite", guard)
    log: list[str] = []
    worker = WatchWorker(
        config, guard, history, [root], execute=True, report=log.append, monotonic=clock
    )
    worker.reconcile()
    clock.elapsed = 5
    worker.tick()
    assert (books / "notes (1).PDF").read_text(encoding="utf-8") == "new"
    assert existing.read_text(encoding="utf-8") == "old"
    worker.reconcile()
    clock.elapsed = 15
    worker.tick()
    assert len(log) == 1  # Already archived files are never archived a second time.
    history.undo(execute=True)
    assert book.read_text(encoding="utf-8") == "new"


def test_expiry_checks_access_time_and_limits_scan_scope(
    config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (root,) = config.watch_dirs
    package_dir = root / "Packages"
    project = root / "Unrelated"
    git = root / ".git"
    for directory in [package_dir, project, git]:
        directory.mkdir()
    old_files = [
        directory / "old.ZIP" for directory in (root, package_dir, project, git)
    ]
    now = int(time.time())
    old = now - 31 * 86400
    for item in old_files:
        item.write_bytes(b"data")
        os.utime(item, (old, now))  # A recent mtime does not prevent installer expiry.
    recent = package_dir / "recent.zip"
    recent.write_bytes(b"data")
    os.utime(recent, (now, old))
    trash = tmp_path / "fake-trash"
    trash.mkdir()
    recycled: list[Path] = []

    def recycle(path: str) -> None:
        item = Path(path)
        item.rename(trash / str(len(recycled)))
        recycled.append(item)

    monkeypatch.setattr("neat_keeper.history.send2trash", recycle)
    guard = Safety(config)
    history = History(config.state_dir / "history.sqlite", guard)
    clock = Clock()
    worker = WatchWorker(
        config,
        guard,
        history,
        [root],
        execute=True,
        report=lambda _: None,
        monotonic=clock,
        wall_time=lambda: float(now),
    )
    worker.reconcile()
    clock.elapsed = 6
    worker.tick()
    assert set(recycled) == set(old_files[:2])
    assert all(item.exists() for item in old_files[2:] + [recent])


def test_installer_access_after_preview_invalidates_trash_plan(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (root,) = config.watch_dirs
    package_dir = root / "Packages"
    package_dir.mkdir()
    item = package_dir / "application.zip"
    item.write_bytes(b"data")
    old = time.time() - 60 * 86400
    os.utime(item, (old, old))
    guard = Safety(config)
    history = History(config.state_dir / "history.sqlite", guard)
    new_batch = history.new_batch

    def mark_accessed(label: str) -> str:
        # Simulate opening the installer between planning and the journal's final check.
        os.utime(item, (time.time(), old))
        return new_batch(label)

    monkeypatch.setattr(history, "new_batch", mark_accessed)
    monkeypatch.setattr(
        "neat_keeper.history.send2trash", lambda _: pytest.fail("recently accessed")
    )
    clock = Clock()
    log: list[str] = []
    worker = WatchWorker(
        config, guard, history, [root], execute=True, report=log.append, monotonic=clock
    )
    worker.reconcile()
    clock.elapsed = 9
    worker.tick()
    assert item.exists()
    assert len(log) == 1 and "跳过" in log[0]


def test_native_observer_archives_new_file_and_stops(config: Config) -> None:
    cfg = replace(config, stable_seconds=0.12)
    (root,) = cfg.watch_dirs
    ready, archived, stop = threading.Event(), threading.Event(), threading.Event()
    errors: list[Exception] = []

    def watch() -> None:
        guard = Safety(cfg)
        history = History(cfg.state_dir / "history.sqlite", guard)

        def report(message: str) -> None:
            if message.startswith("已归档"):
                archived.set()

        try:
            run_watch(
                cfg,
                guard,
                history,
                execute=True,
                report=report,
                ready=ready.set,
                should_stop=stop.is_set,
            )
        except Exception as exc:  # noqa: BLE001 -- Forward thread failures to pytest.
            errors.append(exc)
            ready.set()

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
        assert ready.wait(10) and not errors
        (root / "incoming.pdf").write_bytes(b"complete")
        assert archived.wait(10), errors
        assert (root / "Books" / "incoming.pdf").read_bytes() == b"complete"
    finally:
        stop.set()
        thread.join(5)
    assert not thread.is_alive() and not errors
