"""DshBackend run deadline: a timed-out run is really stopped before the Session is used again.

The dsh runtime is replaced by a fake ``DeepSeekHarness`` whose ``close()`` fails every pending
run with ``TransportClosedError``, exactly like the SDK does when the runtime process goes away.
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from types import SimpleNamespace

import deepseek_harness
import pytest
from aiohttp.test_utils import TestServer
from deepseek_harness.errors import JsonRpcError, TransportClosedError

from conftest import make_settings, private_msg
from dsh_onebot.backend import DshBackend
from dsh_onebot.bridge import Bridge
from dsh_onebot.config import DEFAULT_FALLBACK_TEXT


class FakeRuntime:
    """Shared record of every fake runtime process and every run on them."""

    def __init__(self) -> None:
        self.harnesses: list[FakeHarness] = []
        self.lock = threading.Lock()
        self.active: dict[str, int] = {}
        self.max_active: dict[str, int] = {}
        self.events: list[tuple[str, str, int]] = []  # (start|end, text, harness index)


class FakeSubscription:
    def __init__(self) -> None:
        self.queue: queue.Queue = queue.Queue()
        self.closed = False

    def next(self, timeout_seconds=None):
        try:
            item = self.queue.get(timeout=timeout_seconds)
        except queue.Empty as exc:
            raise TimeoutError("timed out waiting for an SDK notification") from exc
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


class FakeClient:
    """The SDK client's notification fan-out: every subscriber gets every notification."""

    def __init__(self) -> None:
        self.subscriptions: list[FakeSubscription] = []

    def subscribe_notifications(self, notification_filter=None) -> FakeSubscription:
        sub = FakeSubscription()
        self.subscriptions.append(sub)
        return sub

    def notify(self, method: str, payload: dict) -> None:
        for sub in self.subscriptions:
            sub.queue.put(SimpleNamespace(method=method, payload=payload))

    def fail(self) -> None:
        for sub in self.subscriptions:
            sub.queue.put(TransportClosedError("DeepSeek Harness runtime closed"))


class FakeHarness:
    runtime: FakeRuntime

    def __init__(self, config) -> None:
        self.config = config
        self.closed = threading.Event()
        self.client = FakeClient()
        with self.runtime.lock:
            self.index = len(self.runtime.harnesses)
            self.runtime.harnesses.append(self)

    def start(self) -> None:
        pass

    def close(self) -> None:
        self.closed.set()
        self.client.fail()

    def resume_session(self, session_id: str):
        raise JsonRpcError(-32000, f"no session {session_id}")

    def start_session(self, session_id: str):
        return FakeSession(self, session_id)


class FakeSession:
    def __init__(self, harness: FakeHarness, session_id: str) -> None:
        self.harness = harness
        self.id = session_id

    def _closed_error(self) -> TransportClosedError:
        return TransportClosedError("DeepSeek Harness runtime closed")

    def run(self, text: str):
        rt = self.harness.runtime
        with rt.lock:
            rt.active[self.id] = rt.active.get(self.id, 0) + 1
            rt.max_active[self.id] = max(rt.max_active.get(self.id, 0), rt.active[self.id])
            rt.events.append(("start", text, self.harness.index))
        try:
            if self.harness.closed.is_set():
                raise self._closed_error()
            if "HANG" in text:  # a model / MCP call that never returns on its own
                self.harness.closed.wait(30)
                raise self._closed_error()
            if "BLOCK-FIRST" in text and self.harness.index == 0:  # slow only on the first runtime
                self.harness.closed.wait(30)
                raise self._closed_error()
            if "LATE" in text:  # ignores the shutdown and still answers, after the deadline
                time.sleep(float(text.rsplit(" ", 1)[-1]))
            if "ANSWER-THEN-ERROR" in text:  # M-668: a step answer, then the next step's requests fail
                def message(body):
                    return {"role": "assistant", "content": [{"type": "text", "text": body}]}
                events = [
                    {"type": "turn/start", "data": {"turn": 1}},
                    {"type": "user/message", "data": {"message": {"role": "user", "source": {"kind": "user"},
                                                                  "content": [{"type": "text", "text": text}]}}},
                    {"type": "assistant/message", "data": {"message": message("汇总写好了")}},
                    {"type": "user/message", "data": {"message": {"role": "user", "source": {"kind": "subagent-settled"},
                                                                  "content": [{"type": "text", "text": "finished"}]}}},
                    {"type": "assistant/attempt", "data": {"turn": 1, "step": 2}},
                    {"type": "turn/end", "data": {"turn": 1, "reason": {"kind": "error", "error": {"code": "503"}}}},
                ]
                return SimpleNamespace(final_response="LLM error: 503", finish_reason="error", events=events)
            return SimpleNamespace(final_response=f"收到：{text.strip().splitlines()[-1][-20:]}",
                                   finish_reason="completed")
        finally:
            with rt.lock:
                rt.active[self.id] -= 1
                rt.events.append(("end", text, self.harness.index))


