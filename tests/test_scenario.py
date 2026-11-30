from pathlib import Path

import pytest
from conftest import ALICE, BOB, GROUP, SELF_ID, base_scenario

from onebot_stub.config import ConfigError, load_targets, parse_targets
from onebot_stub.faults import parse_faults
from onebot_stub.scenario import ScenarioError, load_scenario, parse_scenario
from onebot_stub.util import parse_duration

ROOT = Path(__file__).resolve().parent.parent


def test_durations():
    assert parse_duration(5) == 5.0
    assert parse_duration("500ms") == 0.5
    assert parse_duration("20s") == 20.0
    assert parse_duration("2m") == 120.0
    assert parse_duration("1h") == 3600.0
    assert parse_duration("1.5") == 1.5
    for bad in ("abc", "-1s", True, None):
        with pytest.raises(ValueError):
            parse_duration(bad)


@pytest.mark.parametrize("path", sorted((ROOT / "scenarios").glob("*.yaml")))
def test_shipped_scenarios_are_valid(path):
    sc = load_scenario(path)
    assert sc.events
    assert any(e.should_reply is True for e in sc.events)
    assert any(e.should_reply is False for e in sc.events)


@pytest.mark.parametrize("path", sorted((ROOT / "examples").glob("targets*.yaml")))
def test_shipped_targets_are_valid(path, monkeypatch):
    monkeypatch.setenv("HERMES_ONEBOT_TOKEN", "t1")
    monkeypatch.setenv("OPENCLAW_ONEBOT_TOKEN", "t2")
    monkeypatch.setenv("DSH_ONEBOT_TOKEN", "t3")
    assert load_targets(path)


def test_defaults_and_shorthand_segments():
    sc = parse_scenario(
        base_scenario(
            events=[
                {"id": "a", "kind": "group_message", "segments": [{"at": "self"}, " hi", {"image": "http://x/p.png"}],
                 "should_reply": True},
                {"id": "b", "kind": "group_message", "user_id": BOB, "segments": [{"reply": "a"}, {"text": "re"}],
                 "delay": "2s"},
                {"id": "c", "kind": "private_message", "text": "dm", "mention": True},
                {"id": "d", "kind": "poke"},
                {"id": "r", "kind": "recall", "ref": "a", "at": 30},
                {"id": "dup", "kind": "repeat", "ref": "b"},
            ]
        )
    )
    a, b, c, d, r, dup = sc.events
    assert a.group_id == GROUP and a.user_id == ALICE and a.should_reply is True
    assert a.segments[0] == {"type": "at", "data": {"qq": str(SELF_ID)}}
    assert a.segments[1] == {"type": "text", "data": {"text": " hi"}}
    assert a.segments[2]["type"] == "image" and a.segments[2]["data"]["url"] == "http://x/p.png"
    assert b.segments[0] == {"type": "reply", "data": {}, "ref": "a"} and b.delay == 2.0
    assert c.user_id == ALICE and c.segments[0]["type"] == "at"
    assert d.target_id == SELF_ID and d.group_id is None
    assert r.ref == "a" and r.at == 30.0
    assert dup.ref == "b"
    assert sc.base_time is None and sc.message_format == "array"


def test_validation_collects_errors():
    with pytest.raises(ScenarioError) as info:
        parse_scenario(
            base_scenario(
                message_format="xml",
                events=[
                    {"id": "a", "kind": "group_message", "text": "x", "at": 1, "after": "a"},
                    {"id": "a", "kind": "nope"},
                    {"id": "b", "kind": "recall", "ref": "zzz"},
                    {"id": "c", "kind": "group_message", "segments": [{"reply": "later"}]},
                    {"id": "d", "kind": "raw", "payload": {"post_type": "message", "echo": "x"}},
                    {"id": "e", "kind": "group_message", "text": "x", "should_reply": "yes"},
                    {"id": "f", "kind": "group_message"},
                    {"id": "g", "kind": "poke", "after_reply": "later"},
                ],
            )
        )
    text = "\n".join(info.value.errors)
    assert "message_format" in text
    assert "use only one of" in text
    assert "duplicate id" in text
    assert "kind must be one of" in text
    assert "recall" in text or ".ref" in text
    assert "reply ref 'later'" in text
    assert "must not carry echo" in text
    assert "should_reply" in text
    assert "need 'segments'" in text
    assert "after_reply" in text


