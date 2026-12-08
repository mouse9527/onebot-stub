"""OneBot v11 reverse-WebSocket server (we are the server; NapCat / the stub dials in)."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import WSMsgType, web

log = logging.getLogger("dsh_onebot.onebot")

MAX_FRAME = 8 * 1024 * 1024


class ActionError(RuntimeError):
    """An action that did not succeed.

    ``kind`` says what is known about it: ``failed`` — the OneBot side answered with a failure, so
    nothing was published and the same action may be sent again; ``not_sent`` — the connection was
    gone before the frame left; ``timeout`` / ``closed`` — the frame left but no answer arrived, so it
    may or may not have been published (never resent automatically).
    """

    def __init__(self, action: str, response: dict | None, reason: str, kind: str = "failed") -> None:
        super().__init__(f"{action}: {reason}")
        self.action = action
        self.response = response
        self.kind = kind

    @property
    def retryable(self) -> bool:
        return self.kind in ("failed", "not_sent")


class Connection:
    """One live Universal connection: incoming events plus our outgoing API calls (matched by echo)."""

    def __init__(self, ws: web.WebSocketResponse, self_id: str | None, role: str) -> None:
        self.ws = ws
        self.self_id = self_id
        self.role = role
        self.id = uuid.uuid4().hex[:8]
        self._pending: dict[str, asyncio.Future] = {}

    @property
    def closed(self) -> bool:
        return self.ws.closed

    async def call(self, action: str, params: dict | None = None, *, timeout: float = 30.0) -> dict:
        echo = f"dsh-onebot-{uuid.uuid4().hex}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[echo] = fut
        try:
            try:
                await self.ws.send_str(json.dumps({"action": action, "params": params or {}, "echo": echo}, ensure_ascii=False))
            except ConnectionResetError as exc:  # the frame never left: safe to send again elsewhere
                raise ActionError(action, None, "connection closed before sending", "not_sent") from exc
            response = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError as exc:
            raise ActionError(action, None, f"no response within {timeout:.0f}s", "timeout") from exc
        except ConnectionResetError as exc:
            raise ActionError(action, None, "connection closed", "closed") from exc
        finally:
            self._pending.pop(echo, None)
        status = response.get("status")
        retcode = response.get("retcode")
        # `async` (retcode 1) means accepted for later delivery; treat as sent, never resend.
        if status in ("ok", "async") or retcode in (0, 1):
            return response
        raise ActionError(action, response, f"status={status} retcode={retcode}")

    def resolve(self, frame: dict) -> bool:
        fut = self._pending.get(str(frame.get("echo")))
        if fut is None or fut.done():
            return False
        fut.set_result(frame)
        return True

    def fail_pending(self) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionResetError("connection closed"))
        self._pending.clear()


EventHandler = Callable[[dict, Connection], None]
ConnectHandler = Callable[[Connection], Awaitable[None]]


def check_token(request: web.Request, expected: str) -> bool:
    if not expected:
        return True
    header = request.headers.get("Authorization", "")
    supplied = ""
    for prefix in ("Bearer ", "Token "):
        if header.startswith(prefix):
            supplied = header[len(prefix) :].strip()
            break
    if not supplied:
        supplied = request.query.get("access_token", "")
    return bool(supplied) and hmac.compare_digest(supplied.encode(), expected.encode())


class OneBotServer:
    """aiohttp app exposing the reverse-WS endpoint and health probes."""

    def __init__(
        self,
        *,
        path: str,
        token: str,
        on_event: EventHandler,
        on_connect: ConnectHandler,
        ready: Callable[[], bool],
        metrics: Callable[[], str] | None = None,
    ) -> None:
        self.path = path
        self.token = token
        self.on_event = on_event
        self.on_connect = on_connect
        self.ready = ready
        self.metrics = metrics
        self.connection: Connection | None = None
        self._tasks: set[asyncio.Task] = set()

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get(self.path, self.handle_ws)
        if self.path != "/":
            app.router.add_get("/", self.handle_ws)
        app.router.add_get("/livez", self.livez)
        app.router.add_get("/readyz", self.readyz)
        if self.metrics is not None:
            app.router.add_get("/metrics", self.metrics_page)
        return app

    async def livez(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def readyz(self, _request: web.Request) -> web.Response:
        connected = self.connection is not None and not self.connection.closed
        body = {"dsh": self.ready(), "onebot_connected": connected}
        return web.json_response(body, status=200 if self.ready() else 503)

    async def metrics_page(self, _request: web.Request) -> web.Response:
        assert self.metrics is not None
        return web.Response(text=self.metrics(), content_type="text/plain", charset="utf-8",
                            headers={"X-Prometheus-Format": "0.0.4"})

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def handle_ws(self, request: web.Request) -> web.StreamResponse:
        if not request.headers.get("Upgrade", "").lower() == "websocket":
            return web.json_response({"ok": True, "hint": "OneBot v11 reverse WebSocket endpoint"})
        if not check_token(request, self.token):
            log.warning("rejected OneBot connection from %s: bad or missing token", request.remote)
            return web.Response(status=401, text="unauthorized")
        role = request.headers.get("X-Client-Role", "Universal")
        self_id = request.headers.get("X-Self-ID")
        if role.lower() not in ("universal", ""):
            # Event-only / API-only split connections are not used by the stub or NapCat's default.
            log.warning("rejecting X-Client-Role=%s: only Universal is supported", role)
            return web.Response(status=400, text="only Universal connections are supported")
        ws = web.WebSocketResponse(max_msg_size=MAX_FRAME, heartbeat=None)
        await ws.prepare(request)
        conn = Connection(ws, self_id, role)
        previous, self.connection = self.connection, conn
        if previous is not None and not previous.closed:
            log.info("new OneBot connection %s replaces %s", conn.id, previous.id)
            await previous.ws.close()
        log.info("OneBot connected: conn=%s self_id=%s role=%s", conn.id, self_id, role)
        self._spawn(self.on_connect(conn))
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    self._on_text(conn, msg.data)
                elif msg.type == WSMsgType.ERROR:
                    log.warning("OneBot connection %s error: %s", conn.id, ws.exception())
        finally:
            conn.fail_pending()
            if self.connection is conn:
                self.connection = None
            log.info("OneBot disconnected: conn=%s", conn.id)
        return ws

    def _on_text(self, conn: Connection, data: str) -> None:
        try:
            frame = json.loads(data)
        except json.JSONDecodeError:
            log.warning("dropping non-JSON frame (%d bytes)", len(data))
            return
        if not isinstance(frame, dict):
            return
        if "post_type" in frame:
            try:
                self.on_event(frame, conn)
            except Exception:
                log.exception("event handler failed for %s", frame.get("post_type"))
        elif "echo" in frame:
            if not conn.resolve(frame):
                log.debug("response with unknown echo %r", frame.get("echo"))
