from __future__ import annotations

import os
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from neat_keeper import history as journal
from neat_keeper.config import Config, SmartRename
from neat_keeper.history import History
from neat_keeper.safety import Safety
from neat_keeper.system_clean import _lock_uv, recycle_rows, scan_view

OLD = 1_600_000_000


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    home = tmp_path / "fake-home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    state = home / ".neat-keeper"
    return Config(
        config_path=state / "config.yaml",
        state_dir=state,
        watch_dirs=(home / "Downloads",),
        categories={},
        installers=frozenset(),
        cache_names=frozenset({"build", "node_modules"}),
        expiry_days=30,
        stable_seconds=1,
        sweep_seconds=60,
        ignore_paths=(),
        ignore_names=("ignored",),
        smart_rename=SmartRename(),
        global_cache_dirs={},
        temp_dirs=(),
        messenger_dirs=(),
        messenger_min_bytes=8,
    )


@pytest.fixture
def fake_trash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []
    bin_dir = tmp_path / "simulated-trash"
    bin_dir.mkdir()

    def recycle(name: str) -> None:
        path = Path(name)
        assert path.is_relative_to(tmp_path)
        path.rename(bin_dir / f"item-{len(calls)}")
        calls.append(path)

    monkeypatch.setattr(journal, "send2trash", recycle)
    return calls


def _file(root: Path, name: str, data: bytes = b"content") -> Path:
    result = root / name
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_bytes(data)
    os.utime(result, (OLD, OLD))
    return result


def _old_tree(path: Path) -> None:
    for child in path.rglob("*"):
        os.utime(child, (OLD, OLD))
    os.utime(path, (OLD, OLD))


def test_large_top_fifty_empty_and_changed_rows(
    tmp_path: Path,
    config: Config,
    fake_trash: list[Path],
) -> None:
    root = tmp_path / "review"
    for size in range(55):
        _file(root, f"data-{size}", b"x" * size)
    empty = root / "empty"
    empty.mkdir()
    _file(root, ".git/objects/sensitive", b"x" * 100)
    safety = Safety(config)
    rows, issues = scan_view("large", root, config, safety)
    assert not issues and [row.size for row in rows[:50]] == list(range(54, 4, -1))
    assert [row.path for row in rows[50:]] == [empty]
    assert not fake_trash and not config.state_dir.exists()
    _file(empty, "new")
    rows[1].path.write_bytes(b"changed")
    history = History(config.state_dir / "history.sqlite", safety)
    result = recycle_rows([rows[50], rows[1], rows[0], rows[0]], history)
    assert result.batch
    assert list(result.completed) == fake_trash == [rows[0].path]
    assert {issue.path for issue in result.issues} == {rows[50].path, rows[1].path}
    assert rows[1].path.exists() and (empty / "new").exists()


def test_dedup_keeper_cannot_be_selected_and_changed_keeper_protects_copy(
    tmp_path: Path,
    config: Config,
    fake_trash: list[Path],
) -> None:
    root = tmp_path / "review"
    first = _file(root, "old")
    retained = _file(root, "latest")
    os.utime(retained, (OLD, OLD + 10))
    safety = Safety(config)
    rows, issues = scan_view("dedup", root, config, safety)
    assert not issues
    assert [(row.path, row.selectable) for row in rows] == [
        (retained, False),
        (first, True),
    ]
    history = History(config.state_dir / "history.sqlite", safety)
    assert recycle_rows([rows[0]], history).batch is None
    retained.write_bytes(b"modified")
    result = recycle_rows(rows[1:], history)
    assert result.issues and not fake_trash and first.exists()


def test_tool_boundaries_and_project_scan_overlap(
    tmp_path: Path, config: Config
) -> None:
    project = tmp_path / "tree"
    pip, npm, uv, yarn = (project / name for name in ("pip", "npm", "uv", "yarn"))
    wheel = _file(pip, "wheels/aa/local.whl")
    _file(pip, "wheels/aa/origin.json")
    _file(pip, "unrecognized/build/active")
    package = _file(npm, "_cacache/content-v2/sha512/88/obj")
    _file(npm, "_npx/run/node_modules/package")
    _file(npm, "_cacache/index-v5/xx/index")
    index = _file(uv, "simple-v28/pypi/demo.rkyv")
    _file(uv, ".lock", b"")
    _file(uv, "archive-v0/a/user-environment.py")
    _file(uv, "simple-v28/pypi/demo.lock")
    yarn_pkg = yarn / "v6/npm-example-1.0"
    _file(yarn_pkg, "node_modules/example/bin.js")
    active = yarn / "v6/npm-active-1.0"
    _file(active, "node_modules/example/index.js")
    _file(yarn, "berry/cache/active-pnp.zip")
    local = project / "src/build"
    _file(local, "artifact")
    _old_tree(project)
    (active / "node_modules/example/index.js").touch()
    config = replace(
        config,
        global_cache_dirs={"pip": (pip,), "npm": (npm,), "uv": (uv,), "yarn": (yarn,)},
    )
    rows, issues = scan_view("dev-system", project, config, Safety(config))
    assert not issues
    assert {row.path for row in rows} == {wheel, package, index, yarn_pkg, local}
    assert all(row.selectable for row in rows)
    large, _ = scan_view("large", project, config, Safety(config))
    assert not next(row for row in large if row.path == index).selectable


