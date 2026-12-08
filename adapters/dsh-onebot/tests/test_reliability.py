"""M-656: delayed retry + fallback for failed addressed turns, shadow mode, and the /metrics page."""

import asyncio
import json
import logging

import aiohttp
from conftest import SELF_ID, group_msg, private_msg

from dsh_onebot.bridge import RETRY_NOTE
from dsh_onebot.config import DEFAULT_DISABLED_ROWS, DEFAULT_FALLBACK_TEXT, Settings
from dsh_onebot.metrics import Metrics

AT_ME = {"type": "at", "data": {"qq": str(SELF_ID)}}


def text(t):
    return {"type": "text", "data": {"text": t}}


async def connected(bridge_env, onebot, **overrides):
    bridge, backend, server = await bridge_env(**overrides)
    client = await onebot(server)
    await asyncio.wait_for(client.got_action.wait(), 3)
    return bridge, backend, server, client


def sent_text(send: dict) -> str:
    return send["params"]["message"][-1]["data"]["text"]


async def metrics_page(server) -> str:
    async with aiohttp.ClientSession() as session:
        resp = await session.get(server.make_url("/metrics"))
        assert resp.status == 200
        return await resp.text()


def sample(page: str, name: str, **labels) -> float | None:
    want = "dsh_onebot_" + name
    if labels:
        want += "{" + ",".join(f'{k}="{v}"' for k, v in sorted(labels.items())) + "}"
    for line in page.splitlines():
        if line.startswith(want + " "):
            return float(line.split(" ")[-1])
    return None


# ---------------------------------------------------------------------------- configuration

def test_settings_for_reliability_and_shadow():
    s = Settings.from_env({"ONEBOT_TOKEN": "t", "DSH_HOME": "/data", "DSH_MODEL": "m"})
    assert s.fallback_text == DEFAULT_FALLBACK_TEXT == "刚刚走神了，等下再回你"
    assert s.fail_retry_delay == 30.0 and s.shadow is False
    assert s.shadow_log == "/data/bridge/shadow.jsonl"
    s = Settings.from_env({"ONEBOT_TOKEN": "t", "DSH_HOME": "/data", "DSH_MODEL": "m", "BRIDGE_SHADOW": "1",
                           "BRIDGE_SHADOW_LOG": "/x/s.jsonl", "BRIDGE_FALLBACK_TEXT": " ", "BRIDGE_FAIL_RETRY_DELAY": "5",
                           "BRIDGE_STALL_AFTER": "120"})
    assert (s.shadow, s.shadow_log, s.fallback_text, s.fail_retry_delay, s.stall_after) == (True, "/x/s.jsonl", "", 5.0, 120.0)


def test_tool_rows_match_the_alpha3_sdk_profile():
    rows = set(DEFAULT_DISABLED_ROWS)
    # renamed / added in dsh-v0.2.3-alpha.3
    assert {"tool-document", "tool-cordis", "action-cards", "creation-recommendations", "plugin-recommendations"} <= rows
    # rows that no longer exist in the profile are not patched
    assert not rows & {"tool-office", "tool-working-directory"}
    # what she keeps: subagents, schedules, todo, goal
    assert not rows & {"tool-schedule", "tool-subagent", "tool-todo", "tool-goal"}


# ---------------------------------------------------------------------------- retry and fallback

async def test_failed_mention_is_retried_once_and_the_retry_answers(bridge_env, onebot):
    bridge, backend, server, client = await connected(bridge_env, onebot)
    await client.event(group_msg(41, 20001, [AT_ME, text(" [FAIL-ONCE] 在吗")]))
    sends = await client.wait_sends(1)
    await bridge.drain_tasks()
    assert len(backend.calls) == 2
    assert backend.calls[1][1] == backend.calls[0][1] + "\n" + RETRY_NOTE
    assert backend.calls[1][1].startswith("[QQ ")
    assert sends[0]["params"]["message"][0] == {"type": "reply", "data": {"id": "41"}}
    assert "LLM error" not in sent_text(sends[0])  # an error run's text is never sent
    page = await metrics_page(server)
    assert sample(page, "fail_retries_total", result="ok") == 1
    assert sample(page, "turns_total", kind="mention", outcome="error") == 1
    assert sample(page, "turns_total", kind="mention", outcome="replied") == 1
    assert sample(page, "chat_error_streak", chat="qq-group-30003") == 0
    assert sample(page, "chat_pending", chat="qq-group-30003") == 0


