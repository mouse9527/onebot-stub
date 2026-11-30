"""Routing between OneBot events and dsh Sessions.

Phase 1 policy:
- private messages and group messages that @ the bot each start one dsh turn on a per-chat
  Session (`qq-private-<user>` / `qq-group-<group>`), serialized per Session (a turn that exceeds
  ``DSH_RUN_TIMEOUT`` is dropped without a reply, and the backend returns only after that run has
  really stopped, so the next turn never overlaps it);
- un-@ group messages never wake the model: with ``context`` they are buffered and handed to
  the next addressed turn of that group as background, with ``ignore`` they are dropped;
- a poke aimed at the bot counts as being addressed;
- a reply of ``[SILENT]`` (or an empty reply) sends nothing.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass

from .backend import Backend
from .config import Settings
from .message import (
    ContextLine,
    build_group_prompt,
    build_private_prompt,
    is_silent,
    mentions,
    parse_message,
    render_text,
    sender_name,
)
from .onebot import ActionError, Connection, OneBotServer

log = logging.getLogger("dsh_onebot.bridge")


@dataclass(frozen=True)
class Chat:
    kind: str  # "group" | "private"
    id: int

    @property
    def session_id(self) -> str:
        return f"qq-{self.kind}-{self.id}"


class Bridge:
    def __init__(self, settings: Settings, backend: Backend) -> None:
        self.settings = settings
        self.backend = backend
        self.self_id: int | None = None
        self.nickname: str = ""
        self.server = OneBotServer(
            path=settings.ws_path,
            token=settings.token,
            on_event=self.handle_event,
            on_connect=self.on_connect,
            ready=lambda: bool(backend.ready),
        )
        self._buffers: dict[int, deque[ContextLine]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self.sent: list[dict] = []  # for tests / diagnostics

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

    def handle_event(self, event: dict, conn: Connection) -> None:
        post_type = event.get("post_type")
        if post_type == "message":
            self._on_message(event, conn)
        elif post_type == "notice":
            self._on_notice(event, conn)
        # meta_event (heartbeat / lifecycle) and requests are ignored in phase 1.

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
            self._dispatch(chat, build_private_prompt(who, text), conn, quote=None)
            return
        if event.get("message_type") != "group":
            return
        group_id = int(event.get("group_id") or 0)
        if self.settings.allowed_groups is not None and group_id not in self.settings.allowed_groups:
            log.debug("group %s not allowed; ignoring", group_id)
            return
        chat = Chat("group", group_id)
        if not mentions(segments, self.self_id):
            if self.settings.group_unmentioned == "context":
                buf = self._buffers.setdefault(group_id, deque(maxlen=self.settings.context_max))
                buf.append(ContextLine(str(message_id), who, text))
                log.info("group %s: buffered un-@ message %s (no model call)", group_id, message_id)
            else:
                log.info("group %s: ignored un-@ message %s", group_id, message_id)
            return
        context = self._drain(group_id)
        prompt = build_group_prompt(group_id, context, who, text)
        self._dispatch(chat, prompt, conn, quote=message_id if self.settings.quote_in_group else None)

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
                if self.settings.allowed_groups is not None and gid not in self.settings.allowed_groups:
                    return
                prompt = build_group_prompt(gid, self._drain(gid), who, "", poke=True)
                self._dispatch(Chat("group", gid), prompt, conn, quote=None)
            else:
                uid = int(event.get("user_id") or 0)
                self._dispatch(Chat("private", uid), build_private_prompt(who, "", poke=True), conn, quote=None)
        elif notice_type == "group_recall":
            gid = int(event.get("group_id") or 0)
            buf = self._buffers.get(gid)
            if buf:
                mid = str(event.get("message_id"))
                kept = [c for c in buf if c.message_id != mid]
                if len(kept) != len(buf):
                    buf.clear()
                    buf.extend(kept)
                    log.info("group %s: recalled message %s removed from context", gid, mid)

    def _drain(self, group_id: int) -> list[ContextLine]:
        buf = self._buffers.get(group_id)
        if not buf:
            return []
        lines = list(buf)
        buf.clear()
        return lines

    # ------------------------------------------------------------------ turns

    def _dispatch(self, chat: Chat, prompt: str, conn: Connection, *, quote: object) -> None:
        task = asyncio.ensure_future(self._turn(chat, prompt, conn, quote))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _turn(self, chat: Chat, prompt: str, conn: Connection, quote: object) -> None:
        lock = self._locks.setdefault(chat.session_id, asyncio.Lock())
        async with lock:
            try:
                outcome = await self.backend.run(chat.session_id, prompt)
            except asyncio.TimeoutError:
                log.error("%s: dsh run timed out after %.0fs and was aborted; no reply",
                          chat.session_id, self.settings.run_timeout)
                return
            except Exception:
                log.exception("%s: dsh run failed", chat.session_id)
                return
        reply = outcome.final_response.strip()
        if is_silent(reply):
            log.info("%s: silent (finish=%s)", chat.session_id, outcome.finish_reason)
            return
        await self._send(chat, reply, conn, quote)

    async def _send(self, chat: Chat, text: str, conn: Connection, quote: object) -> None:
        message: list[dict] = []
        if quote is not None:
            message.append({"type": "reply", "data": {"id": str(quote)}})
        message.append({"type": "text", "data": {"text": text}})
        if chat.kind == "group":
            action, params = "send_group_msg", {"group_id": chat.id, "message": message}
        else:
            action, params = "send_private_msg", {"user_id": chat.id, "message": message}
        live = self.server.connection or conn
        if live.closed:
            log.error("%s: no live OneBot connection; reply dropped", chat.session_id)
            return
        try:
            await live.call(action, params, timeout=self.settings.action_timeout)
        except ActionError as exc:
            log.error("%s: %s failed: %s", chat.session_id, action, exc)
            return
        self.sent.append({"action": action, **params})
        log.info("%s: replied (%d chars)", chat.session_id, len(text))

    async def drain_tasks(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
