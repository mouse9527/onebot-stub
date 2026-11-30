"""Replay one scenario against several targets in parallel, each recorded on its own."""

from __future__ import annotations

import asyncio
import itertools
import logging
from pathlib import Path

from .config import TargetConfig
from .faults import TimedFault
from .recorder import Recorder, new_run_id
from .scenario import Scenario
from .session import TargetSession
from .util import Clock

log = logging.getLogger(__name__)


class ReplayRunner:
    def __init__(
        self,
        scenario: Scenario,
        targets: list[TargetConfig],
        *,
        out_dir: str | Path | None = None,
        time_scale: float = 1.0,
        repeat: int = 1,
        wait_ready: float = 60.0,
        linger: float = 30.0,
    ) -> None:
        if repeat < 0:
            raise ValueError("repeat must be >= 0 (0 = forever)")
        self.scenario = scenario
        self.targets = targets
        self.out_dir = Path(out_dir) if out_dir is not None else None
        self.clock = Clock(time_scale)
        self.run_id = new_run_id()
        self.repeat = repeat
        self.wait_ready_s = wait_ready
        self.linger = linger
        self.sessions: dict[str, TargetSession] = {}
        self.recorders: dict[str, Recorder] = {}

    def recording_path(self, name: str) -> Path | None:
        return self.out_dir / f"{name}.jsonl" if self.out_dir is not None else None

    async def start(self) -> None:
        self.clock.start()
        for target in self.targets:
            recorder = Recorder(
                self.recording_path(target.name), target=target.name, wall=self.clock.wall, run=self.run_id
            )
            session = TargetSession(target, self.scenario, self.clock, recorder)
            self.recorders[target.name] = recorder
            self.sessions[target.name] = session
        for session in self.sessions.values():
            await session.start()

    async def wait_ready(self) -> list[str]:
        """Wait until every target has an event connection; returns names still not ready."""
        async def one(session: TargetSession) -> None:
            await session.ready.wait()

        pending = [asyncio.create_task(one(s)) for s in self.sessions.values()]
        if pending:
            _, not_done = await asyncio.wait(pending, timeout=self.wait_ready_s)
            for task in not_done:
                task.cancel()
        missing = [name for name, s in self.sessions.items() if not s.ready.is_set()]
        for name in missing:
            self.sessions[name].record("not_ready", waited=self.wait_ready_s)
        return missing

    async def _timed_fault(self, session: TargetSession, fault: TimedFault, round_start: float) -> None:
        await self.clock.sleep_until(round_start + self.clock.timeline(fault.at))
        if fault.kind == "disconnect":
            await session.disconnect_for(fault.duration, fault.label)
        elif fault.kind == "stop_heartbeat":
            session.stop_heartbeat_for(fault.duration, fault.label)

    async def replay_round(self, session: TargetSession, round_no: int) -> None:
        clock = self.clock
        session.begin_round(round_no)
        round_start = clock.now()
        fault_tasks = [
            asyncio.create_task(self._timed_fault(session, f, round_start))
            for f in self.scenario.timed_faults
            if f.applies_to(session.target.name)
        ]
        injected_at: dict[str, float] = {}
        prev_t = round_start
        try:
            for ev in self.scenario.events:
                if ev.at is not None:
                    target_t = round_start + clock.timeline(ev.at)
                elif ev.after is not None:
                    target_t = injected_at.get(ev.after, prev_t) + clock.timeline(ev.delay)
                elif ev.after_reply is not None:
                    ref_t = injected_at.get(ev.after_reply, prev_t)
                    chat = session.round_chats.get(ev.after_reply)
                    got = await session.wait_for_send(chat, ref_t, ev.reply_timeout)
                    if got is None:
                        session.record("reply_wait_timeout", round=round_no, id=ev.id, waited_for=ev.after_reply,
                                       timeout=ev.reply_timeout)
                        base = clock.now()
                    else:
                        base = got
                    target_t = base + clock.timeline(ev.delay)
                else:
                    target_t = prev_t + clock.timeline(ev.delay)
                await clock.sleep_until(target_t)
                await session.inject_event(ev)
                injected_at[ev.id] = clock.now()
                prev_t = injected_at[ev.id]
            if self.linger > 0:
                await asyncio.sleep(self.linger)
        finally:
            for task in fault_tasks:
                task.cancel()
            await asyncio.gather(*fault_tasks, return_exceptions=True)
            session.record("round_end", round=round_no)

    async def replay(self) -> None:
        rounds = itertools.count(1) if self.repeat == 0 else range(1, self.repeat + 1)
        for round_no in rounds:
            await asyncio.gather(*(self.replay_round(s, round_no) for s in self.sessions.values()))

    async def stop(self) -> None:
        for session in self.sessions.values():
            try:
                await session.stop()
            except Exception:  # noqa: BLE001 - best effort shutdown
                log.exception("stopping %s failed", session.target.name)
        for recorder in self.recorders.values():
            recorder.close()

    async def run(self) -> dict[str, list[dict]]:
        await self.start()
        try:
            await self.wait_ready()
            await self.replay()
        finally:
            await self.stop()
        return {name: r.records for name, r in self.recorders.items()}
