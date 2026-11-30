"""Transports: forward WS server (+ OneBot HTTP API), reverse WS client, control server."""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import logging
from typing import TYPE_CHECKING, Any

import aiohttp
from aiohttp import web

from . import __version__

if TYPE_CHECKING:  # pragma: no cover
    from .session import TargetSession

log = logging.getLogger(__name__)

USER_AGENT = f"OneBot/11 onebot-stub/{__version__}"
_link_ids = itertools.count(1)

# 1x1 transparent PNG used as placeholder image content
PLACEHOLDER_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


class Link:
    """One WebSocket connection between the stub and a runtime."""

    def __init__(self, ws: Any, kind: str, *, events: bool = True, api: bool = True, peer: str = "") -> None:
        self.id = next(_link_ids)
        self.ws = ws
        self.kind = kind
        self.events = events
        self.api = api
        self.peer = peer
        self._lock = asyncio.Lock()

    @property
    def closed(self) -> bool:
        return bool(self.ws.closed)

    async def send_text(self, text: str) -> bool:
        if self.ws.closed:
            return False
        async with self._lock:
            try:
                await self.ws.send_str(text)
                return True
            except (ConnectionError, RuntimeError, aiohttp.ClientError) as exc:
                log.debug("send on link %s failed: %s", self.id, exc)
                return False

    async def send_json(self, obj: Any) -> bool:
        return await self.send_text(json.dumps(obj, ensure_ascii=False))

    async def close(self, code: int = 1000) -> None:
        if not self.ws.closed:
            try:
                await self.ws.close(code=code)
            except (ConnectionError, RuntimeError, aiohttp.ClientError):
                pass


def check_token(request: web.Request, token: str | None) -> int | None:
    """OneBot v11 auth: ``Authorization: Bearer|Token <t>`` or ``?access_token=``.

    Returns ``None`` when accepted, otherwise the HTTP status to answer (401 / 403).
    """
    if not token:
        return None
    supplied = None
    header = request.headers.get("Authorization", "")
    if header:
        scheme, _, value = header.partition(" ")
        if scheme.lower() in ("bearer", "token"):
            supplied = value.strip()
        else:
            supplied = header.strip()
    if supplied is None:
        supplied = request.query.get("access_token")
    if supplied is None:
        return 401
    return None if supplied == token else 403


async def _read_params(request: web.Request) -> dict:
    params: dict = dict(request.query)
    params.pop("access_token", None)
    if request.method == "POST" and request.can_read_body:
        ctype = request.content_type
        if ctype == "application/json" or ctype.endswith("+json") or not ctype:
            raw = await request.read()
            if raw:
                body = json.loads(raw)
                if isinstance(body, dict):
                    params.update(body)
        else:
            form = await request.post()
            params.update({k: v for k, v in form.items() if isinstance(v, str)})
    return params


