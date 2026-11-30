"""End to end: one scenario replayed against a reverse and a forward runtime in parallel,
recorded separately, then graded into the comparison report."""

import asyncio
import json

from conftest import ALICE, BOB, GROUP, SELF_ID, base_scenario, wait_until

from onebot_stub import cli
from onebot_stub.config import parse_target
from onebot_stub.recorder import read_records
from onebot_stub.report import (
    FALSE_REPLY,
    HIT,
    MISSED,
    SILENT_OK,
    analyze,
    render_markdown,
    runs_in,
    select_run,
)
from onebot_stub.runner import ReplayRunner
from onebot_stub.scenario import parse_scenario

SCENARIO = base_scenario(
    name="group-basics",
    heartbeat_interval="5s",
    events=[
        {"id": "e1", "kind": "group_message", "user_id": ALICE, "segments": [{"at": "self"}, " 帮我查一下"],
         "should_reply": True, "at": "0s"},
        {"id": "e2", "kind": "group_message", "user_id": BOB, "text": "今天天气不错", "should_reply": False,
         "delay": "20s"},
        {"id": "e3", "kind": "group_message", "user_id": BOB, "segments": [{"image": "http://stub/p1.png"}],
         "should_reply": False, "delay": "20s"},
        {"id": "e4", "kind": "poke", "group_id": GROUP, "user_id": ALICE, "should_reply": True, "delay": "20s"},
        {"id": "e5", "kind": "private_message", "user_id": ALICE, "text": "在吗", "should_reply": True,
         "delay": "20s"},
        {"id": "e6", "kind": "group_message", "user_id": ALICE,
         "segments": [{"reply": "e1"}, {"at": "self"}, " 谢谢"], "should_reply": True, "after_reply": "e1",
         "delay": "5s"},
        {"id": "e7", "kind": "recall", "ref": "e2", "delay": "20s"},
        {"id": "e8", "kind": "repeat", "ref": "e2", "delay": "20s"},
        {"id": "e9", "kind": "group_increase", "user_id": 20009, "delay": "20s"},
    ],
)


def mentions_me(frame: dict) -> bool:
    return any(s.get("type") == "at" and s["data"].get("qq") == str(SELF_ID) for s in frame.get("message") or [])


def make_responder(chatty: bool):
    """A fake runtime: answers @-mentions, private messages and pokes (chatty: everything)."""

    async def respond(bridge, frame):
        pt = frame.get("post_type")
        if pt == "message":
            if frame["message_type"] == "private":
                await bridge.send("send_private_msg", {"user_id": frame["user_id"], "message": "在的"}, echo="p")
            elif chatty or mentions_me(frame):
                msg = [{"type": "reply", "data": {"id": str(frame["message_id"])}}, {"type": "text", "data": {"text": "好"}}]
                await bridge.send("send_group_msg", {"group_id": frame["group_id"], "message": msg}, echo="g")
        elif pt == "notice" and frame.get("sub_type") == "poke" and frame.get("target_id") == SELF_ID:
            await bridge.send("send_msg", {"message_type": "group", "group_id": frame["group_id"], "message": "别戳"})

    return respond


async def _forward_bot_connector(runner: ReplayRunner, name: str, factory, responder):
    session = runner.sessions[name]
    await wait_until(lambda: session.listen_port)
    return await factory(f"ws://127.0.0.1:{session.listen_port}/", token="tok", responder=responder)