def test_recall_needs_message_event():
    with pytest.raises(ScenarioError, match="recall needs a message event"):
        parse_scenario(base_scenario(events=[{"id": "p", "kind": "poke"}, {"kind": "recall", "ref": "p"}]))


def test_faults_parsing():
    action, timed = parse_faults(
        [
            {"match": {"action": "send_group_msg", "nth": [1, 3]}, "do": {"retcode": 1200}},
            {"match": {"action": "get_msg"}, "do": {"drop": True}},
            {"match": {"action": "*", "every": 2}, "do": {"delay": "1s", "status": "async"}, "targets": "a"},
            {"at": "10s", "do": {"disconnect": {"for": "5s"}}},
            {"at": 2, "do": {"stop_heartbeat": {"for": 3}}},
        ]
    )
    assert [f.action for f in action] == ["send_group_msg", "get_msg", "*"]
    assert action[0].nth == {1, 3} and action[0].retcode == 1200
    assert action[2].targets == {"a"} and action[2].delay == 1.0 and action[2].status_async
    assert [(t.kind, t.at, t.duration) for t in timed] == [("stop_heartbeat", 2.0, 3.0), ("disconnect", 10.0, 5.0)]


@pytest.mark.parametrize(
    "bad",
    [
        {"match": {"action": "x"}, "do": {"explode": True}},
        {"match": {"action": "x"}, "do": {}},
        {"match": {}, "do": {"drop": True}},
        {"match": {"action": "x", "nth": 0}, "do": {"drop": True}},
        {"match": {"action": "x"}, "do": {"retcode": 0}},
        {"match": {"action": "x"}, "do": {"retcode": 5, "status": "async"}},
        {"at": 1, "do": {"explode": {}}},
        {"at": 1, "do": {"stop_heartbeat": True}},
    ],
)
def test_bad_faults(bad):
    with pytest.raises(ValueError):
        parse_faults([bad])


def test_targets_parsing(monkeypatch):
    monkeypatch.setenv("TOK", "secret")
    targets = parse_targets(
        {
            "targets": [
                {"name": "hermes", "role": "reverse", "url": "ws://h:8643/onebot/ws", "token_env": "TOK",
                 "http_listen": "0.0.0.0:3000", "reconnect": {"initial": "500ms", "max": "10s"}},
                {"name": "openclaw", "role": "forward", "listen": "127.0.0.1:3001", "token": "x"},
            ]
        }
    )
    h, o = targets
    assert h.token == "secret" and h.http_listen_port == 3000 and h.reconnect_initial == 0.5
    assert o.listen_host == "127.0.0.1" and o.listen_port == 3001 and o.token == "x"


@pytest.mark.parametrize(
    "bad",
    [
        [],
        [{"name": "a b", "role": "reverse", "url": "ws://x"}],
        [{"name": "a", "role": "sideways"}],
        [{"name": "a", "role": "reverse", "url": "http://x"}],
        [{"name": "a", "role": "forward"}],
        [{"name": "a", "role": "forward", "listen": 1}, {"name": "a", "role": "forward", "listen": 2}],
        [{"name": "a", "role": "forward", "listen": 1}, {"name": "b", "role": "forward", "listen": 1}],
        [{"name": "a", "role": "reverse", "url": "ws://x", "token_env": "SURELY_NOT_SET_12345"}],
    ],
)
def test_bad_targets(bad):
    with pytest.raises(ConfigError):
        parse_targets({"targets": bad})
