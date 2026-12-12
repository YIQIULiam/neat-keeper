from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from neat_keeper import scan

if TYPE_CHECKING:
    from neat_keeper.safety import Safety


class _Policy:
    """Keep the scanner tests independent of the host's real system folders."""

    def allowed(self, path: Path) -> bool:
        return all(part not in {".git", "ignored"} for part in path.parts)

    def can_mutate(self, path: Path) -> bool:
        return self.allowed(path)


@pytest.fixture
def policy() -> Safety:
    return cast("Safety", _Policy())


OLD = 1_600_000_000
CUTOFF = OLD + 86_400


def _age_tree(root: Path) -> None:
    for path in root.rglob("*"):
        os.utime(path, (OLD, OLD))
    os.utime(root, (OLD, OLD))


def test_caches_are_disjoint_and_use_descendant_mtimes(
    tmp_path: Path, policy: Safety
) -> None:
    outer = tmp_path / "build"
    inner = outer / "target"
    inner.mkdir(parents=True)
    (inner / "module").write_bytes(b"abc")
    (outer / "extra").write_bytes(b"de")
    _age_tree(outer)
    found, issues = scan.find_caches(tmp_path, {"build", "target"}, CUTOFF, policy)
    assert not issues
    assert [(cache.path, cache.size) for cache in found] == [(outer, 5)]
    assert scan.cache_still_safe(found[0], CUTOFF, policy)
    os.utime(outer / "extra", (CUTOFF, CUTOFF))
    assert not scan.cache_still_safe(found[0], CUTOFF, policy)
    nested, _ = scan.find_caches(tmp_path, {"build", "target"}, CUTOFF, policy)
    assert [cache.path for cache in nested] == [inner]


def test_cache_changed_to_another_old_tree_is_rejected(
    tmp_path: Path, policy: Safety
) -> None:
    cache = tmp_path / "dist"
    cache.mkdir()
    artifact = cache / "old"
    artifact.write_bytes(b"output")
    _age_tree(cache)
    candidates, _ = scan.find_caches(tmp_path, {"dist"}, CUTOFF, policy)
    artifact.rename(cache / "new")
    _age_tree(cache)
    assert not scan.cache_still_safe(candidates[0], CUTOFF, policy)


@pytest.mark.parametrize("excluded_name", [".git", "ignored"])
def test_exclusion_protects_entire_cache(
    tmp_path: Path,
    policy: Safety,
    excluded_name: str,
) -> None:
    cache = tmp_path / "build"
    excluded = cache / "objects" / excluded_name
    excluded.mkdir(parents=True)
    _age_tree(cache)
    candidates, _ = scan.find_caches(tmp_path, {"build"}, CUTOFF, policy)
    assert not candidates


