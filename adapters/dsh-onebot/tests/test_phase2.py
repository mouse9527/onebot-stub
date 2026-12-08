"""Phase 2: she judges un-@ group messages herself, duplicate events, send retries, and replies of
turns the bridge did not start (scheduled reminders) delivered to their chat."""

import asyncio

from conftest import SELF_ID, group_msg, private_msg

from dsh_onebot.activity import TurnTracker, bridge_reply
from dsh_onebot.bridge import Chat, event_key

AT_ME = {"type": "at", "data": {"qq": str(SELF_ID)}}


def text(t):
    return {"type": "text", "data": {"text": t}}


def ev(session_id, kind, data=None):
    return "session.event", {"sessionId": session_id, "event": {"type": kind, "data": data or {}}}


def user(text_, kind="user"):
    return {"id": "m", "role": "user", "content": [{"type": "text", "text": text_}], "source": {"kind": kind}}


def assistant(text_):
    return {"message": {"role": "assistant", "content": [{"type": "text", "text": text_}], "source": {"kind": "model"}}}


def turn_events(session_id, inputs, reply):
    out = [ev(session_id, "turn/start", {"turn": 1})]
    out += [ev(session_id, "user/message", m) for m in inputs]
    out += [ev(session_id, "assistant/message", assistant(reply)), ev(session_id, "turn/end", {"turn": 1, "reason": {"kind": "completed"}})]
    return out


REMINDER = "[SCHEDULE REMINDER]\nThis is a scheduled message from the user\nreminder_prompt_json: \"提醒阿明喝水\""


# ---------------------------------------------------------------------------- judge mode

async def test_judge_mode_she_decides_on_unmentioned_messages(bridge_env, onebot):
    _bridge, backend, server = await bridge_env(group_unmentioned="judge")
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    await client.event(group_msg(11, 20002, [text("今天天气不错")]))
    await client.event(group_msg(12, 20003, [text("去公园吗")]))
    await asyncio.sleep(0.4)
    # one batched turn for both, and she chose silence
    assert len(backend.calls) == 1
    sid, prompt = backend.calls[0]
    assert sid == "qq-group-30003" and "没有 @ 你" in prompt
    assert "今天天气不错" in prompt and "去公园吗" in prompt
    assert client.sends() == []
    await client.event(group_msg(13, 20003, [text("大肥鱼你觉得呢？")]))
    sends = await client.wait_sends(1)
    assert sends[0]["params"]["message"][0] == {"type": "reply", "data": {"id": "13"}}
    assert len(backend.calls) == 2 and "今天天气不错" not in backend.calls[1][1]


async def test_judge_mode_pending_batch_gets_its_own_turn_before_a_mention(bridge_env, onebot):
    _bridge, backend, server = await bridge_env(group_unmentioned="judge", judge_debounce=0.5)
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    await client.event(group_msg(11, 20003, [text("大肥鱼你觉得呢？")]))
    await client.event(group_msg(12, 20001, [AT_ME, text(" 你看呢")]))  # right behind it
    sends = await client.wait_sends(2)
    await asyncio.sleep(0.7)  # the debounce would have fired by now
    assert len(backend.calls) == 2
    assert "没有 @ 你" in backend.calls[0][1] and "大肥鱼你觉得呢" in backend.calls[0][1]
    assert "对你说: @你 你看呢" in backend.calls[1][1] and "大肥鱼你觉得呢" not in backend.calls[1][1]
    # each answer quotes the message it answers
    assert [s["params"]["message"][0]["data"]["id"] for s in sends] == ["11", "12"]


async def test_judge_mode_flushes_at_max_batch(bridge_env, onebot):
    _bridge, backend, server = await bridge_env(group_unmentioned="judge", judge_debounce=5.0, judge_max_batch=2)
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    await client.event(group_msg(11, 20002, [text("一")]))
    await client.event(group_msg(12, 20002, [text("二")]))
    await asyncio.sleep(0.2)
    assert len(backend.calls) == 1


