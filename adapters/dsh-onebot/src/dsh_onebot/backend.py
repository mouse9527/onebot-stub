"""dsh side: one `dsh --profile sdk` subprocess driven through the official Python SDK.

The SDK is synchronous and thread-safe for overlapping runs (each run subscribes to its own
Session's notifications), so every call is pushed to a worker thread.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .config import Settings

log = logging.getLogger("dsh_onebot.backend")


@dataclass
class RunOutcome:
    session_id: str
    final_response: str
    finish_reason: str | None


class Backend(Protocol):
    ready: bool

    async def start(self) -> None: ...

    async def run(self, session_id: str, text: str) -> RunOutcome: ...

    async def close(self) -> None: ...


class DshBackend:
    """Owns the dsh runtime process; restarts it once when the transport dies mid-run."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.ready = False
        self._harness: Any = None
        self._sessions: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._patch_path: Path | None = None

    # ------------------------------------------------------------------ lifecycle

    def _env(self) -> dict[str, str]:
        env = {
            # Telemetry off and no implicit authoring-runtime selection.
            "DSH_TELEMETRY_DISABLED": os.environ.get("DSH_TELEMETRY_DISABLED") or "1",
            "DSH_PRIMARY_RUNTIME": os.environ.get("DSH_PRIMARY_RUNTIME", ""),
        }
        return env

    def _start_sync(self) -> None:
        from deepseek_harness import DeepSeekHarness, DeepSeekHarnessConfig

        s = self.settings
        Path(s.dsh_home).mkdir(parents=True, exist_ok=True)
        Path(s.workspace).mkdir(parents=True, exist_ok=True)
        self._patch_path = s.write_patch()
        patches = (str(self._patch_path), *s.extra_patches)
        config = DeepSeekHarnessConfig(
            provider=s.provider,
            model=s.model,
            max_tokens=s.max_tokens,
            cwd=s.workspace,
            runtime_cwd=s.workspace,
            dsh_bin=s.dsh_bin,
            profile=s.profile,
            patches=patches,
            dsh_home=s.dsh_home,
            env=self._env(),
            initialize_timeout_seconds=s.initialize_timeout,
            shutdown_timeout_seconds=5.0,
        )
        harness = DeepSeekHarness(config)
        harness.start()
        with self._lock:
            self._harness = harness
            self._sessions.clear()
        log.info("dsh runtime ready (profile=%s provider=%s model=%s patches=%s)", s.profile, s.provider, s.model, patches)

    async def start(self) -> None:
        await asyncio.to_thread(self._start_sync)
        self.ready = True

    def _close_sync(self) -> None:
        with self._lock:
            harness, self._harness = self._harness, None
            self._sessions.clear()
        if harness is not None:
            try:
                harness.close()
            except Exception:  # best effort
                log.exception("closing dsh runtime failed")

    async def close(self) -> None:
        self.ready = False
        await asyncio.to_thread(self._close_sync)

    # ------------------------------------------------------------------ runs

    def _session(self, session_id: str) -> Any:
        from deepseek_harness.errors import JsonRpcError

        with self._lock:
            harness = self._harness
            session = self._sessions.get(session_id)
        if harness is None:
            raise RuntimeError("dsh runtime is not running")
        if session is not None:
            return session
        # First use in this runtime process: restore persisted history if any (after a Pod
        # restart), otherwise open a fresh Session with this id.
        try:
            session = harness.resume_session(session_id)
            log.info("resumed session %s", session_id)
        except JsonRpcError as exc:
            log.info("new session %s (resume refused: %s)", session_id, exc)
            session = harness.start_session(session_id)
        with self._lock:
            self._sessions[session_id] = session
        return session

    def _run_sync(self, session_id: str, text: str) -> RunOutcome:
        from deepseek_harness.errors import TransportClosedError

        try:
            result = self._session(session_id).run(text)
        except TransportClosedError:
            log.warning("dsh runtime transport closed during run on %s; restarting runtime once", session_id)
            self.ready = False
            self._close_sync()
            self._start_sync()
            self.ready = True
            result = self._session(session_id).run(text)
        return RunOutcome(session_id=session_id, final_response=result.final_response or "", finish_reason=result.finish_reason)

    async def run(self, session_id: str, text: str) -> RunOutcome:
        return await asyncio.wait_for(asyncio.to_thread(self._run_sync, session_id, text), self.settings.run_timeout)
