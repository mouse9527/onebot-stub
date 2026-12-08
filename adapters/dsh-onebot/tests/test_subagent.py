"""M-668: a turn that answers more than once — the subagent summary must not be swallowed by a later [SILENT].

dsh 0.2.3-alpha.3 splices input that arrives while a turn runs into its next step. A subagent that reports
through ``send_message`` reaches the parent as an ``agent-message``; its "finished" notice
(``subagent-settled``) follows as a separate input. She writes the summary in one step and answers the
notice with ``[SILENT]`` in the next; the event shapes below are the ones of that ai-poc run (M-656).
"""

import asyncio
import importlib.util
import json
from pathlib import Path

from conftest import SELF_ID, group_msg, private_msg

from dsh_onebot.activity import TurnTracker, bridge_reply, has_tool_call

AT_ME = {"type": "at", "data": {"qq": str(SELF_ID)}}
PROMPT = "[QQ 私聊]\n阿明(20001): 请用 subagent 工具派一个子 agent 去想三个点子，等它回来后你汇总一下告诉我。"
SUMMARY = "搞定，子 agent 给了三个：野餐拼盘交换、公园寻宝拍照赛、飞盘 + 落日散步🐟"


def user(text_, kind="user"):
    return {"id": "m", "role": "user", "content": [{"type": "text", "text": text_}], "source": {"kind": kind}}


def say(text_=None, tool=None, reasoning=None):
    """An assistant/message event's data: optional reasoning, text and one tool call (as dsh logs them)."""
    content = []
    if reasoning:
        content.append({"type": "reasoning", "text": reasoning})
    if text_ is not None:
        content.append({"type": "text", "text": text_})
    if tool:
        content.append({"type": "tool-call", "id": f"call_{tool}", "name": tool, "arguments": "{}"})
    return {"turn": 1, "step": 1, "message": {"role": "assistant", "content": content, "source": {"kind": "model"}}}


def tool_result(text_):
    return {"turn": 1, "step": 1, "message": {"role": "tool", "content": [{"type": "text", "text": text_}],
                                              "source": {"kind": "tool"}}}


def event(kind, data=None):
    return {"type": kind, "data": data or {}}


def turn(*body):
    return [event("turn/start", {"turn": 1}), *body, event("turn/end", {"turn": 1, "reason": {"kind": "completed"}})]


RELAY = user("Agent agent-2 sent a message: 1. 野餐拼盘交换 2. 公园寻宝拍照赛 3. 飞盘 + 落日散步", "agent-message")
SETTLED = user("Background subagent agent-2 finished and will do no further work unless you send it more.",
               "subagent-settled")


def subagent_turn(after_notice="[SILENT]"):
    """The ai-poc 18:43 turn: spawn, wait, relay -> summary, settled notice -> ``after_notice``."""
    return turn(
        event("user/message", user(PROMPT)),
        event("user/message", user("<system-reminder>Time sampled ...</system-reminder>", "time-context")),
        event("assistant/message", say(tool="subagent")),
        event("tool/result", tool_result("started subagent agent-2")),
        event("assistant/message", say(tool="wait_agent")),
        event("tool/result", tool_result('{"timedOut":false}')),
        event("user/message", RELAY),
        event("assistant/message", say(SUMMARY, reasoning="Summarize.")),
        event("user/message", SETTLED),
        event("assistant/message", say(after_notice, reasoning="Already answered.")),
    )


# ---------------------------------------------------------------------------- what a turn said

def test_summary_survives_a_silent_answer_to_the_finished_notice():
    out = bridge_reply(subagent_turn(), "[SILENT]")  # the SDK's final_response is the last text
    assert out.last == "[SILENT]"
    assert out.replies == (SUMMARY,)


def test_rc2_shape_one_notice_one_step_still_works():
    events = turn(
        event("user/message", user(PROMPT)),
        event("assistant/message", say(tool="subagent")),
        event("tool/result", tool_result("started subagent agent-1")),
        event("assistant/message", say(tool="wait_agent")),
        event("tool/result", tool_result('{"timedOut":false}')),
        event("user/message", user("Background subagent agent-1 finished ... Its closing message: ...", "subagent-settled")),
        event("assistant/message", say(SUMMARY)),
    )
    assert bridge_reply(events, SUMMARY).replies == (SUMMARY,)


def test_a_repeated_summary_is_sent_once():
    assert bridge_reply(subagent_turn(after_notice=SUMMARY), SUMMARY).replies == (SUMMARY,)