@pytest.fixture
def runtime(monkeypatch):
    rt = FakeRuntime()
    monkeypatch.setattr(FakeHarness, "runtime", rt, raising=False)
    monkeypatch.setattr(deepseek_harness, "DeepSeekHarness", FakeHarness)
    return rt


@pytest.fixture
async def backend_factory(tmp_path):
    made: list[DshBackend] = []

    async def make(run_timeout: float, abort_grace: float = 10.0) -> DshBackend:
        settings = make_settings(dsh_home=str(tmp_path / "home"), workspace=str(tmp_path / "ws"),
                                 run_timeout=run_timeout)
        backend = DshBackend(settings)
        backend.abort_grace = abort_grace
        await backend.start()
        made.append(backend)
        return backend

    yield make
    for b in made:
        await b.close()


def ends_before_start(events, first: str, second: str) -> bool:
    end = next(i for i, e in enumerate(events) if e[0] == "end" and first in e[1])
    start = next(i for i, e in enumerate(events) if e[0] == "start" and second in e[1])
    return end < start


async def test_timeout_stops_the_run_before_returning(runtime, backend_factory):
    backend = await backend_factory(run_timeout=0.3)
    with pytest.raises(asyncio.TimeoutError):
        await backend.run("qq-private-1", "HANG")
    # The runtime that ran it was shut down and replaced, and the worker already returned.
    assert runtime.harnesses[0].closed.is_set() and len(runtime.harnesses) == 2
    assert runtime.active["qq-private-1"] == 0
    assert backend.ready is True
    out = await backend.run("qq-private-1", "第二条")
    assert out.final_response == "收到：第二条"
    assert runtime.events[-1] == ("end", "第二条", 1)
    assert runtime.max_active["qq-private-1"] == 1


async def test_late_result_is_discarded(runtime, backend_factory):
    backend = await backend_factory(run_timeout=0.2)
    with pytest.raises(asyncio.TimeoutError):
        await backend.run("qq-private-1", "LATE 0.5")
    # backend.run waited for the worker, which answered after the deadline: nothing is left running.
    assert runtime.active["qq-private-1"] == 0
    assert ("end", "LATE 0.5", 0) in runtime.events


async def test_other_sessions_in_flight_are_retried_once_on_the_new_runtime(runtime, backend_factory):
    backend = await backend_factory(run_timeout=1.0)
    hung = asyncio.ensure_future(backend.run("qq-group-1", "HANG"))
    await asyncio.sleep(0.5)  # well inside the hung run's 1s deadline, with 0.5s to spare on its own
    other = asyncio.ensure_future(backend.run("qq-private-2", "BLOCK-FIRST 你好"))
    with pytest.raises(asyncio.TimeoutError):
        await hung
    out = await asyncio.wait_for(other, 5)
    assert out.final_response.endswith("你好")
    # Exactly one restart: the aborted run is not retried and the other run did not restart again.
    assert len(runtime.harnesses) == 2
    assert [e for e in runtime.events if e[1] == "HANG"] == [("start", "HANG", 0), ("end", "HANG", 0)]


