"""Forward / reverse handshakes, action answers, heartbeat, HTTP API."""

import aiohttp
import pytest
from conftest import GROUP, SELF_ID, base_scenario, records, wait_until


def fwd_target(token: str | None = "tok", **extra) -> dict:
    t = {"name": "fwd", "role": "forward", "listen": "127.0.0.1:0"}
    if token:
        t["token"] = token
    t.update(extra)
    return t


def rev_target(url: str, token: str | None = "tok", **extra) -> dict:
    t = {"name": "rev", "role": "reverse", "url": url, "reconnect": {"initial": "50ms", "max": "200ms"}}
    if token:
        t["token"] = token
    t.update(extra)
    return t


# --------------------------------------------------------------------------- forward


async def test_forward_rejects_missing_and_wrong_token(sessions):
    s = await sessions(base_scenario(), fwd_target())
    url = f"ws://127.0.0.1:{s.listen_port}/"
    async with aiohttp.ClientSession() as http:
        with pytest.raises(aiohttp.WSServerHandshakeError) as missing:
            await http.ws_connect(url)
        assert missing.value.status == 401
        with pytest.raises(aiohttp.WSServerHandshakeError) as wrong:
            await http.ws_connect(url, headers={"Authorization": "Bearer nope"})
        assert wrong.value.status == 403
        ws = await http.ws_connect(url + "?access_token=tok")
        await ws.close()
    assert [r["status"] for r in records(s, "auth_failed")] == [401, 403]


async def test_forward_handshake_lifecycle_and_actions(sessions, bridge_client):
    s = await sessions(base_scenario(), fwd_target())
    bot = await bridge_client(f"ws://127.0.0.1:{s.listen_port}/", token="tok")
    await wait_until(lambda: bot.of_type("meta_event", "lifecycle"))
    assert s.ready.is_set()
    lc = bot.of_type("meta_event", "lifecycle")[0]
    assert lc["self_id"] == SELF_ID and "echo" not in lc

    login = await bot.call("get_login_info", echo={"seq": 1, "tag": "x"})
    assert login["status"] == "ok" and login["retcode"] == 0
    assert login["data"]["user_id"] == SELF_ID
    assert login["echo"] == {"seq": 1, "tag": "x"}

    sent = await bot.call("send_group_msg", {"group_id": GROUP, "message": "hi"})
    assert sent["data"]["message_id"] == 1001

    unknown = await bot.call("no_such_action")
    assert unknown["status"] == "failed" and unknown["retcode"] == 1404

    # a frame without echo still gets an answer, without an echo key
    await bot.send("get_status")
    await wait_until(lambda: [r for r in records(s, "action") if r["action"] == "get_status"])
    actions = records(s, "action")
    assert [a["action"] for a in actions] == ["get_login_info", "send_group_msg", "no_such_action", "get_status"]
    assert actions[1]["message_id"] == 1001 and actions[1]["latency_ms"] is not None
    assert records(s, "connect")[0]["kind"] == "forward/"


async def test_forward_api_and_event_paths(sessions, bridge_client):
    s = await sessions(base_scenario(), fwd_target(token=None))
    api = await bridge_client(f"ws://127.0.0.1:{s.listen_port}/api")
    assert (await api.call("get_login_info"))["status"] == "ok"
    assert not s.ready.is_set()  # /api carries no events
    ev = await bridge_client(f"ws://127.0.0.1:{s.listen_port}/event")
    await wait_until(s.ready.is_set)
    await s.inject_event(s.scenario.events[0])
    await wait_until(lambda: ev.of_type("message"))
    assert api.of_type("message") == []


async def test_heartbeat_is_periodic(sessions, bridge_client):
    s = await sessions(base_scenario(heartbeat_interval="10s"), fwd_target(token=None), scale=0.005)
    bot = await bridge_client(f"ws://127.0.0.1:{s.listen_port}/")
    await wait_until(lambda: len(bot.of_type("meta_event", "heartbeat")) >= 3)
    hb = bot.of_type("meta_event", "heartbeat")[0]
    assert hb["interval"] == 10000 and hb["status"]["online"] is True and "echo" not in hb


