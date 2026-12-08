"""Routing between OneBot events and dsh Sessions.

Policy:
- private messages and group messages that @ the bot each start one dsh turn on a per-chat
  Session (`qq-private-<user>` / `qq-group-<group>`), serialized per Session (a turn that exceeds
  ``DSH_RUN_TIMEOUT`` is dropped without a reply, and the backend returns only after that run has
  really stopped, so the next turn never overlaps it);
- un-@ group messages, by ``BRIDGE_GROUP_UNMENTIONED``:
  ``context`` — buffered and handed to the next addressed turn of that group as background;
  ``ignore`` — dropped;
  ``judge`` — batched per group (``BRIDGE_JUDGE_DEBOUNCE`` quiet seconds) and handed to her as one
  turn of their own, in which she decides herself whether to say something or answer ``[SILENT]``;
  when she is @-ed or poked while a batch is pending, the batch still gets its own turn first;
- a poke aimed at the bot counts as being addressed;
- a reply of ``[SILENT]`` (or an empty reply) sends nothing; a turn can answer more than once (input
  that arrives while it runs, such as a subagent's message and its "finished" notice, is spliced into
  its next step): every non-silent answer of the turn is sent, in order, and a ``[SILENT]`` step never
  cancels an earlier answer of the same turn (see activity.py);
- the same OneBot event delivered twice (within ``BRIDGE_DEDUP_TTL``) is handled once;
- a send the OneBot side rejects (``status: failed``, e.g. retcode 1200) is retried
  ``BRIDGE_SEND_RETRIES`` times; a send without answer (timeout) is never resent;
- turns the bridge did not start — a scheduled reminder, a finished background subagent — are
  followed through the runtime's session events, and their reply is sent to the chat of their
  Session (see activity.py);
- an addressed turn (@, poke, private) whose model requests failed after dsh's own retries
  (``finish=error``) or whose run raised is run once more after ``BRIDGE_FAIL_RETRY_DELAY`` seconds;
  when that fails too (or the turn timed out) she answers ``BRIDGE_FALLBACK_TEXT``. Un-@ (judge) turns
  are not retried: silence is a valid answer there. A ``finish=error`` turn that had already completed
  answers before the failing step (e.g. the subagent summary, then the "finished" notice's request fails)
  sends those answers instead — no retry, no fallback, for every kind of turn;
- ``BRIDGE_SHADOW=1``: nothing is sent; every decision is recorded instead (see shadow.py);
- ``GET /metrics`` shows per-chat progress for "stuck while the probes are green" (see metrics.py).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from .activity import TurnTracker, Unsolicited
from .backend import Backend
from .config import Settings
from .metrics import Metrics
from .message import (
    ContextLine,
    build_group_prompt,
    build_judge_prompt,
    build_private_prompt,
    is_silent,
    mentions,
    parse_message,
    render_text,
    sender_name,
)
from .onebot import ActionError, Connection, OneBotServer
from .shadow import ShadowLog

log = logging.getLogger("dsh_onebot.bridge")

_SESSION_ID = re.compile(r"^qq-(group|private)-(\d+)$")

#: Upper bound on remembered event keys (deduplication).
DEDUP_MAX = 4096

#: Turn kinds where somebody is waiting for her answer (retried once on failure, then the fallback).
ADDRESSED = frozenset({"mention", "poke", "private"})

#: Appended to the prompt of the delayed retry (it still starts with ``[QQ ``, see activity.py).
RETRY_NOTE = "（上一条刚才没能回复出去，这是重试。）"


def _versions() -> dict[str, str]:
    from importlib import metadata

    out = {}
    for label, dist in (("version", "dsh-onebot"), ("sdk", "deepseek-harness-sdk"), ("runtime", "deepseek-harness-runtime-bin")):
        try:
            out[label] = metadata.version(dist)
        except metadata.PackageNotFoundError:
            out[label] = "unknown"
    return out


@dataclass
class Attempt:
    """What one run of a turn came to."""

    status: str  # ok | error (finish=error) | failed (the run raised) | timeout
    reply: str = ""  # her last text (the draft of a silence)
    finish: str | None = None
    #: What to send, in order; empty = she stayed silent (ok) or nothing completed (error). An ``error``
    #: attempt with replies is a turn that answered before a later step failed: those answers are sent.
    replies: tuple[str, ...] = ()


def _replies(last: str, replies: tuple[str, ...] | None) -> tuple[str, ...]:
    """``replies`` as given, or (backends / events without turn structure) derived from the last text."""
    if replies is not None:
        return tuple(r.strip() for r in replies if not is_silent(r))
    return () if is_silent(last) else (last.strip(),)


@dataclass(frozen=True)
class Chat:
    kind: str  # "group" | "private"
    id: int

    @property
    def session_id(self) -> str:
        return f"qq-{self.kind}-{self.id}"

    @classmethod
    def from_session_id(cls, session_id: str) -> Chat | None:
        m = _SESSION_ID.match(session_id)
        return cls(m.group(1), int(m.group(2))) if m else None


def event_key(event: dict) -> str:
    """Identity of one OneBot event delivery, used to drop redeliveries of the same event.

    Messages are identified by type, id, sender and time (a stub or NapCat restart can reuse
    message ids, but not with the same time); everything else by its whole frame.
    """
    if event.get("post_type") == "message" and event.get("message_id") is not None:
        parts = ("message", event.get("message_type"), event.get("group_id"), event.get("user_id"),
                 event.get("message_id"), event.get("time"))
        return json.dumps(parts, ensure_ascii=False, default=str)
    blob = json.dumps(event, ensure_ascii=False, sort_keys=True, default=str)
    return "frame:" + hashlib.sha256(blob.encode()).hexdigest()


class Bridge:
    def __init__(self, settings: Settings, backend: Backend) -> None:
        self.settings = settings
        self.backend = backend
        self.self_id: int | None = None
        self.nickname: str = ""
        self.metrics = Metrics(stall_after=settings.stall_after)
        self.shadow = ShadowLog(settings.shadow_log) if settings.shadow else None
        self.server = OneBotServer(
            path=settings.ws_path,
            token=settings.token,
            on_event=self.handle_event,
            on_connect=self.on_connect,
            ready=lambda: bool(backend.ready),
            metrics=self.metrics.render,
        )
        self.metrics.info = {**_versions(), "shadow": "1" if settings.shadow else "0",
                             "group_unmentioned": settings.group_unmentioned}
        self.metrics.gauges = {
            "dsh_ready": lambda: 1 if backend.ready else 0,
            "onebot_connected": lambda: 1 if self.server.connection is not None and not self.server.connection.closed else 0,
        }
        if settings.shadow:
            log.warning("SHADOW MODE: nothing is sent to any chat; decisions go to %s", settings.shadow_log or "(memory only)")
        self._buffers: dict[int, deque[ContextLine]] = {}
        self._judge_timers: dict[int, asyncio.TimerHandle] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._turns = TurnTracker()
        self.sent: list[dict] = []  # for tests / diagnostics
        self.duplicates = 0
        self.forwarded: list[Unsolicited] = []

    def attach_runtime_events(self, loop: asyncio.AbstractEventLoop) -> None:
        """Follow the runtime's session events (delivered on a backend thread) on ``loop``."""

        def listener(method: str, payload: dict) -> None:
            loop.call_soon_threadsafe(self.on_runtime_event, method, payload)

        self.backend.add_listener(listener)

    # ------------------------------------------------------------------ connection

    async def on_connect(self, conn: Connection) -> None:
        if conn.self_id and conn.self_id.isdigit():
            self.self_id = int(conn.self_id)
        try:
            info = await conn.call("get_login_info", timeout=15)
        except ActionError as exc:
            log.warning("get_login_info failed: %s (using X-Self-ID=%s)", exc, conn.self_id)
            return
        data = info.get("data") or {}
        if str(data.get("user_id", "")).isdigit():
            self.self_id = int(data["user_id"])
        self.nickname = str(data.get("nickname") or "")
        log.info("logged in as %s (%s)", self.nickname, self.self_id)

    # ------------------------------------------------------------------ events

    def _duplicate(self, event: dict) -> bool:
        if event.get("post_type") not in ("message", "notice"):
            return False
        now = time.monotonic()
        ttl = self.settings.dedup_ttl
        while self._seen:
            _key, seen_at = next(iter(self._seen.items()))
            if now - seen_at <= ttl and len(self._seen) < DEDUP_MAX:
                break
            self._seen.popitem(last=False)
        key = event_key(event)
        if key in self._seen:
            return True
        self._seen[key] = now
        return False

    def handle_event(self, event: dict, conn: Connection) -> None:
        if self._duplicate(event):
            self.duplicates += 1
            self.metrics.inc("duplicates_total")
            log.info("duplicate %s event dropped (message_id=%s)", event.get("post_type"), event.get("message_id"))
            return
        post_type = event.get("post_type")
        if post_type in ("message", "notice"):
            kind = event.get("message_type") or event.get("notice_type") or "?"
            self.metrics.inc("events_total", post_type=str(post_type), kind=str(kind))
        if post_type == "message":
            self._on_message(event, conn)
        elif post_type == "notice":
            self._on_notice(event, conn)
        # meta_event (heartbeat / lifecycle) and requests are ignored.

    def _group_allowed(self, group_id: int) -> bool:
        return self.settings.allowed_groups is None or group_id in self.settings.allowed_groups

    def _on_message(self, event: dict, conn: Connection) -> None:
        user_id = int(event.get("user_id") or 0)
        if self.self_id is not None and user_id == self.self_id:
            return  # our own message echoed back
        segments = parse_message(event.get("message"))
        text = render_text(segments, self.self_id)
        who = sender_name(event)
        message_id = event.get("message_id")
        if event.get("message_type") == "private":
            chat = Chat("private", user_id)
            n = self.metrics.received(chat.session_id)
            self._dispatch(chat, build_private_prompt(who, text), conn, quote=None, kind="private", inputs=(n,))
            return
        if event.get("message_type") != "group":
            return
        group_id = int(event.get("group_id") or 0)
        if not self._group_allowed(group_id):
            log.debug("group %s not allowed; ignoring", group_id)
            return
        chat = Chat("group", group_id)
        if not mentions(segments, self.self_id):
            mode = self.settings.group_unmentioned
            if mode == "ignore":
                log.info("group %s: ignored un-@ message %s", group_id, message_id)
                return
            buf = self._buffers.setdefault(group_id, deque(maxlen=max(self.settings.context_max, 1)))
            seq = self.metrics.received(chat.session_id) if mode == "judge" else None
            if len(buf) == buf.maxlen and buf[0].seq is not None:
                # the oldest buffered line falls out unseen: no turn will ever carry it
                self.metrics.handled(chat.session_id, (buf[0].seq,))
            buf.append(ContextLine(str(message_id), who, text, seq))
            if mode == "judge":
                self._arm_judge(group_id, conn)
            else:
                log.info("group %s: buffered un-@ message %s (no model call)", group_id, message_id)
            return
        context = self._take_context(group_id, conn)
        prompt = build_group_prompt(group_id, context, who, text)
        n = self.metrics.received(chat.session_id)
        self._dispatch(chat, prompt, conn, quote=message_id if self.settings.quote_in_group else None, kind="mention",
                       inputs=(n,))

    def _on_notice(self, event: dict, conn: Connection) -> None:
        notice_type = event.get("notice_type")
        if notice_type == "notify" and event.get("sub_type") == "poke":
            target = event.get("target_id")
            if self.self_id is None or str(target) != str(self.self_id):
                return
            who = f"{event.get('user_id')}"
            group_id = event.get("group_id")
            if group_id:
                gid = int(group_id)
                if not self._group_allowed(gid):
                    return
                prompt = build_group_prompt(gid, self._take_context(gid, conn), who, "", poke=True)
                n = self.metrics.received(Chat("group", gid).session_id)
                self._dispatch(Chat("group", gid), prompt, conn, quote=None, kind="poke", inputs=(n,))
            else:
                uid = int(event.get("user_id") or 0)
                n = self.metrics.received(Chat("private", uid).session_id)
                self._dispatch(Chat("private", uid), build_private_prompt(who, "", poke=True), conn, quote=None,
                               kind="poke", inputs=(n,))
        elif notice_type == "group_recall":
            gid = int(event.get("group_id") or 0)
            buf = self._buffers.get(gid)
            if buf:
                mid = str(event.get("message_id"))
                kept = [c for c in buf if c.message_id != mid]
                if len(kept) != len(buf):
                    # a recalled line is never handed to her: it no longer waits for an answer
                    self.metrics.handled(Chat("group", gid).session_id,
                                         [c.seq for c in buf if c.message_id == mid and c.seq is not None])
                    buf.clear()
                    buf.extend(kept)
                    log.info("group %s: recalled message %s removed from pending context", gid, mid)

    def _take_context(self, group_id: int, conn: Connection | None) -> list[ContextLine]:
        """Un-@ lines to show as background of an addressed turn.

        In ``judge`` mode a pending batch is handed to her as its own turn first (queued ahead of the
        addressed turn on the same Session), so she still decides on those messages one by one and
        her answer quotes the message it answers; the addressed turn then carries no background.
        """
        if self.settings.group_unmentioned == "judge":
            self._flush_judge(group_id, conn)
            return []
        return self._drain(group_id)

    def _drain(self, group_id: int) -> list[ContextLine]:
        timer = self._judge_timers.pop(group_id, None)
        if timer is not None:
            timer.cancel()
        buf = self._buffers.get(group_id)
        if not buf:
            return []
        lines = list(buf)
        buf.clear()
        return lines

    # ------------------------------------------------------------------ judge mode

    def _arm_judge(self, group_id: int, conn: Connection | None) -> None:
        buf = self._buffers.get(group_id) or ()
        timer = self._judge_timers.pop(group_id, None)
        if timer is not None:
            timer.cancel()
        if len(buf) >= self.settings.judge_max_batch:
            self._flush_judge(group_id, conn)
            return
        loop = asyncio.get_running_loop()
        self._judge_timers[group_id] = loop.call_later(self.settings.judge_debounce, self._flush_judge, group_id, conn)
        log.info("group %s: un-@ message pending (%d); she decides after %.1fs of quiet",
                 group_id, len(buf), self.settings.judge_debounce)

    def _flush_judge(self, group_id: int, conn: Connection | None) -> None:
        lines = self._drain(group_id)
        if not lines:
            return
        quote = lines[-1].message_id if self.settings.quote_in_group else None
        log.info("group %s: handing %d un-@ message(s) to her to decide", group_id, len(lines))
        self._dispatch(Chat("group", group_id), build_judge_prompt(group_id, lines), conn, quote=quote, kind="judge",
                       inputs=tuple(c.seq for c in lines if c.seq is not None))

    # ------------------------------------------------------------------ turns

    def _spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _dispatch(self, chat: Chat, prompt: str, conn: Connection | None, *, quote: object, kind: str,
                  inputs: tuple[int, ...] = ()) -> None:
        """Queue one turn; ``inputs`` are the metric input numbers this turn (and only this turn) answers."""
        self._spawn(self._turn(chat, prompt, conn, quote, kind, inputs))

    async def _attempt(self, chat: Chat, prompt: str) -> Attempt:
        try:
            outcome = await self.backend.run(chat.session_id, prompt)
        except asyncio.TimeoutError:
            log.error("%s: dsh run timed out after %.0fs and was aborted; no reply",
                      chat.session_id, self.settings.run_timeout)
            return Attempt("timeout")
        except Exception:
            log.exception("%s: dsh run failed", chat.session_id)
            return Attempt("failed")
        if outcome.finish_reason == "error":
            # The model route failed after dsh's own request retries (llm-retry); the text the SDK reports is
            # a diagnostic, never a reply. Step answers she completed before the failing step are real
            # answers, though (dsh records a failed request as assistant/attempt, never assistant/message).
            kept = _replies("", outcome.answered or ())
            if kept:
                log.warning("%s: turn ended with finish=error (model requests failed after dsh's retries) after "
                            "%d completed answer(s); sending them, no retry or fallback", chat.session_id, len(kept))
                return Attempt("error", "", outcome.finish_reason, kept)
            log.warning("%s: turn ended with finish=error (model requests failed after dsh's retries)", chat.session_id)
            return Attempt("error", "", outcome.finish_reason)
        last = (outcome.final_response or "").strip()
        return Attempt("ok", last, outcome.finish_reason, _replies(last, outcome.replies))

    async def _turn(self, chat: Chat, prompt: str, conn: Connection | None, quote: object, kind: str,
                    covers: tuple[int, ...]) -> None:
        sid = chat.session_id
        addressed = kind in ADDRESSED
        lock = self._locks.setdefault(sid, asyncio.Lock())
        attempt_no = 1
        async with lock:
            result = await self._attempt(chat, prompt)
            self._count(sid, kind, result)
            if result.status in ("error", "failed") and addressed and not result.replies:
                # Hold the Session while waiting, so the retry still answers before later messages.
                log.warning("%s: %s turn failed (%s); trying once more in %.0fs",
                            sid, kind, result.status, self.settings.fail_retry_delay)
                await asyncio.sleep(self.settings.fail_retry_delay)
                attempt_no = 2
                result = await self._attempt(chat, f"{prompt}\n{RETRY_NOTE}")
                self._count(sid, kind, result)
                self.metrics.inc("fail_retries_total", result="ok" if result.status == "ok" or result.replies else "failed")
        base = {"chat": sid, "kind": kind, "quote": None if quote is None else str(quote), "input": prompt,
                "finish": result.finish, "attempt": attempt_no}
        if result.status != "ok" and not result.replies:
            fallback = self.settings.fallback_text
            if addressed and fallback:
                log.warning("%s: %s turn failed (%s, attempt %d); answering with the fallback text",
                            sid, kind, result.status, attempt_no)
                self.metrics.inc("fallbacks_total")
                if await self._deliver(chat, fallback, conn, quote, {**base, "decision": "fallback"}):
                    self.metrics.handled(sid, covers, delivered=self.shadow is None)
            else:
                log.warning("%s: silent (finish=%s, %s turn %s)", sid, result.finish, kind, result.status)
                self._shadow(decision="error", draft="", **base)
            return
        if not result.replies:
            log.info("%s: silent (finish=%s)", sid, result.finish)
            self._shadow(decision="silent", draft=result.reply, **base)
            self.metrics.handled(sid, covers)  # a deliberate silence is an answer
            return
        if result.status == "ok" and is_silent(result.reply):
            log.info("%s: her last step was silent (%r); sending the %d earlier answer(s) of this turn",
                     sid, result.reply[:40], len(result.replies))
        # The inputs are answered only once the OneBot side confirmed every reply: a draft whose send keeps
        # failing leaves them pending, so the chat shows up as stalled.
        if await self._deliver_all(chat, result.replies, conn, quote, base):
            self.metrics.handled(sid, covers, delivered=self.shadow is None)

    def _count(self, sid: str, kind: str, result: Attempt) -> None:
        if result.status == "ok":
            outcome = "replied" if result.replies else "silent"
        else:
            outcome = result.status
        self.metrics.turn_finished(sid, outcome, kind)

    def _shadow(self, **record: object) -> None:
        if self.shadow is None:
            return
        self.shadow.write(**record)
        self.metrics.inc("shadow_records_total", decision=str(record.get("decision")))

    async def _deliver_all(self, chat: Chat, replies: tuple[str, ...], conn: Connection | None, quote: object,
                           base: dict) -> bool:
        """Send a turn's replies in order (only the first quotes); whether every one of them landed."""
        landed = True
        for i, text in enumerate(replies):
            record = {**base, "decision": "speak"}
            if len(replies) > 1:
                record["part"] = f"{i + 1}/{len(replies)}"
            if not await self._deliver(chat, text, conn, quote if i == 0 else None, record):
                landed = False
        return landed

    async def _deliver(self, chat: Chat, text: str, conn: Connection | None, quote: object, record: dict) -> bool:
        """Send ``text`` to the chat, or in shadow mode only record that she would have.

        Returns whether the answer landed: the OneBot side confirmed the send, or the shadow record was written.
        """
        if self.shadow is not None:
            self._shadow(draft=text, **record)
            log.info("%s: shadow — would have sent %d chars (%s)", chat.session_id, len(text), record.get("decision"))
            return True
        return await self._send(chat, text, conn, quote)

    # ------------------------------------------------------------------ turns the bridge did not start

    def on_runtime_event(self, method: str, payload: dict) -> None:
        if method == "runtime.restarted":
            self._turns.reset()
            return
        done = self._turns.feed(method, payload)
        if done is not None:
            self._on_unsolicited(done)

    def _on_unsolicited(self, done: Unsolicited) -> None:
        chat = Chat.from_session_id(done.session_id)
        what = f"{done.session_id}: turn started by {'/'.join(done.triggers)} ({done.preview!r})"
        if chat is None:
            log.info("%s finished; not a chat Session, nothing to deliver", what)
            return
        if chat.kind == "group" and not self._group_allowed(chat.id):
            log.info("%s finished; group not allowed, not delivered", what)
            return
        base = {"chat": done.session_id, "kind": "unsolicited", "quote": None, "input": done.preview,
                "finish": None, "attempt": 1, "triggers": list(done.triggers)}
        replies = _replies(done.reply, done.replies)
        if not replies:
            log.info("%s finished silent", what)
            self.metrics.inc("unsolicited_total", result="silent")
            self._shadow(decision="silent", draft=done.reply, **base)
            return
        if not self.settings.forward_unsolicited:
            log.info("%s finished; forwarding disabled (BRIDGE_FORWARD_UNSOLICITED=false)", what)
            self.metrics.inc("unsolicited_total", result="disabled")
            return
        log.info("%s finished; delivering its %s to the chat", what,
                 "reply" if len(replies) == 1 else f"{len(replies)} replies")
        self.metrics.inc("unsolicited_total", result="delivered")
        self.forwarded.append(done)
        self._spawn(self._deliver_all(chat, replies, None, None, base))

    # ------------------------------------------------------------------ sending

    async def _live_connection(self, fallback: Connection | None) -> Connection | None:
        """The current OneBot connection, waiting up to ``send_wait`` seconds for a reconnect."""
        deadline = time.monotonic() + self.settings.send_wait
        while True:
            live = self.server.connection or fallback
            if live is not None and not live.closed:
                return live
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.5)

    async def _send(self, chat: Chat, text: str, conn: Connection | None, quote: object) -> bool:
        message: list[dict] = []
        if quote is not None:
            message.append({"type": "reply", "data": {"id": str(quote)}})
        message.append({"type": "text", "data": {"text": text}})
        if chat.kind == "group":
            action, params = "send_group_msg", {"group_id": chat.id, "message": message}
        else:
            action, params = "send_private_msg", {"user_id": chat.id, "message": message}
        attempts = self.settings.send_retries + 1
        delay = self.settings.send_retry_delay
        for attempt in range(1, attempts + 1):
            live = await self._live_connection(conn)
            if live is None:
                log.error("%s: no live OneBot connection within %.0fs; reply dropped",
                          chat.session_id, self.settings.send_wait)
                self.metrics.inc("sends_total", result="no_connection")
                return False
            try:
                await live.call(action, params, timeout=self.settings.action_timeout)
            except ActionError as exc:
                if not exc.retryable:
                    log.error("%s: %s %s; not resent (it may have been published)", chat.session_id, action, exc)
                    self.metrics.inc("sends_total", result="unknown")
                    return False
                if attempt == attempts:
                    log.error("%s: %s failed after %d attempt(s): %s; reply dropped", chat.session_id, action, attempt, exc)
                    self.metrics.inc("sends_total", result="failed")
                    return False
                log.warning("%s: %s failed (%s); retry %d/%d in %.1fs", chat.session_id, action, exc,
                            attempt, attempts - 1, delay)
                conn = None  # a reconnect replaces the connection
                await asyncio.sleep(delay)
                delay *= 2
                continue
            self.sent.append({"action": action, **params})
            self.metrics.inc("sends_total", result="ok")
            self.metrics.replied(chat.session_id)
            log.info("%s: replied (%d chars%s)", chat.session_id, len(text), f", attempt {attempt}" if attempt > 1 else "")
            return True
        return False

    async def drain_tasks(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