async def test_parallel_replay_and_report(tmp_path, bridge_server, bridge_client):
    polite = await bridge_server(token="tok", responder=make_responder(chatty=False))
    scenario = parse_scenario(SCENARIO)
    targets = [
        parse_target({"name": "polite", "role": "reverse", "url": polite.url, "token": "tok",
                      "notes": "replies to @ / private / poke", "reconnect": {"initial": "20ms"}}),
        parse_target({"name": "chatty", "role": "forward", "listen": "127.0.0.1:0", "token": "tok",
                      "notes": "replies to everything"}),
    ]
    runner = ReplayRunner(scenario, targets, out_dir=tmp_path, time_scale=0.01, repeat=2, wait_ready=5, linger=0.3)
    await runner.start()
    await _forward_bot_connector(runner, "chatty", bridge_client, make_responder(chatty=True))
    try:
        assert await runner.wait_ready() == []
        await runner.replay()
    finally:
        await runner.stop()

    polite_recs = read_records(tmp_path / "polite.jsonl")
    chatty_recs = read_records(tmp_path / "chatty.jsonl")
    assert {r["target"] for r in polite_recs} == {"polite"}
    assert {r["target"] for r in chatty_recs} == {"chatty"}

    # every event delivered in both rounds to both targets, independently recorded
    for recs in (polite_recs, chatty_recs):
        ev = [(r["round"], r["id"]) for r in recs if r["type"] == "event"]
        assert len(ev) == 18 and ev[:9] == [(1, f"e{i}") for i in range(1, 10)]

    # recall points at e2's message id; repeat re-sends e2's frame verbatim
    e2 = [r for r in polite_recs if r["type"] == "event" and r["id"] == "e2" and r["round"] == 1][0]
    e7 = [r for r in polite_recs if r["type"] == "event" and r["id"] == "e7" and r["round"] == 1][0]
    e8 = [r for r in polite_recs if r["type"] == "event" and r["id"] == "e8" and r["round"] == 1][0]
    assert e7["frame"]["notice_type"] == "group_recall" and e7["frame"]["message_id"] == e2["message_id"]
    assert e8["frame"] == e2["frame"]
    # e6 quotes e1 via a reply segment resolved to e1's message id in the same round
    e1 = [r for r in polite_recs if r["type"] == "event" and r["id"] == "e1" and r["round"] == 2][0]
    e6 = [r for r in polite_recs if r["type"] == "event" and r["id"] == "e6" and r["round"] == 2][0]
    assert e6["frame"]["message"][0] == {"type": "reply", "data": {"id": str(e1["message_id"])}}

    polite_rep = analyze(polite_recs)
    chatty_rep = analyze(chatty_recs)
    ps, cs = polite_rep.summary(), chatty_rep.summary()
    assert ps["rounds"] == cs["rounds"] == 2
    assert (ps["hit"], ps["missed"], ps["silent_ok"], ps["false_reply"]) == (8, 0, 4, 0)
    assert ps["accuracy"] == 1.0
    assert (cs["hit"], cs["false_reply"], cs["silent_ok"]) == (8, 4, 0)
    verdicts = {(e.round, e.id): e.verdict for e in chatty_rep.events}
    assert verdicts[(1, "e2")] == FALSE_REPLY and verdicts[(2, "e3")] == FALSE_REPLY
    assert verdicts[(1, "e1")] == HIT
    assert ps["latency_ms_p50"] is not None and ps["unattributed_sends"] == 0

    md = (tmp_path / "report.md").exists()
    assert md is False  # runner itself does not render; the CLI does
    text = render_markdown([polite_rep, chatty_rep])
    assert "| 指标 | polite | chatty |" in text
    assert "应沉默却开口" in text and "replies to everything" in text
    assert "| e2 | group_message | 沉默 |" in text