# ---------------------------------------------------------------------------- duplicates

async def test_duplicate_event_is_handled_once(bridge_env, onebot):
    bridge, backend, server = await bridge_env()
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    frame = group_msg(21, 20001, [AT_ME, text(" 现在几点")])
    await client.event(frame)
    await client.event(dict(frame))
    await client.wait_sends(1)
    await asyncio.sleep(0.2)
    assert len(backend.calls) == 1 and len(client.sends()) == 1
    assert bridge.duplicates == 1
    # same message id at a different time (a restarted stub reusing ids) is a new message
    await client.event({**frame, "time": 2})
    await client.wait_sends(2)


def test_event_key_scope():
    a = group_msg(1, 20001, [text("x")])
    assert event_key(a) == event_key(dict(a))
    assert event_key(a) != event_key({**a, "time": 99})
    poke = {"post_type": "notice", "notice_type": "notify", "sub_type": "poke", "time": 5, "user_id": 1, "target_id": 2}
    assert event_key(poke) == event_key(dict(poke)) != event_key({**poke, "time": 6})


# ---------------------------------------------------------------------------- send retries

async def test_rejected_send_is_retried(bridge_env, onebot):
    bridge, _backend, server = await bridge_env()
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    client.fail_sends = 1
    await client.event(group_msg(31, 20001, [AT_ME, text(" 发不出去吗")]))
    sends = await client.wait_sends(1)
    attempts = [a for a in client.actions if a["action"] == "send_group_msg"]
    assert len(attempts) == 2 and attempts[0]["params"] == attempts[1]["params"] == sends[0]["params"]
    assert len(bridge.sent) == 1


async def test_retries_are_bounded(bridge_env, onebot):
    bridge, _backend, server = await bridge_env(send_retries=2)
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    client.fail_sends = 10
    await client.event(private_msg(32, 20001, "你好"))
    await asyncio.sleep(0.6)
    await bridge.drain_tasks()
    assert len([a for a in client.actions if a["action"] == "send_private_msg"]) == 3
    assert client.sends() == [] and bridge.sent == []


# ---------------------------------------------------------------------------- unsolicited turns

def test_tracker_classifies_turns():
    tracker = TurnTracker()

    def run(events):
        out = [tracker.feed(m, p) for m, p in events]
        return [o for o in out if o is not None]

    # a reminder turn
    done = run(turn_events("qq-group-1", [user(REMINDER, "schedule")], "阿明，该喝水了"))
    assert len(done) == 1 and done[0].reply == "阿明，该喝水了" and done[0].triggers == ("schedule",)
    # the bridge's own turn (runtime context does not count as input)
    assert run(turn_events("qq-group-1", [user("ctx", "runtime-context"), user("[QQ 群 1]\nx 对你说: hi")], "hi")) == []
    # a bridge prompt and a reminder consumed in one turn: the bridge run answers it
    assert run(turn_events("qq-group-1", [user("[QQ 私聊]\nx: hi"), user(REMINDER, "schedule")], "both")) == []
    # a turn without consumed input (e.g. goal continuation) is not forwarded
    assert run(turn_events("qq-group-1", [], "more")) == []
    # events of a turn that started before we were listening are ignored
    assert run(turn_events("qq-group-1", [user(REMINDER, "schedule")], "a")[1:]) == []
    # bare user/message data with a nested message also works
    nested = [ev("s", "turn/start"), ev("s", "user/message", {"message": user(REMINDER, "schedule")}),
              ev("s", "assistant/message", {"role": "assistant", "content": "plain"}), ev("s", "turn/end")]
    assert run(nested)[0].reply == "plain"


