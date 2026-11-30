import asyncio

import aiohttp
import pytest

from conftest import SELF_ID, group_msg, private_msg

AT_ME = {"type": "at", "data": {"qq": str(SELF_ID)}}


def text(t):
    return {"type": "text", "data": {"text": t}}


async def test_rejects_bad_token(bridge_env):
    _bridge, _backend, server = await bridge_env()
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.WSServerHandshakeError) as err:
            await session.ws_connect(server.make_url("/onebot/v11/ws"), headers={"Authorization": "Bearer nope"})
        assert err.value.status == 401
        with pytest.raises(aiohttp.WSServerHandshakeError):
            await session.ws_connect(server.make_url("/onebot/v11/ws"))
        # access_token query parameter is accepted too
        ws = await session.ws_connect(server.make_url("/onebot/v11/ws?access_token=tok"))
        await ws.close()


async def test_health_endpoints(bridge_env):
    _bridge, backend, server = await bridge_env()
    async with aiohttp.ClientSession() as session:
        assert (await session.get(server.make_url("/livez"))).status == 200
        assert (await session.get(server.make_url("/readyz"))).status == 200
        backend.ready = False
        assert (await session.get(server.make_url("/readyz"))).status == 503


async def test_login_info_on_connect(bridge_env, onebot):
    bridge, _backend, server = await bridge_env()
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    assert client.actions[0]["action"] == "get_login_info"
    assert "echo" in client.actions[0]
    await asyncio.sleep(0.05)
    assert bridge.self_id == SELF_ID and bridge.nickname == "大肥鱼"


async def test_private_message_round_trip(bridge_env, onebot):
    _bridge, backend, server = await bridge_env()
    client = await onebot(server)
    await client.event(private_msg(1, 20001, "你好"))
    sends = await client.wait_sends(1)
    assert sends[0]["action"] == "send_private_msg"
    assert sends[0]["params"]["user_id"] == 20001
    assert sends[0]["params"]["message"][-1]["data"]["text"].startswith("收到")
    assert backend.calls[0][0] == "qq-private-20001"
    assert backend.calls[0][1].startswith("[QQ 私聊]")


async def test_group_mention_replies_with_quote_and_unmentioned_is_context_only(bridge_env, onebot):
    _bridge, backend, server = await bridge_env()
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    await client.event(group_msg(11, 20002, [text("今天天气不错")]))
    await client.event(group_msg(12, 20003, [text("去公园吗")]))
    await asyncio.sleep(0.1)
    assert backend.calls == []  # un-@ messages never wake the model
    await client.event(group_msg(13, 20001, [AT_ME, text(" 你怎么看")]))
    sends = await client.wait_sends(1)
    params = sends[0]["params"]
    assert sends[0]["action"] == "send_group_msg" and params["group_id"] == 30003
    assert params["message"][0] == {"type": "reply", "data": {"id": "13"}}
    session_id, prompt = backend.calls[0]
    assert session_id == "qq-group-30003"
    assert "今天天气不错" in prompt and "去公园吗" in prompt and "你怎么看" in prompt
    # buffer drained: the next @ does not repeat old context
    await client.event(group_msg(14, 20001, [AT_ME, text(" 再说一次")]))
    await client.wait_sends(2)
    assert "今天天气不错" not in backend.calls[1][1]


async def test_ignore_mode_drops_unmentioned(bridge_env, onebot):
    _bridge, backend, server = await bridge_env(group_unmentioned="ignore")
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    await client.event(group_msg(11, 20002, [text("背景消息")]))
    await client.event(group_msg(12, 20001, [AT_ME, text(" hi")]))
    await client.wait_sends(1)
    assert "背景消息" not in backend.calls[0][1]


async def test_recall_removes_buffered_context(bridge_env, onebot):
    _bridge, backend, server = await bridge_env()
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    await client.event(group_msg(11, 20002, [text("说错了")]))
    await client.event({"post_type": "notice", "notice_type": "group_recall", "group_id": 30003, "user_id": 20002,
                        "operator_id": 20002, "message_id": 11, "time": 1, "self_id": SELF_ID})
    await client.event(group_msg(12, 20001, [AT_ME, text(" hi")]))
    await client.wait_sends(1)
    assert "说错了" not in backend.calls[0][1]


async def test_silent_reply_sends_nothing(bridge_env, onebot):
    _bridge, backend, server = await bridge_env()
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    await client.event(group_msg(11, 20001, [AT_ME, text(" [SILENT-ME]")]))
    await asyncio.sleep(0.2)
    assert len(backend.calls) == 1
    assert client.sends() == []


async def test_poke_on_self_is_addressed(bridge_env, onebot):
    _bridge, backend, server = await bridge_env()
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    poke = {"post_type": "notice", "notice_type": "notify", "sub_type": "poke", "time": 1, "self_id": SELF_ID,
            "user_id": 20001, "target_id": SELF_ID}
    await client.event({**poke, "target_id": 99999, "group_id": 30003})  # someone else poked: ignored
    await client.event({**poke, "group_id": 30003})
    await client.event(poke)  # private poke
    sends = await client.wait_sends(2)
    assert {s["action"] for s in sends} == {"send_group_msg", "send_private_msg"}
    assert all("戳了戳你" in prompt for _sid, prompt in backend.calls)
    assert len(backend.calls) == 2


async def test_cq_string_mentions_and_allowed_groups(bridge_env, onebot):
    _bridge, backend, server = await bridge_env(allowed_groups={30003})
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    await client.event(group_msg(11, 20001, f"[CQ:at,qq={SELF_ID}] 字符串格式", group=40004))  # not allowed
    await client.event(group_msg(12, 20001, f"[CQ:at,qq={SELF_ID}] 字符串格式"))
    sends = await client.wait_sends(1)
    await asyncio.sleep(0.1)
    assert len(sends) == 1 and sends[0]["params"]["group_id"] == 30003
    assert "字符串格式" in backend.calls[0][1]


async def test_turns_serialize_per_session(bridge_env, onebot):
    _bridge, backend, server = await bridge_env()
    backend.delay = 0.1
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    for i in range(3):
        await client.event(private_msg(20 + i, 20001, f"第{i}条"))
    sends = await client.wait_sends(3, timeout=5)
    texts = [s["params"]["message"][-1]["data"]["text"] for s in sends]
    assert texts == ["收到：u20001(20001): 第0条", "收到：u20001(20001): 第1条", "收到：u20001(20001): 第2条"]
