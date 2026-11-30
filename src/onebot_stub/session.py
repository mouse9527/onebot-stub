"""One target session: the connection(s) to one runtime, its world, faults and recording."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from . import protocol
from .config import TargetConfig
from .faults import FaultDecision, FaultState
from .recorder import Recorder, clip_frame
from .scenario import EventSpec, Scenario
from .transport import ForwardServer, Link, ReverseClient
from .util import Clock
from .world import StoredMessage, World

log = logging.getLogger(__name__)

_RECORDED_HEADERS = ("User-Agent", "X-Self-ID", "X-Client-Role", "Origin")


class TargetSession:
    def __init__(self, target: TargetConfig, scenario: Scenario, clock: Clock, recorder: Recorder) -> None:
        self.target = target
        self.scenario = scenario
        self.clock = clock
        self.recorder = recorder
        self.world = World(
            spec=scenario.world,
            self_id=scenario.self_id,
            nickname=scenario.nickname,
            message_format=scenario.message_format,
            now=self.event_time,
        )
        self.faults = FaultState(scenario.action_faults, target.name)
        self.links: list[Link] = []
        self.ready = asyncio.Event()
        self.blocked_until = 0.0
        self.heartbeat_paused_until = 0.0
        self.heartbeats_sent = 0
        self.actions_received = 0
        self.round = 0
        self.round_messages: dict[str, int] = {}
        self.round_frames: dict[str, dict] = {}
        self.round_chats: dict[str, tuple[str, int] | None] = {}
        self._sends: dict[tuple[str, int], list[float]] = {}
        self._send_cond = asyncio.Condition()
        self._tasks: set[asyncio.Task] = set()
        self._server: ForwardServer | None = None
        self._client: ReverseClient | None = None

    # ------------------------------------------------------------------ lifecycle

    def record(self, rtype: str, **fields: Any) -> dict:
        return self.recorder.write(rtype, self.clock.now(), **fields)

    def event_time(self) -> int:
        if self.scenario.base_time is not None:
            return int(self.scenario.base_time + self.clock.now() / self.clock.scale)
        return int(self.clock.wall())

    def _spawn(self, coro: Any, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def start(self) -> None:
        t = self.target
        self.record(
            "session_start",
            scenario=self.scenario.name,
            role=t.role,
            url=t.url,
            listen=f"{t.listen_host}:{t.listen_port}" if t.role == "forward" else None,
            self_id=self.scenario.self_id,
            message_format=self.scenario.message_format,
            time_scale=self.clock.scale,
            notes=t.notes,
        )
        if t.role == "forward":
            self._server = ForwardServer(self, t.listen_host, t.listen_port or 0)
            await self._server.start()
        else:
            if t.http_listen_port is not None:
                self._server = ForwardServer(self, t.http_listen_host, t.http_listen_port, enable_ws=False)
                await self._server.start()
            self._client = ReverseClient(self)
            await self._client.start()
        if self.scenario.heartbeat_interval > 0:
            self._spawn(self._heartbeat_loop(), f"heartbeat-{t.name}")

    async def stop(self) -> None:
        if self._client is not None:
            await self._client.stop()
            self._client = None
        for link in list(self.links):
            await link.close(code=1001)
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._server is not None:
            await self._server.stop()
            self._server = None
        self.record(
            "session_end",
            actions_received=self.actions_received,
            heartbeats_sent=self.heartbeats_sent,
        )

    @property
    def listen_port(self) -> int | None:
        return self._server.port if self._server is not None else None

    def status(self) -> dict:
        return {
            "role": self.target.role,
            "connected": any(not link.closed for link in self.links),
            "links": [link.kind for link in self.links if not link.closed],
            "blocked": self.blocked(),
            "actions_received": self.actions_received,
            "round": self.round,
        }

    # ------------------------------------------------------------------ connections

    def blocked_remaining(self) -> float:
        return max(0.0, self.blocked_until - self.clock.now())

    def blocked(self) -> bool:
        return self.blocked_remaining() > 0

    def event_links(self) -> list[Link]:
        return [link for link in self.links if link.events and not link.closed]

    async def attach(self, link: Link, headers: dict[str, str] | None = None) -> None:
        self.links.append(link)
        seen = {}
        for key in _RECORDED_HEADERS:
            if headers and key in headers:
                seen[key] = headers[key]
        self.record("connect", link=link.id, kind=link.kind, peer=link.peer, headers=seen or None)
        if link.events:
            self.ready.set()
            if self.scenario.send_lifecycle:
                self._spawn(self._send_lifecycle(link), f"lifecycle-{self.target.name}-{link.id}")

    async def detach(self, link: Link) -> None:
        if link in self.links:
            self.links.remove(link)
            self.record("disconnect", link=link.id, kind=link.kind)
        if not self.event_links():
            self.ready.clear()

    async def _send_lifecycle(self, link: Link) -> None:
        await self.clock.sleep(self.scenario.lifecycle_delay)
        frame = protocol.lifecycle_event(self_id=self.scenario.self_id, time=self.event_time())
        await link.send_json(frame)

    async def _heartbeat_loop(self) -> None:
        interval = self.scenario.heartbeat_interval
        while True:
            await self.clock.sleep(interval)
            if self.clock.now() < self.heartbeat_paused_until or self.blocked():
                continue
            frame = protocol.heartbeat_event(
                self_id=self.scenario.self_id, time=self.event_time(), interval_ms=int(interval * 1000)
            )
            text = json.dumps(frame)
            for link in self.event_links():
                if await link.send_text(text):
                    self.heartbeats_sent += 1

    async def disconnect_for(self, duration: float, label: str) -> None:
        """Close every connection; refuse / stop reconnecting for ``duration`` timeline seconds."""
        self.blocked_until = self.clock.now() + self.clock.timeline(duration)
        self.record("fault", fault=label, kind="disconnect", duration=duration, links=[link.id for link in self.links])
        for link in list(self.links):
            await link.close(code=1001)

    def stop_heartbeat_for(self, duration: float, label: str) -> None:
        self.heartbeat_paused_until = self.clock.now() + self.clock.timeline(duration)
        self.record("fault", fault=label, kind="stop_heartbeat", duration=duration)

    # ------------------------------------------------------------------ actions

    async def _note_send(self, action: str, params: Any, t: float) -> None:
        if action not in protocol.SEND_ACTIONS:
            return
        chat = protocol.chat_of_send(action, params if isinstance(params, dict) else {})
        if chat is None:
            return
        async with self._send_cond:
            self._sends.setdefault(chat, []).append(t)
            self._send_cond.notify_all()

    async def wait_for_send(self, chat: tuple[str, int] | None, since: float, timeout: float) -> float | None:
        """Wait (real seconds) for a ``send_*`` into ``chat`` at or after ``since``."""
        if chat is None:
            return None

        def first() -> float | None:
            for t in self._sends.get(chat, []):
                if t >= since:
                    return t
            return None

        async with self._send_cond:
            try:
                await asyncio.wait_for(self._send_cond.wait_for(lambda: first() is not None), timeout)
            except asyncio.TimeoutError:
                return None
            return first()

    def _respond(self, action: str, params: Any, decision: FaultDecision | None) -> dict:
        if decision is not None and decision.retcode is not None:
            return protocol.failed(decision.retcode, decision.message or "injected failure")
        resp = self.world.handle(action, params)
        if decision is not None and decision.status_async and resp.get("status") == "ok":
            return protocol.async_ok()
        return resp

    def _record_action(
        self, *, seq: int, link: Link | None, t_recv: float, frame: dict, resp: dict | None,
        decision: FaultDecision | None, sent: bool | None,
    ) -> None:
        """One ``action`` record per received action.

        ``sent=None`` means the answer is deferred (``delay`` fault): the action is
        recorded on receipt so a cancelled / interrupted delay can never lose it, and
        the delivery outcome follows as an ``action_result`` record with the same ``seq``.
        """
        data = resp.get("data") if isinstance(resp, dict) else None
        deferred = sent is None
        self.record(
            "action",
            seq=seq,
            t_recv=round(t_recv, 4),
            round=self.round,
            link=link.id if link else None,
            transport=link.kind if link else "http",
            action=frame.get("action"),
            params=clip_frame(frame.get("params")),
            echo=frame.get("echo"),
            response=clip_frame(resp),
            message_id=data.get("message_id") if isinstance(data, dict) else None,
            latency_ms=round((self.clock.now() - t_recv) * 1000, 1) if resp is not None and not deferred else None,
            fault=decision.label if decision else None,
            sent=sent,
            deferred=deferred or None,
        )

    def _record_result(self, *, seq: int, frame: dict, t_recv: float, sent: bool, cancelled: bool = False) -> None:
        self.record(
            "action_result",
            seq=seq,
            action=frame.get("action"),
            echo=frame.get("echo"),
            sent=sent,
            cancelled=cancelled or None,
            latency_ms=round((self.clock.now() - t_recv) * 1000, 1),
        )

    async def handle_text(self, link: Link, text: str) -> None:
        t_recv = self.clock.now()
        try:
            frame = json.loads(text)
        except ValueError:
            self.record("bad_frame", link=link.id, size=len(text), head=text[:200])
            return
        if not isinstance(frame, dict) or "action" not in frame:
            self.record("unexpected_frame", link=link.id, frame=clip_frame(frame))
            return
        self.actions_received += 1
        seq = self.actions_received
        action = str(frame.get("action"))
        params = frame.get("params") or {}
        decision = self.faults.decide(action)
        await self._note_send(action, params, t_recv)

        if decision is not None and (decision.close or decision.drop):
            self._record_action(seq=seq, link=link, t_recv=t_recv, frame=frame, resp=None, decision=decision,
                                sent=False)
            if decision.close:
                await link.close(code=1011)
            return

        resp = self._respond(action, params, decision)
        if "echo" in frame:
            resp["echo"] = frame["echo"]

        if decision is not None and decision.delay > 0:
            # record now: the delay may be cut short by stop() / shutdown
            self._record_action(seq=seq, link=link, t_recv=t_recv, frame=frame, resp=resp, decision=decision,
                                sent=None)

            async def delayed() -> None:
                try:
                    await self.clock.sleep(decision.delay)
                except asyncio.CancelledError:
                    self._record_result(seq=seq, frame=frame, t_recv=t_recv, sent=False, cancelled=True)
                    raise
                sent = await link.send_json(resp)
                self._record_result(seq=seq, frame=frame, t_recv=t_recv, sent=sent)

            self._spawn(delayed(), f"delayed-{self.target.name}")
            return
        sent = await link.send_json(resp)
        self._record_action(seq=seq, link=link, t_recv=t_recv, frame=frame, resp=resp, decision=decision, sent=sent)

    async def handle_http(self, action: str, params: dict) -> dict | None:
        """HTTP API call (``POST /{action}``). ``None`` means: no answer (drop / close faults)."""
        t_recv = self.clock.now()
        frame = {"action": action, "params": params}
        self.actions_received += 1
        seq = self.actions_received
        decision = self.faults.decide(action)
        await self._note_send(action, params, t_recv)
        if decision is not None and (decision.close or decision.drop):
            self._record_action(seq=seq, link=None, t_recv=t_recv, frame=frame, resp=None, decision=decision,
                                sent=False)
            return None
        resp = self._respond(action, params, decision)
        if decision is not None and decision.delay > 0:
            self._record_action(seq=seq, link=None, t_recv=t_recv, frame=frame, resp=resp, decision=decision,
                                sent=None)
            try:
                await self.clock.sleep(decision.delay)
            except asyncio.CancelledError:
                self._record_result(seq=seq, frame=frame, t_recv=t_recv, sent=False, cancelled=True)
                raise
            self._record_result(seq=seq, frame=frame, t_recv=t_recv, sent=True)
            return resp
        self._record_action(seq=seq, link=None, t_recv=t_recv, frame=frame, resp=resp, decision=decision, sent=True)
        return resp

    # ------------------------------------------------------------------ events

    def begin_round(self, round_no: int) -> None:
        self.round = round_no
        self.round_messages = {}
        self.round_frames = {}
        self.round_chats = {}
        self.record("round_start", round=round_no)

    def build_frame(self, ev: EventSpec) -> tuple[dict, int | None]:
        """Build the OneBot frame for an event. Returns (frame, message_id or None)."""
        sc = self.scenario
        world = self.world
        now = self.event_time()
        spec = sc.world
        if ev.kind in ("private_message", "group_message"):
            segments = []
            for seg in ev.segments:
                if "ref" in seg:
                    mid = self.round_messages.get(seg["ref"])
                    segments.append(protocol.reply_segment(mid if mid is not None else 0))
                else:
                    segments.append({"type": seg["type"], "data": dict(seg["data"])})
            mid = world.next_message_id()
            if ev.kind == "private_message":
                frame = protocol.private_message_event(
                    self_id=sc.self_id, time=now, message_id=mid, user_id=ev.user_id, segments=segments,
                    fmt=sc.message_format, nickname=spec.nickname(ev.user_id),
                )
            else:
                group = spec.groups.get(ev.group_id)
                member = group.members.get(ev.user_id) if group else None
                frame = protocol.group_message_event(
                    self_id=sc.self_id, time=now, message_id=mid, group_id=ev.group_id, user_id=ev.user_id,
                    segments=segments, fmt=sc.message_format,
                    nickname=member.nickname if member else spec.nickname(ev.user_id),
                    card=member.card if member else "", role=member.role if member else "member",
                )
            world.store(
                StoredMessage(
                    message_id=mid,
                    message_type="private" if ev.kind == "private_message" else "group",
                    user_id=ev.user_id,
                    group_id=ev.group_id if ev.kind == "group_message" else None,
                    segments=segments,
                    time=now,
                    origin="event",
                    event_id=ev.id,
                )
            )
            return frame, mid
        if ev.kind == "poke":
            return protocol.poke_event(
                self_id=sc.self_id, time=now, user_id=ev.user_id, target_id=ev.target_id, group_id=ev.group_id
            ), None
        if ev.kind == "recall":
            ref = sc.event(ev.ref)
            mid = self.round_messages.get(ev.ref, 0)
            if ref.kind == "group_message":
                return protocol.group_recall_event(
                    self_id=sc.self_id, time=now, group_id=ref.group_id, user_id=ref.user_id,
                    operator_id=ev.operator_id or ref.user_id, message_id=mid,
                ), None
            return protocol.friend_recall_event(self_id=sc.self_id, time=now, user_id=ref.user_id, message_id=mid), None
        if ev.kind in ("group_increase", "group_decrease"):
            return protocol.group_member_event(
                self_id=sc.self_id, time=now, increase=ev.kind == "group_increase", group_id=ev.group_id,
                user_id=ev.user_id, operator_id=ev.operator_id or ev.user_id, sub_type=ev.sub_type,
            ), None
        if ev.kind == "friend_request":
            payload = ev.payload or {}
            return protocol.friend_request_event(
                self_id=sc.self_id, time=now, user_id=ev.user_id, comment=payload.get("comment", ""),
                flag=payload.get("flag", ev.id),
            ), None
        if ev.kind == "group_request":
            payload = ev.payload or {}
            return protocol.group_request_event(
                self_id=sc.self_id, time=now, group_id=ev.group_id, user_id=ev.user_id,
                comment=payload.get("comment", ""), flag=payload.get("flag", ev.id), sub_type=ev.sub_type or "add",
            ), None
        if ev.kind == "repeat":
            frame = self.round_frames.get(ev.ref)
            if frame is None:
                raise RuntimeError(f"repeat of {ev.ref!r} before it was injected")
            return dict(frame), None
        if ev.kind == "raw":
            frame = {"time": now, "self_id": sc.self_id}
            frame.update(ev.payload or {})
            if ev.pad_bytes:
                frame["_pad"] = "x" * ev.pad_bytes
            return frame, None
        raise ValueError(f"unknown event kind {ev.kind!r}")

    async def inject_event(self, ev: EventSpec) -> bool:
        frame, mid = self.build_frame(ev)
        if mid is not None:
            self.round_messages[ev.id] = mid
        self.round_frames[ev.id] = frame
        chat = protocol.chat_of_event(frame)
        if ev.kind == "repeat" and ev.ref in self.round_chats:
            chat = self.round_chats[ev.ref]
        self.round_chats[ev.id] = chat
        links = self.event_links()
        common = {
            "round": self.round,
            "id": ev.id,
            "kind": ev.kind,
            "chat": list(chat) if chat else None,
            "message_id": mid,
            "should_reply": ev.should_reply,
            "text": protocol.plain_text(ev.segments) if ev.segments else None,
            "note": ev.note or None,
        }
        if not links or self.blocked():
            self.record("event_dropped", reason="blocked" if self.blocked() else "no_connection", **common)
            return False
        text = json.dumps(frame, ensure_ascii=False)
        delivered = 0
        for link in links:
            if await link.send_text(text):
                delivered += 1
        if delivered == 0:
            self.record("event_dropped", reason="send_failed", **common)
            return False
        self.record("event", delivered=delivered, frame=clip_frame(frame), **common)
        return True
