from __future__ import annotations

import datetime as dt
import subprocess
from pathlib import Path

import pytest

from edit_my_persona.store import TZ, PersonaStore, StoreConfig

SEED = "# 大肥鱼\n\n你是大肥鱼。\n说话直接。\n"


class StepClock:
    """Deterministic clock: every call advances one second."""

    def __init__(self) -> None:
        self.now = dt.datetime(2026, 12, 3, 13, 0, 0, tzinfo=TZ)

    def __call__(self) -> dt.datetime:
        self.now += dt.timedelta(seconds=1)
        return self.now


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return out.stdout


def commit_count(repo: Path) -> int:
    return int(git(repo, "rev-list", "--count", "HEAD").strip())


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "persona"
    path.mkdir()
    (path / "SOUL.md").write_text(SEED, encoding="utf-8")
    return path


@pytest.fixture
def make_store(repo: Path):
    def _make(**kwargs) -> PersonaStore:
        cfg = StoreConfig(repo_dir=kwargs.pop("repo_dir", repo), **kwargs)
        return PersonaStore(cfg, clock=StepClock())

    return _make


@pytest.fixture
def store(make_store) -> PersonaStore:
    return make_store()