def test_two_different_answers_of_one_turn_are_both_sent_in_order():
    events = turn(
        event("user/message", user(PROMPT)),
        event("assistant/message", say("先回答你")),
        event("user/message", user("[SCHEDULE REMINDER]\n提醒阿明喝水", "schedule")),
        event("assistant/message", say("阿明，该喝水了")),
    )
    assert bridge_reply(events, "阿明，该喝水了").replies == ("先回答你", "阿明，该喝水了")


def test_deliberate_silence_stays_silence():
    # plain [SILENT]
    out = bridge_reply(turn(event("user/message", user(PROMPT)), event("assistant/message", say("[SILENT]"))), "[SILENT]")
    assert (out.last, out.replies) == ("[SILENT]", ())
    # text that only accompanies a tool call is narration, not an answer: silence after it stays silence
    events = turn(
        event("user/message", user(PROMPT)),
        event("assistant/message", say("我查一下记忆", tool="memory_search")),
        event("tool/result", tool_result("nothing")),
        event("assistant/message", say("[SILENT]")),
    )
    assert bridge_reply(events, "[SILENT]").replies == ()
    # every step silent (a notice after a silent answer)
    events = turn(event("user/message", user(PROMPT)), event("assistant/message", say("[SILENT]")),
                  event("user/message", SETTLED), event("assistant/message", say("[SILENT]")))
    assert bridge_reply(events, "[SILENT]").replies == ()


def test_turn_without_a_step_answer_falls_back_to_its_last_text():
    events = turn(event("user/message", user(PROMPT)), event("assistant/message", say("还在想", tool="subagent")))
    assert bridge_reply(events, "还在想").replies == ("还在想",)
    assert bridge_reply([], "[SILENT]").replies == ()


def test_has_tool_call():
    assert has_tool_call(say(tool="subagent")["message"])
    assert has_tool_call({"role": "assistant", "content": "x", "tool_calls": [{"id": "1"}]})
    assert not has_tool_call(say("hi")["message"])
    assert not has_tool_call({"role": "assistant", "content": "plain"})


def test_unsolicited_turn_keeps_an_answer_before_a_silent_notice():
    tracker = TurnTracker()
    events = turn(
        event("user/message", user("[SCHEDULE REMINDER]\n提醒阿明喝水", "schedule")),
        event("assistant/message", say("阿明，该喝水了")),
        event("user/message", SETTLED),
        event("assistant/message", say("[SILENT]")),
    )
    done = [d for e in events if (d := tracker.feed("session.event", {"sessionId": "qq-private-20001", "event": e}))]
    assert len(done) == 1
    assert done[0].reply == "[SILENT]" and done[0].replies == ("阿明，该喝水了",)
    assert done[0].triggers == ("schedule", "subagent-settled")


# ---------------------------------------------------------------------------- a later step fails (finish=error)

def failed_turn(*body):
    """A turn whose last step ran out of dsh's request retries: assistant/attempt, then turn/end kind=error."""
    return [event("turn/start", {"turn": 1}), *body, event("assistant/attempt", {"turn": 1, "step": 4}),
            event("turn/end", {"turn": 1, "reason": {"kind": "error", "error": {"message": "503", "code": "503"}}})]


def test_summary_completed_before_a_failing_step_is_kept():
    events = failed_turn(
        event("user/message", user(PROMPT)),
        event("assistant/message", say(tool="subagent")),
        event("tool/result", tool_result("started subagent agent-2")),
        event("assistant/message", say(tool="wait_agent")),
        event("tool/result", tool_result('{"timedOut":false}')),
        event("user/message", RELAY),
        event("assistant/message", say(SUMMARY, reasoning="Summarize.")),
        event("user/message", SETTLED),
    )
    out = bridge_reply(events, "LLM error: 503")
    assert out.answered == (SUMMARY,)


def test_failed_turn_without_a_completed_answer_keeps_nothing():
    # narration next to a tool call is not an answer: a failed turn after it has said nothing
    events = failed_turn(event("user/message", user(PROMPT)), event("assistant/message", say("我想想", tool="subagent")),
                         event("tool/result", tool_result("started")))
    out = bridge_reply(events, "LLM error: 503")
    assert out.answered == ()
    # a failed turn that answered only [SILENT] before has nothing to send either
    events = failed_turn(event("user/message", user(PROMPT)), event("assistant/message", say("[SILENT]")),
                         event("user/message", SETTLED))
    assert bridge_reply(events, "LLM error: 503").answered == ()
    # without turn structure the SDK's text of a failed run is a diagnostic, never an answer
    assert bridge_reply([], "LLM error: 503").answered == ()


