from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from edit_my_persona.cli import main


def test_http_without_token_refuses_to_start(repo: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("PERSONA_MCP_TOKEN", raising=False)
    assert main(["--transport", "http", "--repo-dir", str(repo)]) == 2
    assert "refusing to start" in capsys.readouterr().err
    assert not (repo / ".git").exists()  # nothing touched before the check


def test_http_without_token_refuses_to_start_as_a_process(repo: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "edit_my_persona", "--transport", "http", "--repo-dir", str(repo)],
        capture_output=True, text=True, timeout=30, env={k: v for k, v in os.environ.items() if k != "PERSONA_MCP_TOKEN"},
    )  # fmt: skip
    assert proc.returncode == 2
    assert "PERSONA_MCP_TOKEN" in proc.stderr


def test_custom_token_env(repo: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("PERSONA_MCP_TOKEN", "set-but-not-used")
    monkeypatch.delenv("MY_TOKEN", raising=False)
    assert main(["--transport", "http", "--token-env", "MY_TOKEN", "--repo-dir", str(repo)]) == 2
    assert "$MY_TOKEN" in capsys.readouterr().err


def test_requires_repo_dir(monkeypatch, capsys) -> None:
    monkeypatch.delenv("PERSONA_REPO_DIR", raising=False)
    assert main([]) == 2
    assert "--repo-dir" in capsys.readouterr().err


def test_bad_persona_path_is_a_config_error(repo: Path, capsys) -> None:
    assert main(["--repo-dir", str(repo), "--persona-file", "../escape.md"]) == 2
    assert "outside the repository" in capsys.readouterr().err
