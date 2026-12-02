"""Assertions for the phase 2 e2e runs (bridge in judge mode, real dsh runtime, fake model).

Usage: python check_phase2.py --mode basics|phase2|restart --scenario s.yaml --report out/report.json
                              [--llm-log llm.jsonl] [--label text]
Exit 1 on failure; appends a markdown summary to $GITHUB_STEP_SUMMARY when set.

- basics:  scenarios/group-basics.yaml — every labeled event graded as expected, in particular the
           un-@ `ask-name` gets an answer and the un-@ chatter stays silent, and un-@ messages
           reached the model as judge turns (she decided, not the bridge);
- phase2:  e2e/phase2.yaml — a reminder set in a private chat and one set in the group arrive back
           in that chat; the duplicated event is answered once; the rejected send is retried;
- restart: e2e/restart-reminder-after.yaml — the reminder that fell due while the bridge and dsh
           were down arrives in its private chat after the restart.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import yaml


def chat(value) -> tuple[str, int] | None:
    return (str(value[0]), int(value[1])) if isinstance(value, (list, tuple)) and len(value) == 2 else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=["basics", "phase2", "restart"])
    ap.add_argument("--scenario", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--llm-log")
    ap.add_argument("--label", default="")
    args = ap.parse_args()

    scenario = yaml.safe_load(Path(args.scenario).read_text(encoding="utf-8"))
    expected = {e["id"]: ("hit" if e["should_reply"] else "silent_ok") for e in scenario["events"] if "should_reply" in e}
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    target = report["targets"][0]
    verdicts = {e["id"]: e["verdict"] for e in target["events"] if e.get("should_reply") is not None}
    sends = target["sends"]
    summary = target["summary"]
    requests = []
    if args.llm_log and Path(args.llm_log).exists():
        requests = [json.loads(line) for line in Path(args.llm_log).read_text(encoding="utf-8").splitlines() if line.strip()]

    failures: list[str] = []
    notes: list[str] = []
    if verdicts != expected:
        bad = {k: (expected.get(k), verdicts.get(k)) for k in sorted(set(expected) | set(verdicts)) if expected.get(k) != verdicts.get(k)}
        failures.append(f"verdicts differ (expected, got): {bad}")

    def sends_with(marker: str, where: tuple[str, int] | None = None, ok_only: bool = False) -> list[dict]:
        return [s for s in sends if marker in (s.get("text") or "") and (where is None or chat(s.get("chat")) == where)
                and (not ok_only or not s.get("fault"))]

    if args.mode == "basics":
        if summary.get("unattributed_sends"):
            failures.append(f"{summary['unattributed_sends']} unattributed sends")
        judged = [r for r in requests if any("没有 @ 你" in t for t in r.get("turn_inputs") or [])]
        spoke = [r for r in judged if r.get("reply") and not r["reply"].startswith("[SILENT]")]
        notes.append(f"judge turns sent to the model: {len(judged)} (she spoke in {len(spoke)}, silent in {len(judged) - len(spoke)})")
        if not judged:
            failures.append("no un-@ message reached the model as a judge turn")
        if verdicts.get("ask-name") != "hit":
            failures.append("un-@ ask-name did not get an answer")
    elif args.mode == "phase2":
        private_reminders = sends_with("REMINDER-FIRED", ("private", 20001), ok_only=True)
        group_reminders = sends_with("REMINDER-FIRED", ("group", 30003), ok_only=True)
        notes.append(f"reminders delivered: private {len(private_reminders)}, group {len(group_reminders)}")
        if len(private_reminders) != 1:
            failures.append(f"expected 1 reminder in the private chat, got {len(private_reminders)}")
        if len(group_reminders) != 1:
            failures.append(f"expected 1 reminder in the group, got {len(group_reminders)}")
        scheduled = [r for r in requests if r.get("tool_call")]
        notes.append(f"schedule_create calls by the model: {len(scheduled)}")
        dup_replies = sends_with("DUP-ME")
        notes.append(f"replies to the duplicated event: {len(dup_replies)}")
        if len(dup_replies) != 1:
            failures.append(f"duplicated event answered {len(dup_replies)} times (expected once)")
        retry_all = sends_with("RETRY-ME")
        rejected = [s for s in retry_all if s.get("fault")]
        accepted = [s for s in retry_all if not s.get("fault")]
        notes.append(f"RETRY-ME sends: {len(rejected)} rejected (retcode 1200), {len(accepted)} accepted")
        if not rejected or len(accepted) != 1 or accepted[0]["t"] < rejected[0]["t"] or accepted[0]["text"] != rejected[0]["text"]:
            failures.append("the rejected send was not retried exactly once with the same content")
    else:
        reminders = sends_with("REMINDER-FIRED", ("private", 20002), ok_only=True)
        notes.append(f"reminders delivered after the restart: {len(reminders)}")
        if len(reminders) != 1:
            failures.append(f"expected the missed reminder once in private 20002 after the restart, got {len(reminders)}")

    lines = [
        f"### dsh e2e phase 2 — {args.mode} {args.label}".rstrip(),
        "",
        "| event | expected | verdict |",
        "|---|---|---|",
        *[f"| {k} | {v} | {verdicts.get(k)} |" for k, v in expected.items()],
        "",
        f"- sends: {summary.get('sends')}, unattributed: {summary.get('unattributed_sends')}, "
        f"accuracy: {summary.get('accuracy')}, latency p50/max ms: {summary.get('latency_ms_p50')} / {summary.get('latency_ms_max')}",
        *[f"- {n}" for n in notes],
        "- sends in order: " + "; ".join(
            f"`{s.get('action')} {chat(s.get('chat'))} {(s.get('text') or '')[:40]!r}{' FAULT' if s.get('fault') else ''}`"
            for s in sends),
        "",
        "**PASS**" if not failures else "**FAIL**\n\n" + "\n".join(f"- {f}" for f in failures),
        "",
    ]
    text = "\n".join(lines)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
