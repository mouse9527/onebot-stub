"""Git-backed persona store.

The store owns exactly one persona file inside a dedicated git repository.
Every accepted edit is one commit that contains the new persona file, a full
snapshot under ``persona_history/`` and an appended ``changelog.md`` entry
(the same layout the current AstrBot deployment uses).

Concurrency: ``base_version`` is an optimistic lock (content hash of the
persona the caller read), and edits are serialised with an in-process lock
plus an ``flock`` on a lock file inside ``.git`` (protects against a second
server process pointed at the same repository).
"""

from __future__ import annotations

import datetime as _dt
import fcntl
import hashlib
import os
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HISTORY_DIR = "persona_history"
CHANGELOG = "changelog.md"
LOCK_NAME = "edit_my_persona.lock"
EMPTY_VERSION = "empty"
DEFAULT_MAX_BYTES = 64 * 1024
MAX_REASON_CHARS = 500
VERSION_LEN = 12

CHANGELOG_HEADER = "# 人设变更记录\n\n由 `edit_my_persona` 自动追加，每条对应一个 git 提交。\n"


def _tz() -> _dt.tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("Asia/Shanghai")
    except Exception:  # pragma: no cover - only without tz database
        return _dt.timezone(_dt.timedelta(hours=8), "UTC+08:00")


TZ = _tz()