async def test_missed_reply_is_reported():
    recs = [
        {"type": "session_start", "target": "x", "t": 0, "notes": "", "scenario": "s"},
        {"type": "round_start", "target": "x", "t": 0, "round": 1},
        {"type": "event", "target": "x", "t": 1.0, "round": 1, "id": "a", "kind": "group_message",
         "chat": ["group", 1], "message_id": 1001, "should_reply": True, "text": "@bot hi"},
        {"type": "event", "target": "x", "t": 2.0, "round": 1, "id": "b", "kind": "group_message",
         "chat": ["group", 1], "message_id": 1002, "should_reply": False, "text": "chit chat"},
        {"type": "event", "target": "x", "t": 3.0, "round": 1, "id": "c", "kind": "group_message",
         "chat": ["group", 2], "message_id": 1003, "should_reply": True, "text": "elsewhere"},
        # reply segment pins the answer to "a" even though "b" is more recent
        {"type": "action", "target": "x", "t": 4.0, "t_recv": 4.0, "round": 1, "action": "send_group_msg",
         "params": {"group_id": 1, "message": "[CQ:reply,id=1001]ok"}, "fault": None},
        # no reply segment: latest event in window ("b"), flagged ambiguous (a/b labels differ)
        {"type": "action", "target": "x", "t": 5.0, "t_recv": 5.0, "round": 1, "action": "send_group_msg",
         "params": {"group_id": 1, "message": "hmm"}, "fault": None},
        # different chat with no events -> unattributed
        {"type": "action", "target": "x", "t": 6.0, "t_recv": 6.0, "round": 1, "action": "send_private_msg",
         "params": {"user_id": 9, "message": "hello?"}, "fault": None},
        {"type": "event_dropped", "target": "x", "t": 7.0, "round": 1, "id": "d", "kind": "group_message",
         "reason": "blocked", "should_reply": True},
    ]
    rep = analyze(recs, window=120)
    v = {e.id: e for e in rep.events}
    assert v["a"].verdict == HIT and v["a"].first_reply_ms == 3000.0
    assert v["b"].verdict == FALSE_REPLY and v["b"].ambiguous
    assert v["c"].verdict == MISSED
    s = rep.summary()
    assert s["unattributed_sends"] == 1 and s["ambiguous_sends"] == 1 and s["events_dropped"] == 1
    md = render_markdown([rep])
    assert "待人工" in md and "应开口却沉默" in md and "未归属的消息" in md
    # window excludes old events
    rep2 = analyze(recs, window=3.5)
    b2 = {e.id: e for e in rep2.events}["b"]
    assert b2.verdict == FALSE_REPLY and not b2.ambiguous
    assert {e.id: e.verdict for e in analyze(recs, window=2.5).events}["b"] == SILENT_OK
    assert analyze(recs, window=0.5).summary()["unattributed_sends"] == 2


async def test_cli_run_validate_and_report(tmp_path, bridge_server, capsys):
    bridge = await bridge_server(token="tok", responder=make_responder(chatty=False))
    scenario_file = tmp_path / "s.json"
    scenario_file.write_text(json.dumps(SCENARIO), encoding="utf-8")
    targets_file = tmp_path / "t.yaml"
    targets_file.write_text(
        f"targets:\n  - name: polite\n    role: reverse\n    url: {bridge.url}\n    token: tok\n"
        "    reconnect: {initial: 20ms}\n",
        encoding="utf-8",
    )
    assert cli.main(["validate", str(scenario_file), "--targets", str(targets_file)]) == 0
    assert "9 events" in capsys.readouterr().out

    out = tmp_path / "out"
    args = cli.build_parser().parse_args(
        ["run", "-s", str(scenario_file), "-t", str(targets_file), "-o", str(out), "--time-scale", "0.01",
         "--wait-ready", "5s", "--linger", "300ms", "--control", "127.0.0.1:0"]
    )
    assert await cli._run(args) == 0
    assert (out / "polite.jsonl").exists() and (out / "report.md").exists()
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert data["targets"][0]["summary"]["hit"] == 4

    # the report sub-command reads recordings back (sync main runs its own event loop -> thread)
    rc = await asyncio.to_thread(cli.main, ["report", str(out / "polite.jsonl"), "--format", "json",
                                            "-o", str(tmp_path / "r.json")])
    assert rc == 0
    assert json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))["targets"][0]["target"] == "polite"

    bad = tmp_path / "bad.yaml"
    bad.write_text("events: []\n", encoding="utf-8")
    assert cli.main(["validate", str(bad)]) == 2


