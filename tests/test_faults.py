"""Fault injection against live connections: failed / async / delayed / dropped answers,
closing on an action, timed disconnects and heartbeat pauses."""

import asyncio
import time

from conftest import GROUP, base_scenario, records, wait_until

from onebot_stub.config import parse_target
from onebot_stub.runner import ReplayRunner
from onebot_stub.scenario import parse_scenario

FAULTS = [
    {"match": {"action": "send_group_msg", "nth": 2}, "do": {"retcode": 1200, "message": "识别URL失败"}},
    {"match": {"action": "send_private_msg"}, "do": {"status": "async"}},
    {"match": {"action": "get_msg"}, "do": {"drop": True}},
    {"match": {"action": "get_group_info"}, "do": {"delay": "30s"}},
    {"match": {"action": "delete_msg"}, "do": {"close": True}},
]


def fwd() -> dict:
    return {"name": "fwd", "role": "forward", "listen": "127.0.0.1:0"}


async def test_action_faults(sessions, bridge_client):
    s = await sessions(base_scenario(faults=FAULTS), fwd(), scale=0.01)
    bot = await bridge_client(f"ws://127.0.0.1:{s.listen_port}/")

    first = await bot.call("send_group_msg", {"group_id": GROUP, "message": "a"})
    assert first["status"] == "ok"
    second = await bot.call("send_group_msg", {"group_id": GROUP, "message": "b"})
    assert second["status"] == "failed" and second["retcode"] == 1200 and second["message"] == "识别URL失败"
    third = await bot.call("send_group_msg", {"group_id": GROUP, "message": "c"})
    assert third["status"] == "ok"
    assert len([m for m in s.world.messages.values() if m.origin == "bot"]) == 2  # failed send not stored

    pm = await bot.call("send_private_msg", {"user_id": 1, "message": "x"})
    assert pm["status"] == "async" and pm["retcode"] == 1

    # delayed answer: 30 timeline seconds at scale 0.01 = 0.3 s
    t0 = time.monotonic()
    delayed = await bot.call("get_group_info", {"group_id": GROUP})
    assert delayed["status"] == "ok"
    assert time.monotonic() - t0 >= 0.25

    # dropped: recorded, never answered
    await bot.send("get_msg", {"message_id": 1001}, echo="drop-me")
    await wait_until(lambda: [r for r in records(s, "action") if r["action"] == "get_msg"])
    await asyncio.sleep(0.1)
    assert '"drop-me"' not in bot.responses
    rec = [r for r in records(s, "action") if r["action"] == "get_msg"][0]
    assert rec["response"] is None and rec["fault"] and rec["sent"] is False

    # close on action: the connection goes away
    await bot.send("delete_msg", {"message_id": 1001}, echo="close-me")
    await wait_until(lambda: bot.closed)
    await wait_until(lambda: not s.ready.is_set())
    faults = [r["fault"] for r in records(s, "action") if r["fault"]]
    assert len(faults) == 5


async def test_http_drop_returns_504(sessions):
    import aiohttp

    s = await sessions(base_scenario(faults=FAULTS), fwd())
    async with aiohttp.ClientSession() as http:
        async with http.post(f"http://127.0.0.1:{s.listen_port}/get_msg", json={"message_id": 1}) as r:
            assert r.status == 504


async def test_disconnect_fault_reverse_drops_events_then_recovers(bridge_server):
    bridge = await bridge_server(token=None)
    scenario = parse_scenario(
        base_scenario(
            heartbeat_interval="5s",
            faults=[{"at": "10s", "do": {"disconnect": {"for": "30s"}}}],
            events=[
                {"id": "before", "kind": "group_message", "text": "1", "at": "0s"},
                {"id": "during", "kind": "group_message", "text": "2", "at": "20s"},
                {"id": "after", "kind": "group_message", "text": "3", "at": "60s"},
            ],
        )
    )
    target = parse_target(
        {"name": "rev", "role": "reverse", "url": bridge.url, "reconnect": {"initial": "20ms", "max": "50ms"}}
    )
    runner = ReplayRunner(scenario, [target], time_scale=0.01, wait_ready=5, linger=0.1)
    recs = (await runner.run())["rev"]
    delivered = [r["id"] for r in recs if r["type"] == "event"]
    dropped = [(r["id"], r["reason"]) for r in recs if r["type"] == "event_dropped"]
    assert delivered == ["before", "after"]
    assert dropped == [("during", "blocked")]
    assert bridge.connections >= 2
    assert [r["kind"] for r in recs if r["type"] == "fault"] == ["disconnect"]
    texts = [f["message"][0]["data"]["text"] for f in bridge.of_type("message")]
    assert texts == ["1", "3"]


