from __future__ import annotations

import asyncio
import json

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from dsh_onebot.backend import RunOutcome
from dsh_onebot.bridge import Bridge
from dsh_onebot.config import Settings

SELF_ID = 10000


class FakeBackend:
    """Stands in for dsh: records prompts, answers deterministically."""

    def __init__(self, delay: float = 0.0) -> None:
        self.ready = True
        self.calls: list[tuple[str, str]] = []
        self.delay = delay
        self.listeners: list = []
        self.failed_once: set[str] = set()

    def add_listener(self, listener) -> None:
        self.listeners.append(listener)

    async def start(self) -> None:
        self.ready = True

    async def close(self) -> None:
        self.ready = False

    async def run(self, session_id: str, text: str) -> RunOutcome:
        self.calls.append((session_id, text))
        if self.delay:
            await asyncio.sleep(self.delay)
        last = text.strip().splitlines()[-1] if text.strip() else ""
        if "[SUBAGENT-THEN-ERROR]" in text:  # M-668: the summary completed, the step after it ran out of retries
            return RunOutcome(session_id, "LLM error: 503", "error", answered=("汇总：三个公园点子",))
        if "[FAIL-THEN-PARTIAL]" in text:  # nothing completed first; the delayed retry answers, then fails a step
            if session_id not in self.failed_once:
                self.failed_once.add(session_id)
                return RunOutcome(session_id, "LLM error: 503", "error", answered=())
            return RunOutcome(session_id, "LLM error: 503", "error", answered=("重试时写完的回答",))
        if "[FAIL-ME]" in text:  # the model route is down: dsh's own retries exhausted
            return RunOutcome(session_id, "", "error")
        if "[RAISE-ME]" in text:
            raise RuntimeError("transport lost twice")
        if "[FAIL-ONCE]" in text and session_id not in self.failed_once:
            self.failed_once.add(session_id)
            return RunOutcome(session_id, "LLM error: 503", "error")
        if "[SILENT-ME]" in text:
            return RunOutcome(session_id, "[SILENT]", "completed")
        if "[SUBAGENT-ME]" in text:  # 0.2.3-alpha.3: the summary in one step, [SILENT] to the "finished" notice next
            return RunOutcome(session_id, "[SILENT]", "completed", replies=("汇总：三个公园点子",))
        if "[TWO-ANSWERS]" in text:  # one turn that answered twice (e.g. a reminder spliced in after her answer)
            return RunOutcome(session_id, "第二句", "completed", replies=("第一句", "第二句"))
        if "没有 @ 你" in text:  # judge prompt: speak only when named
            named = any("大肥鱼" in line for line in text.split("---")[0].splitlines()[1:])
            return RunOutcome(session_id, f"我在！{last[:10]}" if named else "[SILENT]", "completed")
        return RunOutcome(session_id, f"收到：{last[:20]}", "completed")


def make_settings(**overrides) -> Settings:
    s = Settings.from_env({"ONEBOT_TOKEN": "tok", "DSH_HOME": "/tmp/dsh-test", "DSH_MODEL": "m"})
    s.send_retry_delay = 0.05
    s.send_wait = 1.0
    s.judge_debounce = 0.1
    s.fail_retry_delay = 0.05
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


@pytest.fixture
async def bridge_env():
    created = []

    async def make(**overrides):
        backend = FakeBackend()
        bridge = Bridge(make_settings(**overrides), backend)
        server = TestServer(bridge.server.app(), host="127.0.0.1")
        await server.start_server()
        created.append(server)
        return bridge, backend, server

    yield make
    for server in created:
        await server.close()


class FakeOneBot:
    """Minimal OneBot implementation side (what NapCat / the stub would be): dials the bridge."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse, session: aiohttp.ClientSession) -> None:
        self.ws = ws
        self.session = session
        self.actions: list[dict] = []
        self.fail_sends = 0  # answer this many send_* actions with retcode 1200
        self.got_action = asyncio.Event()
        self._rejected: set[int] = set()
        self._reader = asyncio.create_task(self._read())
        self._next_id = 5000

    async def _read(self) -> None:
        async for msg in self.ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            frame = json.loads(msg.data)
            self.actions.append(frame)
            action = frame.get("action")
            if action == "get_login_info":
                data = {"user_id": SELF_ID, "nickname": "大肥鱼"}
            elif action.startswith("send_") and self.fail_sends > 0:
                self.fail_sends -= 1
                self._rejected.add(len(self.actions) - 1)
                await self.ws.send_str(json.dumps({"status": "failed", "retcode": 1200, "data": None,
                                                   "message": "识别URL失败", "echo": frame.get("echo")}))
                self.got_action.set()
                continue
            else:
                self._next_id += 1
                data = {"message_id": self._next_id}
            await self.ws.send_str(json.dumps({"status": "ok", "retcode": 0, "data": data, "echo": frame.get("echo")}))
            self.got_action.set()

    async def event(self, frame: dict) -> None:
        await self.ws.send_str(json.dumps(frame, ensure_ascii=False))

    def sends(self) -> list[dict]:
        """Send actions that were accepted (rejected attempts are in ``actions`` only)."""
        return [a for i, a in enumerate(self.actions) if a.get("action", "").startswith("send_") and i not in self.rejected]

    @property
    def rejected(self) -> set[int]:
        return self._rejected

    async def wait_sends(self, n: int, timeout: float = 3.0) -> list[dict]:
        async def until():
            while len(self.sends()) < n:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(until(), timeout)
        return self.sends()

    async def close(self) -> None:
        await self.ws.close()
        self._reader.cancel()
        await self.session.close()


@pytest.fixture
async def onebot():
    clients: list[FakeOneBot] = []

    async def connect(server: TestServer, *, token: str = "tok", path: str = "/onebot/v11/ws") -> FakeOneBot:
        session = aiohttp.ClientSession()
        ws = await session.ws_connect(
            server.make_url(path),
            headers={"Authorization": f"Bearer {token}", "X-Self-ID": str(SELF_ID), "X-Client-Role": "Universal"},
        )
        client = FakeOneBot(ws, session)
        clients.append(client)
        return client

    yield connect
    for c in clients:
        await c.close()


def group_msg(mid: int, user: int, segments, group: int = 30003) -> dict:
    return {"post_type": "message", "message_type": "group", "sub_type": "normal", "time": 1, "self_id": SELF_ID,
            "message_id": mid, "group_id": group, "user_id": user, "message": segments,
            "sender": {"user_id": user, "nickname": f"u{user}"}}


def private_msg(mid: int, user: int, text: str) -> dict:
    return {"post_type": "message", "message_type": "private", "sub_type": "friend", "time": 1, "self_id": SELF_ID,
            "message_id": mid, "user_id": user, "message": [{"type": "text", "data": {"text": text}}],
            "sender": {"user_id": user, "nickname": f"u{user}"}}
