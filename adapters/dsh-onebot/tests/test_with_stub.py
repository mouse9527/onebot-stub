"""The real onebot-stub (repository root package) replaying the e2e scenario against the bridge.

dsh itself is replaced by FakeBackend here; the CI e2e job runs the same scenario against the
real dsh runtime.
"""

from pathlib import Path

import pytest

stub = pytest.importorskip("onebot_stub")

import yaml  # noqa: E402  (a dependency of onebot-stub)

from onebot_stub.config import parse_target  # noqa: E402
from onebot_stub.report import analyze  # noqa: E402
from onebot_stub.runner import ReplayRunner  # noqa: E402
from onebot_stub.scenario import parse_scenario  # noqa: E402

SCENARIO = Path(__file__).resolve().parents[1] / "e2e" / "scenario.yaml"


async def test_stub_scenario_against_bridge(tmp_path, bridge_env):
    bridge, backend, server = await bridge_env()
    raw = yaml.safe_load(SCENARIO.read_text(encoding="utf-8"))
    scenario = parse_scenario(raw)
    target = parse_target({
        "name": "dsh",
        "role": "reverse",
        "url": str(server.make_url("/onebot/v11/ws")).replace("http://", "ws://"),
        "token": "tok",
        "reconnect": {"initial": "20ms"},
    })
    runner = ReplayRunner(scenario, [target], out_dir=tmp_path, time_scale=0.02, wait_ready=5, linger=0.5)
    await runner.start()
    try:
        assert await runner.wait_ready() == []
        await runner.replay()
    finally:
        await runner.stop()
    report = analyze(runner.recorders["dsh"].records, window=30)
    verdicts = {e.id: e.verdict for e in report.events if e.should_reply is not None}
    expected = {e["id"]: ("hit" if e["should_reply"] else "silent_ok") for e in raw["events"] if "should_reply" in e}
    assert verdicts == expected
    assert report.summary()["unattributed_sends"] == 0
    # the un-@ group messages never reached the model, but rode along with the next @
    prompts = [p for _sid, p in backend.calls]
    assert len(prompts) == sum(1 for e in raw["events"] if e.get("should_reply"))
    assert any("今天天气不错" in p for p in prompts)


GROUP_BASICS = Path(__file__).resolve().parents[3] / "scenarios" / "group-basics.yaml"


async def test_group_basics_in_judge_mode(tmp_path, bridge_env):
    """She sees every un-@ message as a judge turn; the fake answers only when named (ask-name)."""
    bridge, backend, server = await bridge_env(group_unmentioned="judge", judge_debounce=0.05)
    raw = yaml.safe_load(GROUP_BASICS.read_text(encoding="utf-8"))
    scenario = parse_scenario(raw)
    target = parse_target({
        "name": "dsh",
        "role": "reverse",
        "url": str(server.make_url("/onebot/v11/ws")).replace("http://", "ws://"),
        "token": "tok",
        "reconnect": {"initial": "20ms"},
    })
    runner = ReplayRunner(scenario, [target], out_dir=tmp_path, time_scale=0.02, wait_ready=5, linger=0.5)
    await runner.start()
    try:
        assert await runner.wait_ready() == []
        await runner.replay()
    finally:
        await runner.stop()
    report = analyze(runner.recorders["dsh"].records, window=30)
    verdicts = {e.id: e.verdict for e in report.events if e.should_reply is not None}
    expected = {e["id"]: ("hit" if e["should_reply"] else "silent_ok") for e in raw["events"] if "should_reply" in e}
    assert verdicts == expected
    assert report.summary()["unattributed_sends"] == 0
    judged = [p for _sid, p in backend.calls if "没有 @ 你" in p]
    assert judged and any("大肥鱼你觉得呢" in p for p in judged)