class ForwardServer:
    """Stub as server: forward WebSocket (``/``, ``/api``, ``/event``) and the HTTP API (``/{action}``)."""

    WS_PATHS = {"/": (True, True), "/api": (False, True), "/event": (True, False)}

    def __init__(self, session: TargetSession, host: str, port: int, *, enable_ws: bool = True) -> None:
        self.session = session
        self.host = host
        self.port = port
        self.enable_ws = enable_ws
        self._runner: web.AppRunner | None = None

    def _app(self) -> web.Application:
        app = web.Application()
        if self.enable_ws:
            for path in self.WS_PATHS:
                app.router.add_get(path, self._ws_handler)
        app.router.add_route("*", "/{action}", self._http_handler)
        return app

    async def start(self) -> None:
        self._runner = web.AppRunner(self._app(), access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        addresses = self._runner.addresses
        if addresses:
            self.port = int(addresses[0][1])

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _ws_handler(self, request: web.Request) -> web.StreamResponse:
        session = self.session
        ws = web.WebSocketResponse(max_msg_size=0, autoping=True)
        if not ws.can_prepare(request).ok:
            if request.path == "/":
                return web.json_response({"status": "ok", "stub": "onebot-stub", "target": session.target.name})
            return web.Response(status=400, text="websocket upgrade required")
        if session.blocked():
            session.record("connect_refused", reason="fault_disconnect", path=request.path)
            return web.Response(status=503, text="disconnected by fault injection")
        status = check_token(request, session.target.token)
        if status is not None:
            session.record("auth_failed", status=status, path=request.path, transport="ws")
            return web.Response(status=status, text="unauthorized" if status == 401 else "forbidden")
        await ws.prepare(request)
        events, api = self.WS_PATHS[request.path]
        link = Link(ws, f"forward{request.path}", events=events, api=api, peer=str(request.remote or ""))
        await session.attach(link, headers=dict(request.headers))
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await session.handle_text(link, msg.data)
                elif msg.type == aiohttp.WSMsgType.BINARY:
                    await session.handle_text(link, msg.data.decode("utf-8", errors="replace"))
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    break
        finally:
            await session.detach(link)
        return ws

    async def _http_handler(self, request: web.Request) -> web.StreamResponse:
        session = self.session
        action = request.match_info["action"]
        status = check_token(request, session.target.token)
        if status is not None:
            session.record("auth_failed", status=status, path=request.path, transport="http")
            return web.json_response({"status": "failed", "retcode": 1401 if status == 401 else 1403}, status=status)
        try:
            params = await _read_params(request)
        except (ValueError, UnicodeDecodeError):
            return web.json_response({"status": "failed", "retcode": 1400, "data": None}, status=400)
        resp = await session.handle_http(action, params)
        if resp is None:
            return web.json_response({"status": "failed", "retcode": 1504, "data": None}, status=504)
        http_status = 404 if resp.get("retcode") == 1404 else 200
        return web.json_response(resp, status=http_status)


class ReverseClient:
    """Stub as client: dials the runtime's reverse-WS endpoint, reconnects with back-off."""

    def __init__(self, session: TargetSession) -> None:
        self.session = session
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._link: Link | None = None

    def headers(self) -> dict[str, str]:
        target = self.session.target
        headers = {
            "X-Self-ID": str(self.session.scenario.self_id),
            "X-Client-Role": target.client_role,
            "User-Agent": USER_AGENT,
        }
        token = target.token_override if target.token_override is not None else target.token
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if target.origin:
            headers["Origin"] = target.origin
        headers.update(target.headers)
        return headers

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"reverse-{self.session.target.name}")

    async def stop(self) -> None:
        self._stopping = True
        if self._link is not None:
            await self._link.close()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    async def _run(self) -> None:
        session = self.session
        target = session.target
        delay = target.reconnect_initial
        async with aiohttp.ClientSession() as http:
            while not self._stopping:
                wait = session.blocked_remaining()
                if wait > 0:
                    await asyncio.sleep(wait)
                    continue
                try:
                    ws = await asyncio.wait_for(
                        http.ws_connect(target.url, headers=self.headers(), max_msg_size=0, autoping=True),
                        timeout=15,
                    )
                except aiohttp.WSServerHandshakeError as exc:
                    session.record("connect_failed", url=target.url, status=exc.status, error=str(exc.message))
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, target.reconnect_max)
                    continue
                except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
                    session.record("connect_failed", url=target.url, error=f"{type(exc).__name__}: {exc}")
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, target.reconnect_max)
                    continue
                delay = target.reconnect_initial
                link = Link(ws, "reverse", peer=target.url or "")
                self._link = link
                await session.attach(link)
                try:
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await session.handle_text(link, msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            await session.handle_text(link, msg.data.decode("utf-8", errors="replace"))
                        elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                            break
                finally:
                    self._link = None
                    await link.close()
                    await session.detach(link)
                if not self._stopping:
                    await asyncio.sleep(target.reconnect_initial)


class ControlServer:
    """``/healthz`` (per-target connection state) and ``/images/{name}`` placeholder images."""

    def __init__(self, host: str, port: int, sessions: dict[str, TargetSession]) -> None:
        self.host = host
        self.port = port
        self.sessions = sessions
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/healthz", self._health)
        app.router.add_get("/images/{name}", self._image)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()
        addresses = self._runner.addresses
        if addresses:
            self.port = int(addresses[0][1])

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _health(self, request: web.Request) -> web.Response:
        state = {name: s.status() for name, s in self.sessions.items()}
        return web.json_response({"status": "ok", "targets": state})

    async def _image(self, request: web.Request) -> web.Response:
        return web.Response(body=PLACEHOLDER_PNG, content_type="image/png")
