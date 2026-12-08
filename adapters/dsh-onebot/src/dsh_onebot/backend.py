"""dsh side: one `dsh --profile sdk` subprocess driven through the official Python SDK.

The SDK is synchronous and thread-safe for overlapping runs (each run subscribes to its own
Session's notifications), so every call is pushed to a worker thread.

A worker thread cannot be cancelled, and SDK 0.2.2rc2 exposes no per-Session interrupt. So when
a run exceeds ``DSH_RUN_TIMEOUT`` the backend aborts it the only reliable way there is: it
restarts the runtime process (closing the transport fails every pending SDK wait, so the worker
returns promptly), and ``run`` raises only after that worker has really finished. Its late result
is discarded, and the next turn on the same Session cannot overlap it. Runs of other Sessions that
were in flight on the killed runtime are retried once on the new runtime, as for any transport loss.

Besides runs, every runtime process gets one unfiltered notification subscription (registered
before the process starts, so reminders that fire right after initialization are not missed). A
pump thread hands each notification to the registered listeners; the bridge uses it to deliver
the replies of turns it did not start (see activity.py).
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable
from typing import Any, Protocol

from .activity import bridge_reply
from .config import Settings

log = logging.getLogger("dsh_onebot.backend")


@dataclass
class RunOutcome:
    session_id: str
    final_response: str  # her last text in the bridge's turn (the draft of a silence)
    finish_reason: str | None
    #: What to send, in order; empty = she stayed silent. ``None``: derive it from ``final_response``.
    replies: tuple[str, ...] | None = None
    #: Her completed step answers in the bridge's turn (no last-text fallback): what still gets sent when
    #: the run ended with ``finish=error`` (see activity.py). ``None``/empty: nothing completed.
    answered: tuple[str, ...] | None = None


class RunAborted(Exception):
    """A run was abandoned by its own deadline; its result, if any, is discarded."""


@dataclass
class _RunState:
    cancel: threading.Event = field(default_factory=threading.Event)
    generation: int = 0  # runtime generation the current attempt runs on


#: Called from a pump thread with (method, payload) of every runtime notification, and with
#: ("runtime.restarted", {"generation": n}) when a new runtime process took over.
NotificationListener = Callable[[str, dict], None]


class Backend(Protocol):
    ready: bool

    def add_listener(self, listener: NotificationListener) -> None: ...

    async def start(self) -> None: ...

    async def run(self, session_id: str, text: str) -> RunOutcome: ...

    async def close(self) -> None: ...


class DshBackend:
    """Owns the dsh runtime process; restarts it when the transport dies or a run times out."""

    #: Seconds to wait for an aborted run's worker thread after its runtime was restarted.
    abort_grace: float = 10.0

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.ready = False
        self._harness: Any = None
        self._generation = 0
        self._closed = False
        self._sessions: dict[str, Any] = {}
        self._lock = threading.Lock()  # guards _harness / _generation / _sessions
        self._restart_lock = threading.Lock()  # serializes start / close / restart
        self._inflight: dict[str, asyncio.Future] = {}  # session id -> worker of its latest run
        self._stuck: set[str] = set()  # sessions whose aborted worker outlived abort_grace
        self._patch_path: Path | None = None
        self._listeners: list[NotificationListener] = []
        self._subscription: Any = None

    def add_listener(self, listener: NotificationListener) -> None:
        self._listeners.append(listener)

    def _emit(self, method: str, payload: dict) -> None:
        for listener in list(self._listeners):
            try:
                listener(method, payload)
            except Exception:
                log.exception("notification listener failed for %s", method)

    def _pump(self, subscription: Any, generation: int, stop: threading.Event) -> None:
        """Forward one runtime's notifications until its transport closes (or it never started)."""
        while not stop.is_set():
            try:
                notification = subscription.next(timeout_seconds=1.0)
            except TimeoutError:
                continue
            except BaseException as exc:  # TransportClosedError when the runtime goes away
                log.info("notification pump of runtime generation %d stopped: %s", generation, type(exc).__name__)
                return
            self._emit(notification.method, notification.payload if isinstance(notification.payload, dict) else {})

    # ------------------------------------------------------------------ lifecycle

    def _env(self) -> dict[str, str]:
        env = {
            # Telemetry off and no implicit authoring-runtime selection.
            "DSH_TELEMETRY_DISABLED": os.environ.get("DSH_TELEMETRY_DISABLED") or "1",
            "DSH_PRIMARY_RUNTIME": os.environ.get("DSH_PRIMARY_RUNTIME", ""),
        }
        return env

    def _start_sync(self) -> None:
        """Start a new runtime process. Callers hold ``_restart_lock``."""
        from deepseek_harness import DeepSeekHarness, DeepSeekHarnessConfig

        s = self.settings
        Path(s.dsh_home).mkdir(parents=True, exist_ok=True)
        Path(s.workspace).mkdir(parents=True, exist_ok=True)
        self._patch_path = s.write_patch()
        patches = (str(self._patch_path), *s.active_patches())
        if s.shadow and s.extra_patches:
            log.warning("shadow mode: DSH_PATCHES not loaded (%s); her tools stay read-only, extra patches: %s",
                        ",".join(s.extra_patches), ",".join(s.shadow_patches) or "none")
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
        # Subscribe before the process starts: due reminders run right after initialization. The
        # new generation is announced before its pump can deliver anything, so listeners that reset
        # per-runtime state never drop events of the new runtime.
        subscription = harness.client.subscribe_notifications()
        with self._lock:
            generation = self._generation + 1
        self._emit("runtime.restarted", {"generation": generation})
        stop = threading.Event()
        threading.Thread(target=self._pump, args=(subscription, generation, stop), name=f"dsh-notify-{generation}",
                         daemon=True).start()
        try:
            harness.start()
        except BaseException:
            stop.set()
            subscription.close()
            try:
                harness.close()
            except Exception:  # best effort
                log.exception("closing a dsh runtime that failed to start")
            raise
        with self._lock:
            self._harness = harness
            self._subscription = subscription
            self._generation = generation
            self._sessions.clear()
        log.info("dsh runtime ready (generation=%d profile=%s provider=%s model=%s patches=%s)",
                 generation, s.profile, s.provider, s.model, patches)

    def _close_runtime_sync(self) -> None:
        """Close the current runtime process. Callers hold ``_restart_lock``."""
        with self._lock:
            harness, self._harness = self._harness, None
            subscription, self._subscription = self._subscription, None
            self._sessions.clear()
        if harness is not None:
            try:
                harness.close()
            except Exception:  # best effort
                log.exception("closing dsh runtime failed")
        if subscription is not None:
            subscription.close()

    def _restart_sync(self, expected_generation: int, reason: str) -> bool:
        """Replace the runtime unless someone already replaced generation ``expected_generation``."""
        with self._restart_lock:
            with self._lock:
                if self._closed or self._generation != expected_generation:
                    return False
            log.warning("restarting dsh runtime generation %d: %s", expected_generation, reason)
            self.ready = False
            self._close_runtime_sync()
            self._start_sync()
            self.ready = True
            return True

    async def start(self) -> None:
        def start() -> None:
            with self._restart_lock:
                with self._lock:
                    self._closed = False
                if self._harness is None:
                    self._start_sync()

        await asyncio.to_thread(start)
        self.ready = True

    def _close_sync(self) -> None:
        with self._restart_lock:
            with self._lock:
                self._closed = True
            self._close_runtime_sync()

    async def close(self) -> None:
        self.ready = False
        await asyncio.to_thread(self._close_sync)

    # ------------------------------------------------------------------ runs

    def _session(self, session_id: str, state: _RunState) -> Any:
        from deepseek_harness.errors import JsonRpcError

        with self._lock:
            harness = self._harness
            generation = state.generation = self._generation
            session = self._sessions.get(session_id)
        if harness is None:
            raise RuntimeError("dsh runtime is not running")
        if session is not None:
            return session
        # First use in this runtime process: restore persisted history if any (after a Pod
        # restart or a runtime restart), otherwise open a fresh Session with this id.
        try:
            session = harness.resume_session(session_id)
            log.info("resumed session %s", session_id)
        except JsonRpcError as exc:
            log.info("new session %s (resume refused: %s)", session_id, exc)
            session = harness.start_session(session_id)
        with self._lock:
            if self._generation == generation:  # do not cache a Session of a replaced runtime
                self._sessions[session_id] = session
        return session

    def _run_sync(self, session_id: str, text: str, state: _RunState) -> RunOutcome:
        from deepseek_harness.errors import TransportClosedError

        attempts = 2
        for attempt in range(1, attempts + 1):
            if state.cancel.is_set():
                raise RunAborted(session_id)
            with self._lock:
                down, generation = self._harness is None and not self._closed, self._generation
            if down:  # an earlier restart failed to start a new runtime: try again for this turn
                self._restart_sync(generation, "runtime is down")
            try:
                result = self._session(session_id, state).run(text)
                break
            except TransportClosedError:
                if state.cancel.is_set():
                    raise RunAborted(session_id) from None
                if attempt == attempts:
                    raise
                log.warning("dsh runtime transport closed during run on %s; retrying on a fresh runtime", session_id)
                self._restart_sync(state.generation, f"transport closed during run on {session_id}")
        if state.cancel.is_set():
            raise RunAborted(session_id)  # finished after its deadline: the bridge has moved on
        reply = bridge_reply(list(getattr(result, "events", None) or []), result.final_response or "")
        return RunOutcome(session_id=session_id, final_response=reply.last, finish_reason=result.finish_reason,
                          replies=reply.replies, answered=reply.answered)

    def _abort_sync(self, session_id: str, state: _RunState) -> None:
        state.cancel.set()
        with self._lock:
            generation = state.generation
        self._restart_sync(generation, f"run on {session_id} exceeded {self.settings.run_timeout:.0f}s")

    async def run(self, session_id: str, text: str) -> RunOutcome:
        previous = self._inflight.get(session_id)
        if previous is not None and not previous.done():
            # Only reachable if an aborted worker outlived abort_grace: keep the Session serial.
            log.warning("%s: previous run is still finishing; waiting for it first", session_id)
            await asyncio.wait([previous])
        state = _RunState()
        worker = asyncio.ensure_future(asyncio.to_thread(self._run_sync, session_id, text, state))
        self._inflight[session_id] = worker
        worker.add_done_callback(lambda w: self._worker_done(session_id, w))
        try:
            return await asyncio.wait_for(asyncio.shield(worker), self.settings.run_timeout)
        except asyncio.TimeoutError:
            log.error("%s: run exceeded %.0fs; aborting it by restarting the dsh runtime",
                      session_id, self.settings.run_timeout)
            try:
                await asyncio.to_thread(self._abort_sync, session_id, state)
            except Exception:  # the old runtime is closed either way; the next turn starts a new one
                log.exception("%s: restarting the dsh runtime after the timeout failed", session_id)
            done, _ = await asyncio.wait([worker], timeout=self.abort_grace)
            if not done:
                self._stuck.add(session_id)
                self.ready = False
                log.error("%s: aborted run still running %.0fs after the runtime restart; the Session stays "
                          "blocked until it ends and the bridge reports not ready", session_id, self.abort_grace)
            raise

    def _worker_done(self, session_id: str, worker: asyncio.Future) -> None:
        if self._inflight.get(session_id) is worker:
            del self._inflight[session_id]
        if not worker.cancelled() and isinstance(worker.exception(), RunAborted):
            log.info("%s: aborted run finished; its result was discarded", session_id)
        if session_id in self._stuck:
            self._stuck.discard(session_id)
            if not self._stuck and self._harness is not None:
                self.ready = True
