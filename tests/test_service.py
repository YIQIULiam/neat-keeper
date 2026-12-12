from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from neat_keeper.config import Config, load_config
from neat_keeper.history import History
from neat_keeper.safety import Safety
from neat_keeper.service import serve, start_background, stop_watch


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    home = tmp_path / "home"
    downloads = home / "Downloads"
    downloads.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    config_path = load_config().config_path
    values = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    values.update(watch_dirs=[str(downloads)], stable_seconds=0.15, sweep_seconds=2)
    config_path.write_text(yaml.safe_dump(values), encoding="utf-8")
    return load_config(config_path)


def test_single_instance_and_token_stop(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    errors: list[Exception] = []

    def fake_watch(
        config: Config,
        safety: Safety,
        history: History | None,
        *,
        execute: bool,
        report: Callable[[str], None],
        ready: Callable[[], None],
        should_stop: Callable[[], bool],
    ) -> None:
        ready()
        started.set()
        deadline = time.monotonic() + 12
        while not should_stop() and time.monotonic() < deadline:
            time.sleep(0.02)

    monkeypatch.setattr("neat_keeper.service.run_watch", fake_watch)
    guard = Safety(config)

    def first_service() -> None:
        try:
            serve(config, guard, None, execute=False, report=lambda _: None)
        except Exception as error:  # noqa: BLE001 -- Forward thread failures to pytest.
            errors.append(error)
            started.set()

    assert not stop_watch(config)
    thread = threading.Thread(target=first_service, daemon=True)
    thread.start()
    try:
        assert started.wait(5) and not errors
        with pytest.raises(ValueError, match="已有监听"):
            serve(config, guard, None, execute=False, report=lambda _: None)
    finally:
        stopped = stop_watch(config)
        thread.join(5)
    assert stopped and not thread.is_alive() and not errors
    assert not stop_watch(config)


def test_stale_pid_does_not_trigger_a_stop(config: Config) -> None:
    # Simulate a killed process that left its 'ready' row behind.
    invalid = replace(config, watch_dirs=())
    with pytest.raises(ValueError, match="没有可监听"):
        serve(invalid, Safety(invalid), None, execute=False, report=lambda _: None)
    with closing(sqlite3.connect(config.state_dir / "watch.sqlite")) as db, db:
        db.execute("UPDATE runs SET pid=1, phase='ready', stop=0")
    assert not stop_watch(config)


def test_detached_dry_run_start_log_and_stop(config: Config) -> None:
    (root,) = config.watch_dirs
    document = root / "background.pdf"
    document.write_bytes(b"ok")
    pid = start_background(config, execute=False)
    try:
        assert pid > 0
        with pytest.raises(ValueError, match="已有监听"):
            start_background(config, execute=False)
        log = config.state_dir / "watch.log"
        deadline = time.monotonic() + 8
        while (
            "background.pdf" not in log.read_text(encoding="utf-8")
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        assert "background.pdf" in log.read_text(encoding="utf-8")
        assert document.exists() and not (root / "Documents").exists()
        assert not (config.state_dir / "history.sqlite").exists()
    finally:
        assert stop_watch(config)