def _two_run_records() -> list[dict]:
    """Two runs appended to one file; times, rounds and message ids restart in run B."""

    def run(rid: str, *, reply: bool) -> list[dict]:
        recs = [
            {"type": "session_start", "target": "x", "run": rid, "t": 0, "notes": "", "scenario": "s"},
            {"type": "round_start", "target": "x", "run": rid, "t": 0, "round": 1},
            {"type": "event", "target": "x", "run": rid, "t": 1.0, "round": 1, "id": "a", "kind": "group_message",
             "chat": ["group", 1], "message_id": 1001, "should_reply": True, "text": "@bot hi"},
        ]
        if reply:
            recs.append({"type": "action", "target": "x", "run": rid, "t": 2.0, "t_recv": 2.0, "round": 1,
                         "action": "send_group_msg", "params": {"group_id": 1, "message": "[CQ:reply,id=1001]ok"},
                         "fault": None})
        return recs

    return run("A", reply=True) + run("B", reply=False)


async def test_report_keeps_runs_apart():
    recs = _two_run_records()
    assert runs_in(recs) == ["A", "B"]

    # all runs: run A's reply to message 1001 stays in run A, it is not pinned on run B's 1001
    rep = analyze(select_run(recs, "all"))
    v = {(e.run, e.id): e.verdict for e in rep.events}
    assert v == {("A", "a"): HIT, ("B", "a"): MISSED}
    assert len({e.key for e in rep.events}) == 2
    s = rep.summary()
    assert (s["runs"], s["rounds"], s["hit"], s["missed"]) == (2, 2, 1, 1)
    assert [x.event for x in rep.sends] == ["A/1:a"]

    # default = latest run only, i.e. what the online report of run B said
    latest = analyze(select_run(recs))
    assert [(e.run, e.verdict) for e in latest.events] == [("B", MISSED)]
    assert latest.summary()["sends"] == 0
    assert [e.verdict for e in analyze(select_run(recs, "A")).events] == [HIT]

    # recordings from before run ids existed still work
    legacy = [{k: v for k, v in r.items() if k != "run"} for r in _two_run_records()[:4]]
    assert select_run(legacy) == legacy and analyze(legacy).summary()["hit"] == 1


async def test_cli_second_run_into_same_out_dir(tmp_path, bridge_server, capsys):
    """Running twice into one --out dir: the offline report matches the online one."""
    bridge = await bridge_server(token="tok", responder=make_responder(chatty=False))
    scenario_file = tmp_path / "s.json"
    scenario_file.write_text(json.dumps(SCENARIO), encoding="utf-8")
    targets_file = tmp_path / "t.yaml"
    targets_file.write_text(
        f"targets:\n  - name: polite\n    role: reverse\n    url: {bridge.url}\n    token: tok\n"
        "    reconnect: {initial: 20ms}\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    online = []
    for _ in range(2):
        args = cli.build_parser().parse_args(
            ["run", "-s", str(scenario_file), "-t", str(targets_file), "-o", str(out), "--time-scale", "0.01",
             "--wait-ready", "5s", "--linger", "300ms"]
        )
        assert await cli._run(args) == 0
        online.append(json.loads((out / "report.json").read_text(encoding="utf-8"))["targets"][0]["summary"])
    capsys.readouterr()

    recs = read_records(out / "polite.jsonl")
    runs = runs_in(recs)
    assert len(runs) == 2 and online[0]["hit"] == online[1]["hit"] == 4

    def offline(*extra: str) -> dict:
        dest = tmp_path / f"r{len(extra)}.json"
        rc = cli.main(["report", str(out / "polite.jsonl"), "--format", "json", "-o", str(dest), *extra])
        assert rc == 0
        return json.loads(dest.read_text(encoding="utf-8"))["targets"][0]

    latest = offline()
    assert "holds 2 runs" in capsys.readouterr().err
    assert latest["summary"] == online[1]
    assert latest["runs"] == [runs[1]]

    both = offline("--run", "all")
    s = both["summary"]
    assert (s["runs"], s["rounds"], s["hit"], s["missed"], s["false_reply"]) == (2, 2, 8, 0, 0)
    assert s["unattributed_sends"] == 0
    assert all(x["event"].split("/")[0] == x["run"] for x in both["sends"])
    keys = [f"{e['run']}/{e['round']}:{e['id']}" for e in both["events"]]
    assert len(keys) == len(set(keys)) == 18

    assert cli.main(["report", str(out / "polite.jsonl"), "--run", "nope"]) == 2
