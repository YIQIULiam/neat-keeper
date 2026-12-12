from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest
import yaml

from neat_keeper.config import Config, load_config
from neat_keeper.safety import Safety, plain_local_path


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return load_config(state_dir=tmp_path / "app-state")


def test_defaults_and_custom_paths(config: Config) -> None:
    assert config.expiry_days == 30
    assert config.config_path == config.state_dir / "config.yaml"
    assert config.config_path.is_file()
    data = yaml.safe_load(config.config_path.read_text("utf-8"))
    data.update(watch_dirs=["Incoming"], expiry_days=7, categories={"Books": [".PDF"]})
    config.config_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    revised = load_config(config.config_path, state_dir=config.state_dir)
    assert revised.categories == {"Books": (".pdf",)}
    assert revised.watch_dirs == (config.state_dir / "Incoming",)
    assert revised.expiry_days == 7


def test_concurrent_first_run(tmp_path: Path) -> None:
    barrier = Barrier(4)
    state = tmp_path / "concurrent"

    def first_run(_: int) -> int:
        barrier.wait(timeout=5)
        return load_config(state_dir=state).expiry_days

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(first_run, range(4))) == [30] * 4


def test_repeated_key_cannot_override_ignore_policy(config: Config) -> None:
    with config.config_path.open("a", encoding="utf-8") as stream:
        stream.write("\nignore_paths: []\n")
    with pytest.raises(ValueError, match="Duplicate YAML key"):
        load_config(config.config_path, state_dir=config.state_dir)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("expiry_days", True),
        ("expiry_days", -1),
        ("stable_seconds", float("nan")),
        ("sweep_seconds", 0),
        ("categories", {"A": [".x"], "B": [".X"]}),
        ("categories", {"../escape": [".abc"]}),
        ("categories", {"CON": [".a"]}),
        ("categories", {"Images": ["*"]}),
        ("cache_names", ["x/y"]),
        ("ignore_names", None),
        ("watch_dirs", [7]),
        ("watch_dirs", ["../outside"]),
    ],
)
def test_invalid_configuration_is_rejected(
    config: Config, field: str, value: object
) -> None:
    data = yaml.safe_load(config.config_path.read_text("utf-8"))
    data[field] = value
    config.config_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(config.config_path, state_dir=config.state_dir)


def test_config_never_initializes_inside_git(tmp_path: Path) -> None:
    path = tmp_path / ".git" / "config.yaml"
    with pytest.raises(ValueError):
        load_config(path, state_dir=tmp_path / "state")
    assert not path.parent.exists()


def test_protections_apply_to_children_and_mutation_ancestors(
    config: Config, tmp_path: Path
) -> None:
    ignore = tmp_path / "café"
    downloads = tmp_path / "Downloads"
    safety = Safety(replace(config, ignore_paths=(ignore,), watch_dirs=(downloads,)))
    for path in (
        tmp_path / ".GiT/index",
        config.state_dir / "history.sqlite",
        tmp_path / "cafe\u0301/nested",
        tmp_path / ".venv" / "bin",
        tmp_path / "download.crdownload",
        tmp_path / "a" / ".." / "b",
    ):
        assert not safety.allowed(path)
    assert safety.allowed(tmp_path)
    assert not safety.can_mutate(tmp_path)
    assert not safety.can_mutate(downloads)
    assert safety.can_mutate(downloads / "sample.txt")
    system = Path(os.environ["SystemRoot"]) if os.name == "nt" else Path("/System")
    assert not safety.allowed(system / "anything")


def test_linked_directory_never_traversed(config: Config, tmp_path: Path) -> None:
    real = tmp_path / "data"
    real.mkdir()
    via = tmp_path / "alias"
    try:
        via.symlink_to(real, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        from _winapi import CreateJunction

        CreateJunction(str(real), str(via))
    assert not plain_local_path(via / "new.pdf")
    assert not Safety(config).allowed(via)
