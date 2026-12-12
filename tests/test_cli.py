from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from neat_keeper import cli, history
from neat_keeper.config import load_config
from neat_keeper.history import History
from neat_keeper.safety import Safety

runner = CliRunner()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "profile"
    profile.mkdir()
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("COLUMNS", "160")
    return profile


def test_entrypoint_generates_config_and_help(home: Path) -> None:
    result = runner.invoke(cli.app, [])
    assert result.exit_code == 0, result.exception
    assert "clean-dev" in result.output and "dedup" in result.output
    assert (home / ".neat-keeper/config.yaml").is_file()
    assert not (home / ".neat-keeper/history.sqlite").exists()


def test_dedup_preview_and_confirm(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    copies = home / "copies"
    copies.mkdir()
    old, new = copies / "old.txt", copies / "new.txt"
    for path in (old, new):
        path.write_bytes(b"shared bytes")
    os.utime(old, (1_600_000_000, 1_600_000_000))
    recycled = home / "simulated-bin"
    monkeypatch.setattr(history, "send2trash", lambda p: Path(p).rename(recycled))
    args = ["dedup", str(copies)]
    for flags in ([], ["--dry-run"], ["--execute"]):
        result = runner.invoke(cli.app, args + flags, input="n\n")
        assert result.exit_code == 0, result.exception
        assert all(path.exists() for path in (old, new))
        assert not (home / ".neat-keeper/history.sqlite").exists()
    result = runner.invoke(cli.app, args + ["--execute"], input="y\n")
    assert result.exit_code == 0, result.exception
    assert new.is_file() and recycled.is_file() and not old.exists()
    assert (home / ".neat-keeper/history.sqlite").is_file()


def test_cache_is_revalidated_after_confirmation(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = home / "project"
    cache = root / "build"
    cache.mkdir(parents=True)
    old = 1_500_000_000
    os.utime(cache, (old, old))
    args = ["clean-dev", str(root)]
    preview = runner.invoke(cli.app, args)
    assert preview.exit_code == 0 and "build" in preview.output

    def change_before_confirmation(*args: object, **kwargs: object) -> bool:
        (cache / "active-output").touch()
        return True

    monkeypatch.setattr(cli.typer, "confirm", change_before_confirmation)
    monkeypatch.setattr(
        history, "send2trash", lambda _: pytest.fail("active build recycled")
    )
    result = runner.invoke(cli.app, args + ["--execute"])
    assert result.exit_code == 1
    assert (cache / "active-output").exists()


def test_clean_dev_executes_after_confirmation(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = home / "work"
    cache = root / "target"
    cache.mkdir(parents=True)
    old = 1_500_000_000
    os.utime(cache, (old, old))
    recycled = home / "test-bin"
    monkeypatch.setattr(history, "send2trash", lambda p: Path(p).rename(recycled))
    result = runner.invoke(
        cli.app, ["clean-dev", str(root), "--days", "15", "--execute"], input="y\n"
    )
    assert result.exit_code == 0, result.exception
    assert recycled.is_dir() and not cache.exists()


def test_conflicting_flags_and_git_root(home: Path) -> None:
    for flags in (["--execute", "--dry-run"], ["--dry-run", "--execute"]):
        assert runner.invoke(cli.app, ["dedup", str(home), *flags]).exit_code != 0
    git = home / ".git"
    git.mkdir()
    assert runner.invoke(cli.app, ["large", str(git)]).exit_code != 0
    assert not (home / ".neat-keeper/history.sqlite").exists()


def test_large_reports_empty_and_literal_markup(home: Path) -> None:
    data = home / "data"
    (data / "unoccupied").mkdir(parents=True)
    (data / "[bold].txt").write_text("sample", encoding="utf-8")
    result = runner.invoke(cli.app, ["large", str(data)])
    assert result.exit_code == 0, result.exception
    assert "unoccupied" in result.output and "[bold].txt" in result.output


def test_undo_default_is_preview_then_explicit_batch(home: Path) -> None:
    config = load_config()
    journal = History(config.state_dir / "history.sqlite", Safety(config))
    source, archive = home / "book.pdf", home / "Books/book.pdf"
    source.write_bytes(b"book")
    batch = journal.new_batch("watch")
    journal.move(batch, source, archive)
    result = runner.invoke(cli.app, ["undo"])
    assert result.exit_code == 0 and archive.exists()
    result = runner.invoke(cli.app, ["undo", "--batch", batch, "--execute"])
    assert result.exit_code == 0, result.exception
    assert source.read_bytes() == b"book" and not archive.exists()