class PersonaError(Exception):
    """A rejected request. ``code`` is machine readable, the message is for the agent."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message, **self.extra}


class ConfigError(Exception):
    """Invalid server configuration (raised at start-up, not to the agent)."""


def content_version(data: bytes | None) -> str:
    if data is None:
        return EMPTY_VERSION
    return hashlib.sha256(data).hexdigest()[:VERSION_LEN]


@dataclass(frozen=True)
class StoreConfig:
    repo_dir: Path
    persona_file: str = "SOUL.md"
    max_bytes: int = DEFAULT_MAX_BYTES
    author_name: str = "大肥鱼"
    author_email: str = "persona-bot@localhost"


class PersonaStore:
    def __init__(self, config: StoreConfig, *, clock: Any = None) -> None:
        self.config = config
        self._clock = clock or (lambda: _dt.datetime.now(TZ))
        self.repo = Path(config.repo_dir).expanduser().resolve()
        self.rel = self._validate_relpath(config.persona_file)
        self.path = self.repo / self.rel
        if config.max_bytes <= 0:
            raise ConfigError("max_bytes must be positive")
        self._lock = threading.Lock()
        self._ensure_repo()

    # ------------------------------------------------------------------ setup

    def _validate_relpath(self, persona_file: str) -> str:
        if not persona_file or not persona_file.strip():
            raise ConfigError("persona file must not be empty")
        raw = Path(persona_file)
        target = (raw if raw.is_absolute() else self.repo / raw).resolve()
        try:
            rel = target.relative_to(self.repo)
        except ValueError:
            raise ConfigError(f"persona file {persona_file!r} is outside the repository {self.repo}") from None
        parts = rel.parts
        if not parts:
            raise ConfigError("persona file must be a file inside the repository, not the repository itself")
        if parts[0] == ".git" or parts[0] == HISTORY_DIR or rel.as_posix() == CHANGELOG:
            raise ConfigError(f"persona file {rel.as_posix()!r} collides with a reserved path")
        return rel.as_posix()

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": self.config.author_name,
            "GIT_AUTHOR_EMAIL": self.config.author_email,
            "GIT_COMMITTER_NAME": self.config.author_name,
            "GIT_COMMITTER_EMAIL": self.config.author_email,
            "GIT_TERMINAL_PROMPT": "0",
            # No system config; works with readOnlyRootFilesystem and an arbitrary HOME.
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        cmd = [
            "git",
            "-c", "core.hooksPath=/dev/null",
            "-c", "commit.gpgsign=false",
            "-c", "core.quotepath=false",
            # The repository lives on a volume shared with the runtime container (other uid).
            "-c", "safe.directory=*",
            "-C", str(self.repo),
            *args,
        ]  # fmt: skip
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
        return proc

    def _ensure_repo(self) -> None:
        self.repo.mkdir(parents=True, exist_ok=True)
        if not (self.repo / ".git").exists():
            self._git("init", "-q")
            self._git("symbolic-ref", "HEAD", "refs/heads/main")
        with self._locked():
            self._record_external_change()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with self._lock:
            lock_path = self.repo / ".git" / LOCK_NAME
            with open(lock_path, "a+") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    # ---------------------------------------------------------------- helpers

    def _read(self) -> bytes | None:
        if self.path.is_symlink():
            raise PersonaError("unsafe_path", f"{self.rel} is a symlink; refusing to follow it")
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def _head(self) -> str | None:
        proc = self._git("rev-parse", "--short", "HEAD", check=False)
        return proc.stdout.strip() if proc.returncode == 0 else None

    def _last_commit_for_persona(self) -> str | None:
        proc = self._git("log", "-1", "--format=%h", "--", self.rel, check=False)
        out = proc.stdout.strip()
        return out or None

    def _persona_dirty(self) -> bool:
        proc = self._git("status", "--porcelain", "--untracked-files=all", "--", self.rel)
        return bool(proc.stdout.strip())

    def _record_external_change(self) -> str | None:
        """Commit out-of-band changes to the persona file so the history stays complete.

        Must be called with the lock held. Returns the commit sha or None.
        """
        data = self._read()  # refuses a symlinked persona file before anything is committed
        if not self._persona_dirty():
            return None
        self._git("add", "-A", "--", self.rel)
        msg = "persona: 记录外部改动（非 edit_my_persona）"
        self._git("commit", "-q", "-m", msg, "-m", f"version: {content_version(data)}")
        return self._head()

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink()

    @staticmethod
    def _diff_stat(old: bytes | None, new: bytes) -> tuple[int, int]:
        import difflib

        old_lines = (old or b"").decode("utf-8", "replace").splitlines()
        new_lines = new.decode("utf-8", "replace").splitlines()
        added = removed = 0
        for line in difflib.unified_diff(old_lines, new_lines, lineterm="", n=0):
            if line.startswith("+++") or line.startswith("---"):
                continue
            if line.startswith("+"):
                added += 1
            elif line.startswith("-"):
                removed += 1
        return added, removed

    # -------------------------------------------------------------------- API

    def get(self) -> dict[str, Any]:
        with self._locked():
            self._record_external_change()
            data = self._read()
            return {
                "ok": True,
                "persona_file": self.rel,
                "exists": data is not None,
                "content": (data or b"").decode("utf-8", "replace"),
                "version": content_version(data),
                "commit": self._last_commit_for_persona(),
                "max_bytes": self.config.max_bytes,
            }

    def _validate_edit(self, new_persona: Any, reason: Any, base_version: Any) -> tuple[bytes, str, str]:
        if not isinstance(new_persona, str) or not new_persona.strip():
            raise PersonaError("empty_persona", "new_persona must be non-empty text")
        if "\x00" in new_persona:
            raise PersonaError("invalid_persona", "new_persona must not contain NUL characters")
        data = new_persona.encode("utf-8")
        if len(data) > self.config.max_bytes:
            raise PersonaError(
                "persona_too_large",
                f"new_persona is {len(data)} bytes; the limit is {self.config.max_bytes} bytes",
                size=len(data),
                max_bytes=self.config.max_bytes,
            )
        if not isinstance(reason, str) or not reason.strip():
            raise PersonaError("empty_reason", "reason must explain why the persona changes")
        reason = " ".join(reason.split())
        if len(reason) > MAX_REASON_CHARS:
            raise PersonaError("reason_too_long", f"reason must be at most {MAX_REASON_CHARS} characters")
        if not isinstance(base_version, str) or not base_version.strip():
            raise PersonaError("missing_base_version", "base_version is required; call get_my_persona first")
        return data, reason, base_version.strip()

    def edit(self, new_persona: str, reason: str, base_version: str) -> dict[str, Any]:
        data, reason, base = self._validate_edit(new_persona, reason, base_version)
        with self._locked():
            self._record_external_change()
            old = self._read()
            current = content_version(old)
            if base != current:
                raise PersonaError(
                    "version_conflict",
                    "the persona changed since you read it; re-read it with get_my_persona and retry",
                    current_version=current,
                    current_commit=self._last_commit_for_persona(),
                )
            new_version = content_version(data)
            if old == data:
                return {
                    "ok": True,
                    "changed": False,
                    "version": current,
                    "commit": self._last_commit_for_persona(),
                    "message": "new_persona is identical to the current persona; nothing committed",
                }
            return self._commit_edit(old, data, reason, current, new_version)

    def _commit_edit(self, old: bytes | None, data: bytes, reason: str, old_version: str, new_version: str) -> dict:
        now = self._clock()
        stamp = now.strftime("%Y%m%d-%H%M%S")
        snapshot_rel = f"{HISTORY_DIR}/{stamp}-{new_version}.md"
        snapshot = self.repo / snapshot_rel
        changelog = self.repo / CHANGELOG
        old_changelog = changelog.read_bytes() if changelog.exists() else None
        added, removed = self._diff_stat(old, data)

        entry = (
            f"\n## {now.strftime('%Y-%m-%d %H:%M:%S %z')} · {new_version}\n\n"
            f"- 原版本：{old_version}\n"
            f"- 原因：{reason}\n"
            f"- 改动：+{added} / -{removed} 行\n"
            f"- 快照：`{snapshot_rel}`\n"
        ).encode()

        try:
            self._atomic_write(self.path, data)
            self._atomic_write(snapshot, data)
            self._atomic_write(changelog, (old_changelog or CHANGELOG_HEADER.encode()) + entry)
            self._git("add", "--", self.rel, snapshot_rel, CHANGELOG)
            subject = reason if len(reason) <= 60 else reason[:59] + "…"
            self._git("commit", "-q", "-m", f"persona: {subject}", "-m", f"version: {old_version} -> {new_version}")
        except Exception:
            # Roll the working tree back so a failed commit leaves no half-applied edit.
            self._git("reset", "-q", "--", self.rel, snapshot_rel, CHANGELOG, check=False)
            if old is None:
                self.path.unlink(missing_ok=True)
            else:
                self._atomic_write(self.path, old)
            if old_changelog is None:
                changelog.unlink(missing_ok=True)
            else:
                self._atomic_write(changelog, old_changelog)
            snapshot.unlink(missing_ok=True)
            raise

        return {
            "ok": True,
            "changed": True,
            "previous_version": old_version,
            "version": new_version,
            "commit": self._head(),
            "snapshot": snapshot_rel,
            "lines_added": added,
            "lines_removed": removed,
            "changed_at": now.isoformat(timespec="seconds"),
        }

    def history(self, limit: int = 10) -> dict[str, Any]:
        limit = max(1, min(int(limit), 100))
        with self._locked():
            proc = self._git("log", f"-n{limit}", "--format=%h%x1f%aI%x1f%s", "--", self.rel, check=False)
        items = []
        for line in proc.stdout.splitlines():
            sha, when, subject = (line.split("\x1f") + ["", ""])[:3]
            items.append({"commit": sha, "time": when, "subject": subject})
        return {"ok": True, "persona_file": self.rel, "entries": items}