def test_uv_lock_required_until_mock_recycling_finishes(
    tmp_path: Path,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uv = tmp_path / "uv"
    root = tmp_path / "project"
    root.mkdir()
    index = _file(uv, "interpreter-v6/abc/file.msgpack")
    lock = _file(uv, ".lock", b"")
    config = replace(config, global_cache_dirs={"uv": (uv,)})
    safety = Safety(config)
    rows, issues = scan_view("dev", root, config, safety)
    assert not issues and [row.path for row in rows] == [index]
    history = History(config.state_dir / "history.sqlite", safety)
    with _lock_uv(lock, safety):
        blocked = recycle_rows(rows, history)
        assert blocked.batch is None and blocked.issues and index.exists()

    def recycle(name: str) -> None:
        assert Path(name) == index
        with pytest.raises(OSError), _lock_uv(lock, safety):
            pytest.fail("lock was not held throughout the trash operation")
        index.rename(tmp_path / "simulated-trash-item")

    monkeypatch.setattr(journal, "send2trash", recycle)
    assert recycle_rows(rows, history).completed == (index,)
    assert lock.exists() and lock.stat().st_size == 0


def test_temp_and_receipts_require_stale_access_and_modification_and_receipt_size(
    tmp_path: Path,
    config: Config,
    fake_trash: list[Path],
) -> None:
    transient = tmp_path / "Temp"
    receipts = transient / "FileRecv"
    old_temp = _file(transient, "nested/older")
    old_receipt = _file(receipts, "2025/notes.custom", b"abcdefgh")
    _file(receipts, "small", b"1234567")
    _file(receipts, "profile.db", b"123456789")
    _file(transient, ".git/secret")
    _file(transient, "ignored/keep")
    recent = _file(transient, "recent")
    os.utime(recent, (time.time(), OLD))
    config = replace(config, temp_dirs=(transient,), messenger_dirs=(receipts,))
    safety = Safety(config)
    rows, issues = scan_view("system", tmp_path, config, safety)
    assert not issues
    assert {row.path for row in rows} == {old_temp, old_receipt}
    os.utime(old_receipt, (time.time(), OLD))
    history = History(config.state_dir / "history.sqlite", safety)
    result = recycle_rows(rows, history)
    assert fake_trash == [old_temp]
    assert [issue.path for issue in result.issues] == [old_receipt]
    assert transient.exists() and receipts.exists()


def test_whole_user_home_as_temp_and_ignored_cache_are_never_scanned(
    tmp_path: Path,
    config: Config,
) -> None:
    home = Path.home()
    _file(home, "user/old")
    protected = tmp_path / "ignored"
    _file(protected, "http/old-response")
    config = replace(config, temp_dirs=(home,), global_cache_dirs={"pip": (protected,)})
    root = tmp_path / "project"
    root.mkdir()
    rows, issues = scan_view("dev-system", root, config, Safety(config))
    assert not rows and {issue.path for issue in issues} == {home, protected}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
def test_open_temp_file_is_skipped(
    tmp_path: Path,
    config: Config,
    fake_trash: list[Path],
) -> None:
    root = tmp_path / "Temp"
    path = _file(root, "active-session")
    config = replace(config, temp_dirs=(root,))
    safety = Safety(config)
    rows, _ = scan_view("system", tmp_path, config, safety)
    assert [row.path for row in rows] == [path]
    with path.open("rb"):
        result = recycle_rows(
            rows, History(config.state_dir / "history.sqlite", safety)
        )
    assert result.issues and not fake_trash and path.is_file()


def test_separate_journal_exclusions_cannot_be_loosened_by_a_row(
    tmp_path: Path,
    config: Config,
    fake_trash: list[Path],
) -> None:
    root = tmp_path / "normal"
    item = _file(root, "document")
    rows, _ = scan_view("large", root, config, Safety(config))
    restricted = Safety(replace(config, ignore_paths=(root,)))
    result = recycle_rows(
        rows, History(config.state_dir / "history.sqlite", restricted)
    )
    assert [issue.path for issue in result.issues] == [item]
    assert not fake_trash and item.exists()


@pytest.mark.parametrize("custom", [False, True])
def test_berry_offers_only_old_top_level_global_zip_files(
    tmp_path: Path,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    custom: bool,
) -> None:
    base = tmp_path / ("chosen-global-folder" if custom else "Berry")
    root = base / "cache"
    if custom:
        monkeypatch.setenv("YARN_GLOBAL_FOLDER", str(base))
    else:
        monkeypatch.delenv("YARN_GLOBAL_FOLDER", raising=False)
    expired = _file(root, "pkg-npm-1.0.0-abcdef.zip")
    recently_used = _file(root, "needed.zip")
    os.utime(recently_used, (time.time(), OLD))
    _file(root, "nested/another.zip")
    _file(root, "unknown.index")
    project = tmp_path / "project"
    _file(project, ".yarn/cache/project-immutable.zip")
    config = replace(config, global_cache_dirs={"yarn": (root,)})
    rows, issues = scan_view("dev", project, config, Safety(config))
    assert not issues
    assert [row.path for row in rows] == [expired]
    assert rows[0].selectable
