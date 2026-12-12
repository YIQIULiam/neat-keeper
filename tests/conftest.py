"""Keep macOS filesystem tests outside its protected /private/var temp tree."""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


def pytest_configure(config: pytest.Config) -> None:
    if sys.platform == "darwin" and config.option.basetemp is None:
        # pytest owns this unique directory. Never give it an existing project path.
        scratch = TemporaryDirectory(
            prefix=".neat-tests-", dir=Path(__file__).resolve().parents[1]
        )
        config.option.basetemp = str(Path(scratch.name) / "sandbox")
        config.add_cleanup(scratch.cleanup)