async def test_http_api(sessions):
    s = await sessions(base_scenario(), fwd_target())
    base = f"http://127.0.0.1:{s.listen_port}"
    async with aiohttp.ClientSession() as http:
        async with http.post(f"{base}/send_group_msg", json={"group_id": GROUP, "message": "cron"}) as r:
            assert r.status == 401
        hdr = {"Authorization": "Bearer tok"}
        async with http.post(f"{base}/send_group_msg", json={"group_id": GROUP, "message": "cron"}, headers=hdr) as r:
            body = await r.json()
            assert r.status == 200 and body["status"] == "ok" and body["data"]["message_id"] == 1001
            assert "echo" not in body
        async with http.get(f"{base}/get_login_info?access_token=tok") as r:
            assert (await r.json())["data"]["user_id"] == SELF_ID
        async with http.post(f"{base}/nope", headers=hdr, json={}) as r:
            assert r.status == 404 and (await r.json())["retcode"] == 1404
        async with http.get(f"{base}/") as r:
            assert r.status == 200 and (await r.json())["stub"] == "onebot-stub"
    http_actions = [a for a in records(s, "action") if a["transport"] == "http"]
    assert [a["action"] for a in http_actions] == ["send_group_msg", "get_login_info", "nope"]


# --------------------------------------------------------------------------- reverse


async def test_reverse_handshake_headers_and_login(sessions, bridge_server):
    async def confirm_identity(bridge, frame):
        if frame.get("meta_event_type") == "lifecycle":
            return

    bridge = await bridge_server(token="tok", responder=confirm_identity)
    s = await sessions(base_scenario(), rev_target(bridge.url))
    await wait_until(lambda: bridge.connections == 1)
    hs = bridge.handshakes[0]
    assert hs["X-Self-ID"] == str(SELF_ID)
    assert hs["X-Client-Role"] == "Universal"
    assert hs["Authorization"] == "Bearer tok"
    assert "Origin" not in hs
    assert hs["User-Agent"].startswith("OneBot/11")
    # rays1d calls get_login_info right after accepting the connection
    login = await bridge.call("get_login_info", timeout=2)
    assert login["data"] == {"user_id": SELF_ID, "nickname": "MockBot"}
    await wait_until(lambda: bridge.of_type("meta_event", "lifecycle"))
    assert s.ready.is_set()


async def test_reverse_origin_header_is_rejected(sessions, bridge_server):
    bridge = await bridge_server(token="tok")
    s = await sessions(base_scenario(), rev_target(bridge.url, origin="http://evil"))
    await wait_until(lambda: len(records(s, "connect_failed")) >= 2)
    assert bridge.connections == 0 and set(bridge.rejected) == {403}
    assert records(s, "connect_failed")[0]["status"] == 403


async def test_reverse_wrong_token_is_rejected(sessions, bridge_server):
    bridge = await bridge_server(token="tok")
    s = await sessions(base_scenario(), rev_target(bridge.url, token_override="bad"))
    await wait_until(lambda: records(s, "connect_failed"))
    assert records(s, "connect_failed")[0]["status"] == 401


async def test_reverse_reconnects_after_server_drop(sessions, bridge_server):
    bridge = await bridge_server(token=None)
    s = await sessions(base_scenario(), rev_target(bridge.url, token=None))
    await wait_until(lambda: bridge.connections == 1)
    await bridge.drop_connection()
    await wait_until(lambda: bridge.connections == 2)
    assert len(records(s, "disconnect")) >= 1
    await wait_until(s.ready.is_set)


async def test_reverse_http_api_listener(sessions, bridge_server):
    bridge = await bridge_server(token=None)
    s = await sessions(base_scenario(), rev_target(bridge.url, token=None, http_listen="127.0.0.1:0"))
    async with aiohttp.ClientSession() as http:
        async with http.post(f"http://127.0.0.1:{s.listen_port}/send_private_msg", json={"user_id": 1, "message": "x"}) as r:
            assert (await r.json())["status"] == "ok"
        async with http.get(f"http://127.0.0.1:{s.listen_port}/") as r:
            # no websocket routes on the reverse target's HTTP listener
            assert r.status in (404, 405)