def test_failed_unsolicited_turn_forwards_only_completed_answers():
    tracker = TurnTracker()

    def feed(events):
        return [d for e in events if (d := tracker.feed("session.event", {"sessionId": "qq-private-20001", "event": e}))]

    reminder = user("[SCHEDULE REMINDER]\n提醒阿明喝水", "schedule")
    done = feed(failed_turn(event("user/message", reminder), event("assistant/message", say("阿明，该喝水了")),
                            event("user/message", SETTLED)))
    assert done[0].replies == ("阿明，该喝水了",)
    done = feed(failed_turn(event("user/message", reminder), event("assistant/message", say("我查一下", tool="memory_search")),
                            event("tool/result", tool_result("nothing"))))
    assert done[0].replies == ()  # the narration of a tool call is not forwarded


# ---------------------------------------------------------------------------- the bridge sends it, once

async def connected(bridge_env, onebot, **overrides):
    bridge, backend, server = await bridge_env(**overrides)
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    return bridge, backend, server, client


def texts(sends):
    return [s["params"]["message"][-1]["data"]["text"] for s in sends]


async def test_bridge_sends_the_summary_once(bridge_env, onebot, caplog):
    caplog.set_level("INFO")
    bridge, _backend, _server, client = await connected(bridge_env, onebot)
    await client.event(private_msg(1, 20001, "[SUBAGENT-ME] 派个子 agent 想点子"))
    sends = await client.wait_sends(1)
    await asyncio.sleep(0.2)
    assert texts(client.sends()) == ["汇总：三个公园点子"]
    assert sends[0]["params"]["user_id"] == 20001
    assert any("her last step was silent" in r.getMessage() for r in caplog.records)
    page = bridge.metrics.render().splitlines()
    assert 'dsh_onebot_turns_total{kind="private",outcome="replied"} 1' in page
    assert 'dsh_onebot_sends_total{result="ok"} 1' in page


async def test_bridge_sends_every_answer_in_order_and_quotes_only_the_first(bridge_env, onebot):
    _bridge, _backend, _server, client = await connected(bridge_env, onebot)
    await client.event(group_msg(77, 20001, [AT_ME, {"type": "text", "data": {"text": " [TWO-ANSWERS] hi"}}]))
    await client.wait_sends(2)
    await asyncio.sleep(0.2)
    sends = client.sends()
    assert texts(sends) == ["第一句", "第二句"]
    assert sends[0]["params"]["message"][0] == {"type": "reply", "data": {"id": "77"}}
    assert sends[1]["params"]["message"][0]["type"] == "text"


async def test_plain_silence_still_sends_nothing(bridge_env, onebot):
    _bridge, backend, _server, client = await connected(bridge_env, onebot)
    await client.event(private_msg(2, 20001, "[SILENT-ME] 嗯"))
    await asyncio.sleep(0.3)
    assert backend.calls and client.sends() == []


async def test_unsolicited_turn_with_a_silent_notice_is_still_forwarded(bridge_env, onebot):
    bridge, _backend, _server, client = await connected(bridge_env, onebot)
    events = turn(
        event("user/message", user("[SCHEDULE REMINDER]\n提醒阿明喝水", "schedule")),
        event("assistant/message", say("阿明，该喝水了")),
        event("user/message", SETTLED),
        event("assistant/message", say("[SILENT]")),
    )
    for e in events:
        bridge.on_runtime_event("session.event", {"sessionId": "qq-private-20001", "event": e})
    await client.wait_sends(1)
    await asyncio.sleep(0.2)
    assert texts(client.sends()) == ["阿明，该喝水了"]


async def test_shadow_mode_records_the_summary_and_sends_nothing(bridge_env, onebot, tmp_path):
    log_path = tmp_path / "shadow.jsonl"
    _bridge, _backend, _server, client = await connected(bridge_env, onebot, shadow=True, shadow_log=str(log_path))
    await client.event(private_msg(3, 20001, "[SUBAGENT-ME] 派个子 agent 想点子"))
    await client.event(private_msg(4, 20001, "[TWO-ANSWERS] 再来"))
    await asyncio.sleep(0.5)
    assert client.sends() == []
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [(r["decision"], r["draft"], r.get("part")) for r in records] == [
        ("speak", "汇总：三个公园点子", None), ("speak", "第一句", "1/2"), ("speak", "第二句", "2/2")]


