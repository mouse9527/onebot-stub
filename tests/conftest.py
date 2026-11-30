"""Test doubles playing the *runtime bridge* side against the stub.

* :class:`FakeBridgeServer` -- the runtime is the reverse-WS server (Hermes / rays1d,
  dsh); the stub dials in.
* :class:`FakeBridgeClient` -- the runtime is a forward-WS client; it dials the stub.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from typing import Any, Awaitable, Callable

import aiohttp
import pytest
from aiohttp import web

from onebot_stub.config import parse_target
from onebot_stub.recorder import Recorder
from onebot_stub.scenario import parse_scenario
from onebot_stub.session import TargetSession
from onebot_stub.util import Clock

SELF_ID = 10000
GROUP = 30003
ALICE = 20001
BOB = 20002

Responder = Callable[["_Bridge", dict], Awaitable[None]]


def base_scenario(**overrides: Any) -> dict:
    raw = {
        "name": "test",
        "bot": {"self_id": SELF_ID, "nickname": "MockBot"},
        "heartbeat_interval": 0,
        "world": {
            "groups": [
                {
                    "group_id": GROUP,
                    "name": "测试群",
                    "members": [
                        {"user_id": ALICE, "nickname": "Alice", "role": "owner"},
                        {"user_id": BOB, "nickname": "Bob"},
                    ],
                }
            ],
            "friends": [{"user_id": ALICE, "nickname": "Alice"}],
        },
        "events": [{"id": "e1", "kind": "group_message", "text": "hello"}],
    }
    raw.update(overrides)
    return raw


async def wait_until(pred: Callable[[], Any], timeout: float = 5.0, interval: float = 0.01) -> Any:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        value = pred()
        if value:
            return value
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met within timeout")
        await asyncio.sleep(interval)


class _Bridge:
    """Shared frame bookkeeping for both fake bridge roles."""

    def __init__(self, responder: Responder | None = None) -> None:
        self.events: list[dict] = []
        self.responses: dict[str, dict] = {}
        self.responder = responder
        self.ws: Any = None
        self._echo = itertools.count(1)
        self._tasks: set[asyncio.Task] = set()

    def _on_text(self, text: str) -> None:
        frame = json.loads(text)
        echo = frame.get("echo")
        if echo is not None and "post_type" not in frame:
            self.responses[json.dumps(echo, sort_keys=True)] = frame
            return
        self.events.append(frame)
        if self.responder is not None:
            task = asyncio.create_task(self.responder(self, frame))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def call(self, action: str, params: dict | None = None, *, echo: Any = None, timeout: float = 5.0) -> dict:
        echo = echo if echo is not None else f"e{next(self._echo)}"
        await self.ws.send_str(json.dumps({"action": action, "params": params or {}, "echo": echo}))
        key = json.dumps(echo, sort_keys=True)
        return await wait_until(lambda: self.responses.get(key), timeout)

    async def send(self, action: str, params: dict | None = None, echo: Any = None) -> None:
        frame: dict = {"action": action, "params": params or {}}
        if echo is not None:
            frame["echo"] = echo
        await self.ws.send_str(json.dumps(frame))

    def of_type(self, post_type: str, sub: str | None = None) -> list[dict]:
        out = [f for f in self.events if f.get("post_type") == post_type]
        if sub is not None:
            out = [
                f
                for f in out
                if sub in (f.get("message_type"), f.get("notice_type"), f.get("meta_event_type"), f.get("sub_type"))
            ]
        return out


class FakeBridgeServer(_Bridge):
    """Runtime side as reverse-WS server; the stub dials ``url``."""

    def __init__(
        self, *, token: str | None = None, path: str = "/onebot/ws", reject_origin: bool = True,
        responder: Responder | None = None,
    ) -> None:
        super().__init__(responder)
        self.token = token
        self.path = path
        self.reject_origin = reject_origin
        self.handshakes: list[dict] = []
        self.rejected: list[int] = []
        self.connections = 0
        self._runner: web.AppRunner | None = None
        self.url = ""

    async def start(self) -> FakeBridgeServer:
        app = web.Application()
        app.router.add_get(self.path, self._handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        port = self._runner.addresses[0][1]
        self.url = f"ws://127.0.0.1:{port}{self.path}"
        return self

    async def stop(self) -> None:
        if self.ws is not None and not self.ws.closed:
            await self.ws.close()
        if self._runner is not None:
            await self._runner.cleanup()

    async def drop_connection(self) -> None:
        await self.ws.close()

    async def _handler(self, request: web.Request) -> web.StreamResponse:
        headers = dict(request.headers)
        self.handshakes.append(headers)
        if self.reject_origin and "Origin" in headers:
            self.rejected.append(403)
            return web.Response(status=403)
        if self.token is not None and headers.get("Authorization") != f"Bearer {self.token}":
            self.rejected.append(401)
            return web.Response(status=401)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.ws = ws
        self.connections += 1
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                self._on_text(msg.data)
        return ws


class FakeBridgeClient(_Bridge):
    """Runtime side as forward-WS client dialling the stub."""

    def __init__(self, responder: Responder | None = None) -> None:
        super().__init__(responder)
        self._http: aiohttp.ClientSession | None = None
        self._reader: asyncio.Task | None = None

    async def connect(self, url: str, *, token: str | None = None) -> FakeBridgeClient:
        self._http = aiohttp.ClientSession()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.ws = await self._http.ws_connect(url, headers=headers)
        self._reader = asyncio.create_task(self._read())
        return self

    async def _read(self) -> None:
        async for msg in self.ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                self._on_text(msg.data)

    @property
    def closed(self) -> bool:
        return self.ws is None or self.ws.closed

    async def close(self) -> None:
        if self.ws is not None and not self.ws.closed:
            await self.ws.close()
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        if self._http is not None:
            await self._http.close()


async def make_session(scenario_raw: dict, target_raw: dict, *, scale: float = 0.01) -> TargetSession:
    scenario = parse_scenario(scenario_raw)
    target = parse_target(target_raw)
    clock = Clock(scale)
    session = TargetSession(target, scenario, clock, Recorder(None, target=target.name, wall=clock.wall))
    await session.start()
    return session


def records(session: TargetSession, rtype: str) -> list[dict]:
    return [r for r in session.recorder.records if r["type"] == rtype]


@pytest.fixture
async def bridge_server():
    servers: list[FakeBridgeServer] = []

    async def factory(**kwargs: Any) -> FakeBridgeServer:
        server = await FakeBridgeServer(**kwargs).start()
        servers.append(server)
        return server

    yield factory
    for server in servers:
        await server.stop()


@pytest.fixture
async def bridge_client():
    clients: list[FakeBridgeClient] = []

    async def factory(url: str, **kwargs: Any) -> FakeBridgeClient:
        responder = kwargs.pop("responder", None)
        client = await FakeBridgeClient(responder).connect(url, **kwargs)
        clients.append(client)
        return client

    yield factory
    for client in clients:
        await client.close()


@pytest.fixture
async def sessions():
    created: list[TargetSession] = []

    async def factory(scenario_raw: dict, target_raw: dict, **kwargs: Any) -> TargetSession:
        session = await make_session(scenario_raw, target_raw, **kwargs)
        created.append(session)
        return session

    yield factory
    for session in created:
        await session.stop()
