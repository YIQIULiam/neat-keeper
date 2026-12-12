from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest

from neat_keeper import history as journal
from neat_keeper.history import History


class TestArea:
    """Limit test mutations to the pytest sandbox."""

    __test__ = False

    def __init__(self, root: Path) -> None:
        self.root = root
        self.blocked: set[Path] = set()

    def can_mutate(self, path: Path) -> bool:
        return path.is_relative_to(self.root) and path not in self.blocked


@pytest.fixture
def history(tmp_path: Path) -> History:
    return History(tmp_path / "state" / "history.sqlite", TestArea(tmp_path))


def test_preview_with_no_database(history: History) -> None:
    assert history.undo() == []
    assert not history.db_path.parent.exists()
    with pytest.raises(ValueError):
        history.undo("missing")


def test_reverse_move_chain_and_select_batch(history: History, tmp_path: Path) -> None:
    a, b, c, d, e = [tmp_path / name for name in ("a", "b", "c", "d", "e")]
    a.write_bytes(b"first")
    d.write_bytes(b"second")
    group = history.new_batch("watch")
    history.move(group, a, b)
    history.move(group, b, c)
    later = history.new_batch("watch")
    history.move(later, d, e)

    assert [i.status for i in history.undo(group)] == ["preview", "preview"]
    assert history.undo()[0].batch == later
    assert c.read_bytes() == b"first" and e.read_bytes() == b"second"
    assert [i.status for i in history.undo(group, execute=True)] == [
        "restored",
        "restored",
    ]
    assert a.read_bytes() == b"first" and e.read_bytes() == b"second"
    assert history.undo(execute=True)[0].status == "restored"
    assert d.read_bytes() == b"second" and history.undo() == []
    assert all(i.status == "already" for i in history.undo(group, execute=True))


def test_collisions_changes_and_retry(history: History, tmp_path: Path) -> None:
    path = tmp_path / "text"
    archived = tmp_path / "docs" / path.name
    batch = history.new_batch("watch")
    path.write_bytes(b"original")
    history.move(batch, path, archived)
    path.write_bytes(b"new file at original location")
    assert history.undo(execute=True)[0].status == "skipped"
    assert path.read_bytes() == b"new file at original location"
    with pytest.raises(FileExistsError):
        history.move(batch, path, archived)
    assert archived.read_bytes() == b"original"
    path.rename(tmp_path / "keep-new")
    archived.write_bytes(b"edited after organizing")
    assert history.undo(execute=True)[0].status == "skipped"
    assert archived.exists() and not path.exists()


def test_failed_validator_and_changed_policy(tmp_path: Path) -> None:
    policy = TestArea(tmp_path)
    history = History(tmp_path / "history.sqlite", policy)
    batch = history.new_batch("watch")
    original, archived = tmp_path / "f", tmp_path / "archive" / "f"
    original.touch()
    with pytest.raises(OSError):
        history.move(batch, original, archived, validate=lambda: False)
    assert original.is_file() and not archived.parent.exists()
    history.move(batch, original, archived)
    policy.blocked.add(original)
    assert history.undo(execute=True)[0].status == "skipped"
    assert archived.is_file()
    policy.blocked.clear()
    assert history.undo(execute=True)[0].status == "restored"


def test_interrupted_moves_and_undo(
    history: History, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original, archived = tmp_path / "f", tmp_path / "archive" / "f"
    original.write_bytes(b"payload")
    batch = history.new_batch("watch")
    rename = journal._rename_exclusive

    def stop_after_filesystem_change(source: Path, destination: Path) -> None:
        rename(source, destination)
        raise KeyboardInterrupt

    monkeypatch.setattr(journal, "_rename_exclusive", stop_after_filesystem_change)
    with pytest.raises(KeyboardInterrupt):
        history.move(batch, original, archived)
    assert archived.read_bytes() == b"payload"
    assert history.undo()[0].status == "preview"
    with pytest.raises(KeyboardInterrupt):
        history.undo(execute=True)
    assert original.read_bytes() == b"payload"
    assert history.undo(execute=True)[0].status == "already"
    assert history.undo() == []


def test_trash_uses_backend_and_has_no_delete_fallback(
    history: History, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = tmp_path / "file.txt"
    item.write_bytes(b"keep")
    batch = history.new_batch("dedup")

    def unavailable(path: str) -> None:
        raise PermissionError(path)

    monkeypatch.setattr(journal, "send2trash", unavailable)
    with pytest.raises(PermissionError):
        history.trash(batch, item)
    assert item.read_bytes() == b"keep"

    def recycle(path: str) -> None:
        Path(path).rename(tmp_path / "test-trash")

    monkeypatch.setattr(journal, "send2trash", recycle)
    history.trash(batch, item)
    assert history.undo() == []
    assert [i.status for i in history.undo(batch, execute=True)] == ["trash"]
    assert (tmp_path / "test-trash").read_bytes() == b"keep"
    with closing(sqlite3.connect(history.db_path)) as db:
        assert db.execute("SELECT state FROM actions ORDER BY id").fetchall() == [
            ("failed",),
            ("done",),
        ]


def test_concurrent_collision_preserves_both(history: History, tmp_path: Path) -> None:
    batch = history.new_batch("watch")
    files = (tmp_path / "first", tmp_path / "second")
    for file in files:
        file.write_text(file.name)
    target = tmp_path / "archive.txt"
    start = Barrier(2)

    def move(file: Path) -> bool:
        start.wait(timeout=5)
        try:
            history.move(batch, file, target)
            return True
        except FileExistsError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(move, files)) == [False, True]
    assert history.undo(execute=True)[0].status == "restored"
    assert all(file.read_text() == file.name for file in files)


def test_hardlinked_database_sidecar_is_rejected(
    history: History, tmp_path: Path
) -> None:
    batch = history.new_batch("watch")
    protected = tmp_path / "do-not-write"
    protected.write_bytes(b"keep")
    os.link(protected, str(history.db_path) + "-journal")
    with pytest.raises(PermissionError):
        history.undo(batch, execute=True)
    assert protected.read_bytes() == b"keep"