async def test_summary_then_failing_step_is_sent_once_without_retry_or_fallback(bridge_env, onebot, caplog):
    """Review of PR #8: the summary is written, the step answering the "finished" notice fails (finish=error)."""
    caplog.set_level("INFO")
    bridge, backend, _server, client = await connected(bridge_env, onebot)
    await client.event(private_msg(5, 20001, "[SUBAGENT-THEN-ERROR] 派个子 agent 想点子"))
    await client.wait_sends(1)
    await asyncio.sleep(0.3)
    await bridge.drain_tasks()
    assert texts(client.sends()) == ["汇总：三个公园点子"]  # once, and not the fallback text
    assert len(backend.calls) == 1  # no delayed retry
    assert any("after 1 completed answer(s); sending them" in r.getMessage() for r in caplog.records)
    page = bridge.metrics.render().splitlines()
    assert 'dsh_onebot_turns_total{kind="private",outcome="error"} 1' in page  # the failure stays visible
    assert not any(line.startswith("dsh_onebot_fallbacks_total ") and not line.endswith(" 0") for line in page)
    assert not any(line.startswith("dsh_onebot_fail_retries_total") for line in page)
    assert 'dsh_onebot_chat_pending{chat="qq-private-20001"} 0' in page


async def test_summary_then_failing_step_in_a_group_is_quoted_once(bridge_env, onebot):
    bridge, backend, _server, client = await connected(bridge_env, onebot)
    await client.event(group_msg(78, 20001, [AT_ME, {"type": "text", "data": {"text": " [SUBAGENT-THEN-ERROR] hi"}}]))
    await client.wait_sends(1)
    await asyncio.sleep(0.3)
    await bridge.drain_tasks()
    sends = client.sends()
    assert texts(sends) == ["汇总：三个公园点子"] and len(backend.calls) == 1
    assert sends[0]["params"]["message"][0] == {"type": "reply", "data": {"id": "78"}}


async def test_unaddressed_judge_turn_that_answered_before_failing_is_not_silenced(bridge_env, onebot):
    bridge, backend, _server, client = await connected(bridge_env, onebot, group_unmentioned="judge")
    await client.event(group_msg(79, 20002, [{"type": "text", "data": {"text": "[SUBAGENT-THEN-ERROR] 大家好"}}]))
    await client.wait_sends(1)
    await asyncio.sleep(0.3)
    await bridge.drain_tasks()
    assert texts(client.sends()) == ["汇总：三个公园点子"] and len(backend.calls) == 1


async def test_retry_that_answers_before_failing_sends_that_answer_not_the_fallback(bridge_env, onebot):
    bridge, backend, _server, client = await connected(bridge_env, onebot)
    await client.event(private_msg(6, 20001, "[FAIL-THEN-PARTIAL] 在吗"))
    await client.wait_sends(1)
    await asyncio.sleep(0.3)
    await bridge.drain_tasks()
    assert len(backend.calls) == 2  # the first run completed nothing: the delayed retry still happens
    assert texts(client.sends()) == ["重试时写完的回答"]
    page = bridge.metrics.render().splitlines()
    assert 'dsh_onebot_fail_retries_total{result="ok"} 1' in page


async def test_shadow_mode_records_answers_of_a_failed_turn_as_speak(bridge_env, onebot, tmp_path):
    log_path = tmp_path / "shadow.jsonl"
    _bridge, _backend, _server, client = await connected(bridge_env, onebot, shadow=True, shadow_log=str(log_path))
    await client.event(private_msg(7, 20001, "[SUBAGENT-THEN-ERROR] 派个子 agent 想点子"))
    await asyncio.sleep(0.5)
    assert client.sends() == []
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [(r["decision"], r["draft"], r["finish"]) for r in records] == [("speak", "汇总：三个公园点子", "error")]


# ---------------------------------------------------------------------------- the e2e job's fake model