def test_bridge_reply_skips_a_trailing_reminder_turn():
    events = [p["event"] for _m, p in turn_events("s", [user("[QQ 私聊]\nx: hi")], "我的回答")]
    events += [p["event"] for _m, p in turn_events("s", [user(REMINDER, "schedule")], "提醒的回答")]
    assert bridge_reply(events, "提醒的回答").replies == ("我的回答",)
    assert bridge_reply([], "fallback").replies == ("fallback",)
    # silence of our own turn stays silence
    events = [p["event"] for _m, p in turn_events("s", [user("[QQ 私聊]\nx: hi")], "[SILENT]")]
    out = bridge_reply(events, "x")
    assert (out.last, out.replies) == ("[SILENT]", ())


def test_chat_from_session_id():
    assert Chat.from_session_id("qq-group-30003") == Chat("group", 30003)
    assert Chat.from_session_id("qq-private-20001") == Chat("private", 20001)
    assert Chat.from_session_id("1af07a14-subagent") is None


async def test_reminder_reply_is_delivered_to_its_chat(bridge_env, onebot):
    bridge, backend, server = await bridge_env()
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    for m, p in turn_events("qq-group-30003", [user(REMINDER, "schedule")], "@阿明 该喝水了"):
        bridge.on_runtime_event(m, p)
    for m, p in turn_events("qq-private-20001", [user(REMINDER, "schedule")], "该喝水了"):
        bridge.on_runtime_event(m, p)
    for m, p in turn_events("qq-private-20001", [user(REMINDER, "schedule")], "[SILENT]"):
        bridge.on_runtime_event(m, p)
    for m, p in turn_events("child-session", [user("subagent result", "subagent")], "x"):
        bridge.on_runtime_event(m, p)
    for m, p in turn_events("qq-group-30003", [user("[QQ 群 30003]\nx 对你说: hi")], "bridge turn"):
        bridge.on_runtime_event(m, p)
    sends = await client.wait_sends(2)
    await asyncio.sleep(0.2)
    assert len(client.sends()) == 2
    by_action = {s["action"]: s["params"] for s in sends}
    assert by_action["send_group_msg"] == {"group_id": 30003, "message": [{"type": "text", "data": {"text": "@阿明 该喝水了"}}]}
    assert by_action["send_private_msg"]["user_id"] == 20001
    assert backend.calls == []  # delivering a reminder never starts a turn


async def test_reminder_waits_for_the_onebot_connection(bridge_env, onebot):
    bridge, _backend, server = await bridge_env(send_wait=3.0)
    for m, p in turn_events("qq-private-20001", [user(REMINDER, "schedule")], "到点了"):
        bridge.on_runtime_event(m, p)
    await asyncio.sleep(0.3)  # fires while nobody is connected
    client = await onebot(server)
    sends = await client.wait_sends(1, timeout=4)
    assert sends[0]["params"]["message"][-1]["data"]["text"] == "到点了"


async def test_forwarding_can_be_disabled_and_respects_allowed_groups(bridge_env, onebot):
    bridge, _backend, server = await bridge_env(allowed_groups={40004})
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    for m, p in turn_events("qq-group-30003", [user(REMINDER, "schedule")], "不该发"):
        bridge.on_runtime_event(m, p)
    bridge.settings.forward_unsolicited = False
    for m, p in turn_events("qq-group-40004", [user(REMINDER, "schedule")], "也不该发"):
        bridge.on_runtime_event(m, p)
    await asyncio.sleep(0.3)
    assert client.sends() == []


async def test_runtime_restart_forgets_open_turns(bridge_env, onebot):
    bridge, _backend, server = await bridge_env()
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    events = turn_events("qq-private-20001", [user(REMINDER, "schedule")], "半截")
    for m, p in events[:2]:
        bridge.on_runtime_event(m, p)
    bridge.on_runtime_event("runtime.restarted", {"generation": 2})
    for m, p in events[2:]:
        bridge.on_runtime_event(m, p)
    await asyncio.sleep(0.2)
    assert client.sends() == []