async def test_mention_that_fails_twice_gets_the_fallback(bridge_env, onebot, caplog):
    caplog.set_level(logging.INFO, logger="dsh_onebot")
    bridge, backend, server, client = await connected(bridge_env, onebot)
    await client.event(group_msg(42, 20001, [AT_ME, text(" [FAIL-ME] 在吗")]))
    sends = await client.wait_sends(1)
    await bridge.drain_tasks()
    assert len(backend.calls) == 2
    assert sent_text(sends[0]) == DEFAULT_FALLBACK_TEXT
    assert sends[0]["params"]["message"][0] == {"type": "reply", "data": {"id": "42"}}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "finish=error" in r.getMessage()]
    assert len(warnings) == 2
    page = await metrics_page(server)
    assert sample(page, "fallbacks_total") == 1
    assert sample(page, "fail_retries_total", result="failed") == 1
    assert sample(page, "chat_error_streak", chat="qq-group-30003") == 2
    assert sample(page, "chat_pending", chat="qq-group-30003") == 1  # nobody really answered it


async def test_private_message_whose_run_raises_gets_the_fallback(bridge_env, onebot):
    bridge, backend, _server, client = await connected(bridge_env, onebot)
    await client.event(private_msg(43, 20001, "[RAISE-ME] 你好"))
    sends = await client.wait_sends(1)
    assert len(backend.calls) == 2 and sends[0]["action"] == "send_private_msg"
    assert sent_text(sends[0]) == DEFAULT_FALLBACK_TEXT


async def test_empty_fallback_text_keeps_quiet(bridge_env, onebot):
    bridge, backend, _server, client = await connected(bridge_env, onebot, fallback_text="")
    await client.event(private_msg(44, 20001, "[FAIL-ME] 你好"))
    await asyncio.sleep(0.3)
    await bridge.drain_tasks()
    assert len(backend.calls) == 2 and client.sends() == []


async def test_failed_judge_turn_is_neither_retried_nor_answered(bridge_env, onebot, caplog):
    caplog.set_level(logging.INFO, logger="dsh_onebot")
    bridge, backend, server, client = await connected(bridge_env, onebot, group_unmentioned="judge")
    await client.event(group_msg(45, 20002, [text("[FAIL-ME] 大家好")]))
    await asyncio.sleep(0.4)
    await bridge.drain_tasks()
    assert len(backend.calls) == 1 and client.sends() == []
    assert any(r.levelno == logging.WARNING and "silent (finish=error" in r.getMessage() for r in caplog.records)
    page = await metrics_page(server)
    assert sample(page, "turns_total", kind="judge", outcome="error") == 1
    assert sample(page, "chat_error_streak", chat="qq-group-30003") == 1
    # a later turn that works covers the pending input and resets the streak
    await client.event(group_msg(46, 20001, [AT_ME, text(" 还在吗")]))
    await client.wait_sends(1)
    await bridge.drain_tasks()
    page = await metrics_page(server)
    assert sample(page, "chat_error_streak", chat="qq-group-30003") == 0
    assert sample(page, "chat_pending", chat="qq-group-30003") == 0
    assert sample(page, "chat_last_replied_timestamp_seconds", chat="qq-group-30003") > 0


async def test_timed_out_mention_gets_the_fallback_without_a_retry(bridge_env, onebot):
    bridge, backend, _server, client = await connected(bridge_env, onebot)

    async def run(session_id, text_):
        backend.calls.append((session_id, text_))
        raise asyncio.TimeoutError

    backend.run = run
    await client.event(group_msg(47, 20001, [AT_ME, text(" 慢慢来")]))
    sends = await client.wait_sends(1)
    assert len(backend.calls) == 1 and sent_text(sends[0]) == DEFAULT_FALLBACK_TEXT


# ---------------------------------------------------------------------------- shadow mode