def _fake_llm():
    path = Path(__file__).resolve().parents[1] / "e2e" / "fake_llm.py"
    spec = importlib.util.spec_from_file_location("fake_llm_m668", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _calls(name):
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": "c", "type": "function", "function": {"name": name, "arguments": "{}"}}]}


def test_fake_model_plays_the_alpha3_subagent_turn():
    fake = _fake_llm()
    tools = ["subagent", "wait_agent", "send_message", "schedule_create"]
    reading = {"role": "user", "content": "<system-reminder>\nTime sampled while preparing turn 3, step 1: "
                                          "2026-12-08T18:43:08+08:00[Asia/Shanghai]\n</system-reminder>"}
    parent = [{"role": "system", "content": "persona"},
              {"role": "user", "content": "[QQ 私聊]\n小周(20004): SUBAGENT-ME 帮个忙"}, reading]
    spawn = fake.reply_for(parent, tools)
    assert spawn["name"] == "subagent" and "CHILD-TASK" in spawn["arguments"]["prompt"]
    parent += [_calls("subagent"), {"role": "tool", "content": "started subagent agent-1"}]
    assert fake.reply_for(parent, tools)["name"] == "wait_agent"
    parent += [_calls("wait_agent"), {"role": "tool", "content": '{"timedOut":false}'},
               {"role": "user", "content": "Agent agent-1 sent a message: " + fake.CHILD_RESULT}]
    summary = fake.reply_for(parent, tools)
    assert summary["sleep"] == fake.SUMMARY_DELAY > fake.CHILD_FINISH_DELAY
    assert summary["text"].startswith("SUBAGENT-SUMMARY 汇总：1. 野餐拼盘交换")
    parent += [{"role": "assistant", "content": summary["text"]},
               {"role": "user", "content": "Background subagent agent-1 finished and will do no further work unless "
                                           "you send it more."}]
    assert fake.reply_for(parent, tools) == "[SILENT]"
    # the rc.2 shape: the result arrives inside the "finished" notice
    rc2 = parent[:-3] + [{"role": "user", "content": "Background subagent agent-1 finished ... Its closing message: "
                                                     + fake.CHILD_RESULT}]
    assert fake.reply_for(rc2, tools)["text"].startswith("SUBAGENT-SUMMARY")
    # a later, unrelated turn of the same chat is answered as usual
    later = parent + [{"role": "assistant", "content": "[SILENT]"}, {"role": "user", "content": "[QQ 私聊]\n小周(20004): 你好"}]
    assert fake.reply_for(later, tools) == "好的，收到：小周(20004): 你好"
    # the child reports through send_message, then ends after a short delay
    child = [{"role": "system", "content": "persona"},
             {"role": "user", "content": "Agent lead sent a message: " + spawn["arguments"]["prompt"]}]
    send = fake.reply_for(child, tools)
    assert send == {"name": "send_message", "arguments": {"agent": "lead", "message": fake.CHILD_RESULT}}
    child += [_calls("send_message"), {"role": "tool", "content": "message delivered to agent lead"}]
    assert fake.reply_for(child, tools) == {"sleep": fake.CHILD_FINISH_DELAY, "text": fake.CHILD_RESULT}
    # without the tools the turn says so instead of pretending
    assert fake.reply_for(parent[:3], ["schedule_create"]).startswith("NO-SUBAGENT-TOOL")


def test_subagent_scenario_parses():
    from onebot_stub.scenario import load_scenario

    scenario = load_scenario(Path(__file__).resolve().parents[1] / "e2e" / "subagent.yaml")
    assert [e.id for e in scenario.events] == ["subagent-summary", "subagent-summary-then-error"]


def test_fake_model_fails_the_notice_step_after_the_summary():
    fake = _fake_llm()
    parent = [{"role": "user", "content": "[QQ 私聊]\n小吴(20005): SUBAGENT-ME SUBAGENT-ERR 帮个忙"},
              _calls("subagent"), {"role": "tool", "content": "started"},
              _calls("wait_agent"), {"role": "tool", "content": '{"timedOut":false}'},
              {"role": "user", "content": "Agent agent-1 sent a message: " + fake.CHILD_RESULT}]
    assert not fake.unavailable(parent)  # the summary is written
    parent += [{"role": "assistant", "content": "SUBAGENT-SUMMARY 汇总：..."},
               {"role": "user", "content": "Background subagent agent-1 finished and will do no further work."}]
    assert fake.unavailable(parent)  # the step answering the "finished" notice gets 503 every time
    # without SUBAGENT-ERR the notice step is answered as before
    plain = [{"role": "user", "content": "[QQ 私聊]\n小周(20004): SUBAGENT-ME 帮个忙"}] + parent[1:]
    assert not fake.unavailable(plain)