def test_failed_directory_prevents_trash_and_is_reported(
    tmp_path: Path,
    policy: Safety,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = tmp_path / "node_modules"
    denied = cache / "private"
    denied.mkdir(parents=True)
    _age_tree(cache)
    real_scandir = os.scandir

    def reject(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        if path == denied:
            raise PermissionError("denied by test")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", reject)
    caches, errors = scan.find_caches(tmp_path, {"node_modules"}, CUTOFF, policy)
    assert not caches
    assert [error.path for error in errors] == [denied]
    assert "denied" in errors[0].message


def test_dedup_hashes_only_colliding_sizes_and_prefixes(
    tmp_path: Path,
    policy: Safety,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prefix = b"a" * 4096
    blobs = {
        "keeper": prefix + b"X",
        "older": prefix + b"X",
        "tail": prefix + b"Y",
        "head": b"b" * 4097,
        "unique": b"short",
    }
    for name, content in blobs.items():
        path = tmp_path / name
        path.write_bytes(content)
        seconds = OLD + int(name == "keeper")
        os.utime(path, (seconds, seconds))
    calls: list[tuple[str, bool]] = []
    real_hash = scan._hash

    def counting_hash(record: scan.FileRecord, safety: Safety, *, prefix: bool) -> str:
        calls.append((record.path.name, prefix))
        return real_hash(record, safety, prefix=prefix)

    monkeypatch.setattr(scan, "_hash", counting_hash)
    groups, errors = scan.find_duplicates(tmp_path, policy)
    assert not errors
    assert len(groups) == 1
    assert groups[0].keeper.path.name == "keeper"
    assert [item.path.name for item in groups[0].copies] == ["older"]
    assert sorted(name for name, partial in calls if partial) == [
        "head",
        "keeper",
        "older",
        "tail",
    ]
    assert sorted(name for name, partial in calls if not partial) == [
        "keeper",
        "older",
        "tail",
    ]


@pytest.mark.parametrize("which", ["keeper", "copy"])
def test_dedup_rechecks_both_paths(tmp_path: Path, policy: Safety, which: str) -> None:
    for name in ("a.exe", "b.exe"):
        path = tmp_path / name
        path.write_bytes(b"12345")
        os.utime(path, (OLD, OLD))
    groups, _ = scan.find_duplicates(tmp_path, policy)
    group = groups[0]
    assert group.keeper.path.name == "a.exe"
    copy = group.copies[0]
    assert scan.duplicate_still_safe(group, copy, policy)
    assert not scan.duplicate_still_safe(group, group.keeper, policy)
    chosen = group.keeper.path if which == "keeper" else copy.path
    chosen.write_bytes(b"00000")
    os.utime(chosen, (OLD, OLD))
    assert not scan.duplicate_still_safe(group, copy, policy)


def test_hard_links_are_not_trash_candidates(tmp_path: Path, policy: Safety) -> None:
    linked = tmp_path / "linked"
    linked.write_bytes(b"shared blocks")
    try:
        os.link(linked, tmp_path / "alias")
    except OSError as exc:
        pytest.skip(f"Hard links unavailable on test volume: {exc}")
    (tmp_path / "standalone").write_bytes(linked.read_bytes())
    groups, issues = scan.find_duplicates(tmp_path, policy)
    assert not issues
    assert not groups


def test_symlinked_directory_protects_cache(tmp_path: Path, policy: Safety) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "important").write_bytes(b"keep")
    cache = tmp_path / "build"
    cache.mkdir()
    try:
        (cache / "jump").symlink_to(elsewhere, target_is_directory=True)
    except OSError as exc:
        if os.name != "nt":
            pytest.skip(f"Directory symlinks unavailable: {exc}")
        # Standard Windows accounts can create junctions without symlink privileges.
        from _winapi import CreateJunction

        CreateJunction(str(elsewhere), str(cache / "jump"))
    os.utime(cache, (OLD, OLD))
    caches, _ = scan.find_caches(tmp_path, {"build"}, CUTOFF, policy)
    assert not caches
    top, _, _ = scan.find_large(tmp_path, policy)
    assert [record.path for record in top] == [elsewhere / "important"]


def test_top_thirty_and_physical_emptiness(tmp_path: Path, policy: Safety) -> None:
    for size in range(35):
        (tmp_path / f"file-{size}").write_bytes(b"X" * size)
    (tmp_path / "hidden-only" / ".git").mkdir(parents=True)
    empty = tmp_path / "parent" / "empty"
    empty.mkdir(parents=True)
    top, directories, errors = scan.find_large(tmp_path, policy)
    assert not errors
    assert [record.size for record in top] == list(range(34, 4, -1))
    assert directories == [empty]


@pytest.mark.parametrize("name", ["absent", "plain-file", "ignored"])
def test_unscannable_root_reports_issue(
    tmp_path: Path, policy: Safety, name: str
) -> None:
    root = tmp_path / name
    if name == "plain-file":
        root.touch()
    files, empty, issues = scan.find_large(root, policy)
    assert not files and not empty
    assert issues[0].path == root