async def test_shadow_mode_sends_nothing_and_records_decisions(bridge_env, onebot, tmp_path):
    log_path = tmp_path / "shadow.jsonl"
    bridge, backend, server, client = await connected(
        bridge_env, onebot, shadow=True, shadow_log=str(log_path), group_unmentioned="judge")
    await client.event(group_msg(51, 20001, [AT_ME, text(" 今天吃什么")]))
    await client.event(group_msg(52, 20002, [text("天气不错")]))
    await asyncio.sleep(0.3)
    await client.event(group_msg(53, 20003, [text("大肥鱼你说呢")]))
    await asyncio.sleep(0.3)
    await client.event(private_msg(54, 20001, "[FAIL-ME] 你好"))
    await asyncio.sleep(0.4)
    await bridge.drain_tasks()
    assert client.sends() == [] and bridge.sent == []
    assert [a["action"] for a in client.actions] == ["get_login_info"]  # read only
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    by_quote = {r["quote"]: r for r in records if r["quote"]}
    assert by_quote["51"]["decision"] == "speak" and by_quote["51"]["kind"] == "mention"
    assert by_quote["51"]["draft"].startswith("收到") and "今天吃什么" in by_quote["51"]["input"]
    assert by_quote["52"]["decision"] == "silent" and by_quote["52"]["kind"] == "judge"
    assert by_quote["53"]["decision"] == "speak"
    private = [r for r in records if r["chat"] == "qq-private-20001"]
    assert [(r["decision"], r["draft"], r["attempt"]) for r in private] == [("fallback", DEFAULT_FALLBACK_TEXT, 2)]
    page = await metrics_page(server)
    assert sample(page, "shadow_records_total", decision="speak") == 2
    assert 'shadow="1"' in page


async def test_shadow_mode_records_reminder_replies_instead_of_sending(bridge_env, onebot):
    from test_phase2 import REMINDER, turn_events, user

    bridge, _backend, _server, client = await connected(bridge_env, onebot, shadow=True, shadow_log="")
    for m, p in turn_events("qq-private-20001", [user(REMINDER, "schedule")], "该喝水了"):
        bridge.on_runtime_event(m, p)
    await asyncio.sleep(0.2)
    await bridge.drain_tasks()
    assert client.sends() == []
    assert [(r["kind"], r["decision"], r["draft"]) for r in bridge.shadow.records] == [("unsolicited", "speak", "该喝水了")]


# ---------------------------------------------------------------------------- stuck detection

def test_metrics_stall_after_threshold():
    now = [1000.0]
    m = Metrics(stall_after=60, clock=lambda: now[0])
    m.received("qq-group-1")
    covers = m.mark("qq-group-1")
    now[0] += 30
    assert 'dsh_onebot_chat_stalled{chat="qq-group-1"} 0' in m.render()
    now[0] += 31
    page = m.render()
    assert 'dsh_onebot_chat_stalled{chat="qq-group-1"} 1' in page
    assert 'dsh_onebot_chat_oldest_pending_seconds{chat="qq-group-1"} 61' in page
    # a failing turn keeps it stalled; a silent one is an answer
    m.turn_finished("qq-group-1", covers, "timeout", "mention")
    assert 'dsh_onebot_chat_stalled{chat="qq-group-1"} 1' in m.render()
    m.received("qq-group-1")  # arrives while the turn runs: not covered by it
    m.turn_finished("qq-group-1", covers, "silent", "judge")
    page = m.render()
    assert 'dsh_onebot_chat_pending{chat="qq-group-1"} 1' in page
    assert 'dsh_onebot_chat_stalled{chat="qq-group-1"} 0' in page
    assert 'dsh_onebot_chat_last_turn_end_timestamp_seconds{chat="qq-group-1"} 1061' in page


async def test_metrics_page_basics(bridge_env, onebot):
    bridge, _backend, server, client = await connected(bridge_env, onebot)
    await client.event(group_msg(61, 20001, [AT_ME, text(" hi")]))
    await client.wait_sends(1)
    await bridge.drain_tasks()
    page = await metrics_page(server)
    assert "# TYPE dsh_onebot_turns_total counter" in page
    assert sample(page, "dsh_ready") == 1 and sample(page, "onebot_connected") == 1
    assert sample(page, "events_total", kind="group", post_type="message") == 1
    assert sample(page, "sends_total", result="ok") == 1
    assert sample(page, "chat_received_total", chat="qq-group-30003") == 1
    assert 'dsh_onebot_info{' in page and 'sdk="' in page