async def test_disconnect_fault_forward_refuses_reconnect(sessions, bridge_client):
    import aiohttp
    import pytest

    s = await sessions(base_scenario(), fwd(), scale=0.01)
    bot = await bridge_client(f"ws://127.0.0.1:{s.listen_port}/")
    await wait_until(s.ready.is_set)
    await s.disconnect_for(50, "manual")  # 0.5 s real
    await wait_until(lambda: bot.closed)
    async with aiohttp.ClientSession() as http:
        with pytest.raises(aiohttp.WSServerHandshakeError) as info:
            await http.ws_connect(f"ws://127.0.0.1:{s.listen_port}/")
        assert info.value.status == 503
        await asyncio.sleep(0.6)
        ws = await http.ws_connect(f"ws://127.0.0.1:{s.listen_port}/")
        await wait_until(s.ready.is_set)
        await ws.close()
    assert records(s, "connect_refused")


async def test_stop_heartbeat_fault(sessions, bridge_client):
    s = await sessions(base_scenario(heartbeat_interval="10s"), fwd(), scale=0.005)  # 50 ms heartbeats
    bot = await bridge_client(f"ws://127.0.0.1:{s.listen_port}/")
    await wait_until(lambda: len(bot.of_type("meta_event", "heartbeat")) >= 2)
    s.stop_heartbeat_for(100, "pause")  # 0.5 s real
    await asyncio.sleep(0.06)
    paused_at = len(bot.of_type("meta_event", "heartbeat"))
    await asyncio.sleep(0.3)
    assert len(bot.of_type("meta_event", "heartbeat")) == paused_at
    await wait_until(lambda: len(bot.of_type("meta_event", "heartbeat")) > paused_at, timeout=3)
    assert records(s, "fault")[0]["kind"] == "stop_heartbeat"


async def test_lifecycle_delay_and_disable(sessions, bridge_client):
    s = await sessions(base_scenario(connection={"lifecycle_delay": "30s"}), fwd(), scale=0.01)
    bot = await bridge_client(f"ws://127.0.0.1:{s.listen_port}/")
    await asyncio.sleep(0.1)
    assert bot.of_type("meta_event", "lifecycle") == []
    await wait_until(lambda: bot.of_type("meta_event", "lifecycle"), timeout=3)

    s2 = await sessions(base_scenario(connection={"lifecycle": False}), {**fwd(), "name": "f2"}, scale=0.01)
    bot2 = await bridge_client(f"ws://127.0.0.1:{s2.listen_port}/")
    await asyncio.sleep(0.2)
    assert bot2.of_type("meta_event", "lifecycle") == []


async def test_delayed_answer_cut_short_by_shutdown_keeps_the_action(bridge_server):
    """A send whose delayed answer outlives the run is still recorded (and graded as a reply)."""
    from onebot_stub.report import HIT, analyze

    async def answer(bridge, frame):
        if frame.get("post_type") == "message":
            await bridge.send("send_group_msg", {"group_id": frame["group_id"], "message": "收到"}, echo="late")

    bridge = await bridge_server(token=None, responder=answer)
    scenario = parse_scenario(
        base_scenario(
            faults=[{"match": {"action": "send_group_msg"}, "do": {"delay": "60s"}}],  # 0.6 s real at 0.01
            events=[{"id": "ask", "kind": "group_message", "text": "在吗", "should_reply": True, "at": "0s"}],
        )
    )
    target = parse_target({"name": "rev", "role": "reverse", "url": bridge.url, "reconnect": {"initial": "20ms"}})
    runner = ReplayRunner(scenario, [target], time_scale=0.01, wait_ready=5, linger=0.2)  # linger < delay
    recs = (await runner.run())["rev"]

    actions = [r for r in recs if r["type"] == "action" and r["action"] == "send_group_msg"]
    assert len(actions) == 1
    act = actions[0]
    assert act["deferred"] is True and act["sent"] is None and act["fault"]
    assert act["response"]["status"] == "ok" and act["response"]["echo"] == "late"
    results = [r for r in recs if r["type"] == "action_result"]
    assert [(r["seq"], r["sent"], r["cancelled"]) for r in results] == [(act["seq"], False, True)]
    end = [i for i, r in enumerate(recs) if r["type"] == "session_end"]
    assert end and recs.index(results[0]) < end[0]
    assert '"late"' not in bridge.responses  # the answer itself never went out

    rep = analyze(recs)
    assert [e.verdict for e in rep.events] == [HIT]
    assert rep.summary()["faults_applied"] == 1


async def test_delayed_answer_delivered_records_result(sessions, bridge_client):
    s = await sessions(base_scenario(faults=[{"match": {"action": "get_group_info"}, "do": {"delay": "10s"}}]), fwd(),
                       scale=0.01)
    bot = await bridge_client(f"ws://127.0.0.1:{s.listen_port}/")
    resp = await bot.call("get_group_info", {"group_id": GROUP}, echo="g1")
    assert resp["status"] == "ok"
    await wait_until(lambda: records(s, "action_result"))
    act = records(s, "action")[0]
    res = records(s, "action_result")[0]
    assert act["deferred"] is True and act["latency_ms"] is None
    assert res["seq"] == act["seq"] and res["sent"] is True and res["cancelled"] is None and res["latency_ms"] >= 90