async def test_worker_outliving_grace_keeps_session_serial(runtime, backend_factory):
    backend = await backend_factory(run_timeout=0.2, abort_grace=0.1)
    with pytest.raises(asyncio.TimeoutError):
        await backend.run("qq-private-1", "LATE 0.8")
    assert backend.ready is False  # reported via /readyz
    out = await backend.run("qq-private-1", "第二条")
    assert out.final_response == "收到：第二条"
    assert ends_before_start(runtime.events, "LATE", "第二条")
    assert runtime.max_active["qq-private-1"] == 1
    assert backend.ready is True  # back once the straggler ended


async def test_bridge_timeout_then_next_message_on_same_session(runtime, backend_factory, onebot):
    backend = await backend_factory(run_timeout=0.3)
    bridge = Bridge(backend.settings, backend)
    server = TestServer(bridge.server.app(), host="127.0.0.1")
    await server.start_server()
    client = None
    try:
        client = await onebot(server)
        await asyncio.wait_for(client.got_action.wait(), 3)
        await client.event(private_msg(1, 20001, "HANG"))
        await client.event(private_msg(2, 20001, "第二条"))  # right behind the slow one
        sends = await client.wait_sends(2, timeout=5)
        await asyncio.sleep(0.2)
        # the timed-out turn never answers itself, not even late: she says the fallback text instead (M-656)
        texts = sorted(s["params"]["message"][-1]["data"]["text"] for s in client.sends())
        assert len(sends) == 2 and len(texts) == 2
        assert texts[0] == DEFAULT_FALLBACK_TEXT and texts[1].endswith("第二条")
        assert ends_before_start(runtime.events, "HANG", "第二条")
        assert runtime.max_active["qq-private-20001"] == 1
        assert len(runtime.harnesses) == 2
    finally:
        await bridge.drain_tasks()
        if client is not None:  # disconnect first, or the server's graceful shutdown waits on the open WS
            await client.close()
        await server.close()


async def test_notifications_reach_listeners_per_runtime(runtime, backend_factory):
    backend = await backend_factory(run_timeout=0.3)
    got: list[tuple[str, dict]] = []
    backend.add_listener(lambda m, p: got.append((m, p)))
    first = runtime.harnesses[0]
    assert first.client.subscriptions, "subscribed before the runtime started"
    first.client.notify("session.event", {"sessionId": "qq-group-1", "event": {"type": "turn/start"}})
    for _ in range(100):
        if got:
            break
        await asyncio.sleep(0.01)
    assert got == [("session.event", {"sessionId": "qq-group-1", "event": {"type": "turn/start"}})]
    # a restart closes the old subscription and announces the new runtime
    with pytest.raises(asyncio.TimeoutError):
        await backend.run("qq-private-1", "HANG")
    assert first.client.subscriptions[0].closed
    assert ("runtime.restarted", {"generation": 2}) in got
    runtime.harnesses[1].client.notify("session.status", {"sessionId": "x", "status": "idle"})
    for _ in range(100):
        if got[-1][0] == "session.status":
            break
        await asyncio.sleep(0.01)
    assert got[-1] == ("session.status", {"sessionId": "x", "status": "idle"})


async def test_failed_run_reports_the_answers_completed_before_the_failing_step(runtime, backend_factory):
    """M-668: the SDK's text of a finish=error run is a diagnostic; the completed step answer is kept apart."""
    backend = await backend_factory(run_timeout=5)
    outcome = await backend.run("qq-private-1", "[QQ 私聊]\nANSWER-THEN-ERROR")
    assert outcome.finish_reason == "error"
    assert outcome.answered == ("汇总写好了",)
    assert "LLM error" not in "".join(outcome.answered)
    plain = await backend.run("qq-private-1", "[QQ 私聊]\nhello")
    assert plain.answered in (None, ())  # no turn structure: nothing counts as completed
