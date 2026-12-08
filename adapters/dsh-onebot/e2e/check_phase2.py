"""Assertions for the phase 2 e2e runs (bridge in judge mode, real dsh runtime, fake model).

Usage: python check_phase2.py --mode basics|phase2|restart|clock|subagent --scenario s.yaml --report out/report.json
                              [--llm-log llm.jsonl] [--bridge-log bridge.log] [--label text]
Exit 1 on failure; appends a markdown summary to $GITHUB_STEP_SUMMARY when set.

- basics:  scenarios/group-basics.yaml — every labeled event graded as expected, in particular the
           un-@ `ask-name` gets an answer and the un-@ chatter stays silent, and un-@ messages
           reached the model as judge turns (she decided, not the bridge);
- phase2:  e2e/phase2.yaml — a reminder set in a private chat and one set in the group arrive back
           in that chat; the duplicated event is answered once; the rejected send is retried;
- restart: e2e/restart-reminder-after.yaml — the reminder that fell due while the bridge and dsh
           were down arrives in its private chat after the restart;
- clock:   e2e/clock.yaml (M-663) — "remind me in two minutes" asked seconds after the previous turn
           (inside dsh's 10-minute time-context interval): she calls the clock tool mcp__clock__now, the
           reminder is created due 120 s after the time it returned, and it arrives in that private chat.
- subagent: e2e/subagent.yaml (M-668) — she spawns a subagent and waits for it; the child reports through
           send_message; her summary reaches the private chat exactly once although the same turn then
           answered the subagent's "finished" notice with [SILENT] (the bridge log shows that shape, so the
           run really covered the dsh 0.2.3-alpha.3 regression). Second chat (private 20005, ``SUBAGENT-ERR``):
           the step answering the notice gets 503 until dsh gives up (finish=error); the summary still arrives
           exactly once, with no delayed retry and no fallback text.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml


def chat(value) -> tuple[str, int] | None:
    return (str(value[0]), int(value[1])) if isinstance(value, (list, tuple)) and len(value) == 2 else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=["basics", "phase2", "restart", "clock", "subagent"])
    ap.add_argument("--scenario", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--llm-log")
    ap.add_argument("--bridge-log")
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
    elif args.mode == "clock":
        where = ("private", 20003)
        ok = [r for r in requests if r.get("status") == 200]
        warm = [r for r in ok if any("CLOCK-WARMUP" in t for t in r.get("turn_inputs") or [])]
        asks = [r for r in ok if any("NEEDS-CLOCK" in t for t in r.get("turn_inputs") or [])]
        offered = sorted({t for r in ok for t in r.get("tools") or [] if t and t.endswith("__now")})
        notes.append(f"clock tool offered: {offered or 'none'}")
        if offered != ["mcp__clock__now"]:
            failures.append(f"expected the clock tool mcp__clock__now to be offered, got {offered}")
        if not warm or not asks:
            failures.append(f"model requests missing (warm-up {len(warm)}, clock ask {len(asks)})")
        else:
            gap = asks[0]["t"] - warm[-1]["t"]
            notes.append(f"clock ask reached the model {gap:.1f}s after the warm-up turn")
            if gap >= 300:
                failures.append(f"the clock ask came {gap:.0f}s after the previous turn; the scenario needs < 300 s")
            notes.append(f"dsh time readings in that step (time-context, default interval): {asks[0].get('readings') or 'none'}")
        now_calls = [r for r in ok if (r.get("tool_call") or {}).get("name", "").endswith("__now")]
        notes.append(f"clock tool calls: {len(now_calls)}")
        if len(now_calls) != 1:
            failures.append(f"expected one call of the clock tool, got {len(now_calls)}")
        after_now = [r for r in ok if (r.get("tool_result_of") or "").endswith("__now")]
        result = after_now[0].get("tool_result") or "" if after_now else ""
        notes.append(f"clock tool result: {' '.join(result.split())[:200]!r}")
        stamp = re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00", result)
        if not stamp or "Asia/Shanghai" not in result:
            failures.append("the clock tool did not return an Asia/Shanghai time")
        schedules = [r for r in after_now if (r.get("tool_call") or {}).get("name", "").endswith("schedule_create")]
        if len(schedules) != 1:
            failures.append(f"expected one schedule_create right after the clock tool, got {len(schedules)}")
        elif stamp:
            rrule = schedules[0]["tool_call"]["arguments"]["rrule"]
            due = datetime.strptime(rrule.split("\n")[0], "DTSTART:%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            want = datetime.fromisoformat(stamp.group(0)) + timedelta(seconds=120)
            notes.append(f"reminder due {due.isoformat()} (clock tool time + 120 s = {want.astimezone(timezone.utc).isoformat()})")
            if due != want:
                failures.append("the reminder is not due 120 s after the time the clock tool returned")
        if sends_with("NO-CLOCK", where):
            failures.append("she answered NO-CLOCK: she could not tell the time")
        if len(sends_with("CLOCK-SCHEDULED", where, ok_only=True)) != 1:
            failures.append("no CLOCK-SCHEDULED reply in the private chat (the reminder was not created)")
        reminders = sends_with("REMINDER-FIRED", where, ok_only=True)
        notes.append(f"reminders delivered: {len(reminders)}")
        if len(reminders) != 1:
            failures.append(f"expected the two-minute reminder once in private 20003, got {len(reminders)}")
    elif args.mode == "subagent":
        where = ("private", 20004)

        def erring(r: dict) -> bool:  # a request of the SUBAGENT-ERR parent (private 20005)
            return any("SUBAGENT-ERR" in t for t in r.get("user_texts") or [])

        ok = [r for r in requests if r.get("status") == 200]
        called = [str((r.get("tool_call") or {}).get("name") or "") for r in ok]
        for tool in ("subagent", "wait_agent", "send_message"):  # one subagent flow per chat
            n = sum(1 for c in called if c == tool or c.endswith("__" + tool))
            notes.append(f"{tool} calls by the model: {n}")
            if n != 2:
                failures.append(f"expected two {tool} calls (one per chat), got {n}")
        summaries = [r for r in ok if (r.get("reply") or "").startswith("SUBAGENT-SUMMARY") and not erring(r)]
        notices = [r for r in ok if any("Background subagent" in t for t in r.get("turn_inputs") or []) and not erring(r)]
        notes.append(f"summary requests: {len(summaries)}; requests answering the finished notice: "
                     f"{[r.get('reply') for r in notices]}")
        if len(summaries) != 1:
            failures.append(f"expected her to write the summary once, got {len(summaries)}")
        if not notices or any(r.get("reply") != "[SILENT]" for r in notices):
            failures.append("the subagent's finished notice did not reach her as its own input answered [SILENT]")
        delivered = sends_with("SUBAGENT-SUMMARY", where, ok_only=True)
        notes.append(f"summaries delivered to private 20004: {len(delivered)}")
        if len(delivered) != 1:
            failures.append(f"expected the summary exactly once in private 20004, got {len(delivered)}")
        if [s for s in sends if chat(s.get("chat")) == where and "SUBAGENT-SUMMARY" not in (s.get("text") or "")]:
            failures.append("something other than the summary was sent to private 20004")
        if sends_with("NO-SUBAGENT-TOOL") or sends_with("WAITED-WITHOUT-RESULT"):
            failures.append("the subagent tools were missing or wait_agent returned without the result")
        log = Path(args.bridge_log).read_text(encoding="utf-8") if args.bridge_log and Path(args.bridge_log).exists() else ""
        same_turn = [line for line in log.splitlines() if "qq-private-20004: her last step was silent" in line]
        notes.append(f"bridge: {same_turn[0].split(' INFO ')[-1] if same_turn else 'no silent last step logged'}")
        if not same_turn:
            failures.append("the run did not reproduce the regression shape (summary, then [SILENT] to the notice in "
                            "the same turn); check the fake model's CHILD_FINISH_DELAY / SUMMARY_DELAY timing")
        # -- private 20005: the summary is written, then the notice step fails (finish=error)
        where_err = ("private", 20005)
        err_summaries = [r for r in ok if erring(r) and (r.get("reply") or "").startswith("SUBAGENT-SUMMARY")]
        failed_notice = [r for r in requests if erring(r) and r.get("status") == 503
                         and any("Background subagent" in t for t in r.get("turn_inputs") or [])]
        notes.append(f"20005: summary requests {len(err_summaries)}; 503 answers to the finished notice {len(failed_notice)}")
        if len(err_summaries) != 1:
            failures.append(f"20005: expected her to write the summary once, got {len(err_summaries)}")
        if not failed_notice:
            failures.append("20005: the step answering the finished notice never failed (shape not reproduced)")
        delivered_err = sends_with("SUBAGENT-SUMMARY", where_err, ok_only=True)
        notes.append(f"summaries delivered to private 20005: {len(delivered_err)}")
        if len(delivered_err) != 1:
            failures.append(f"20005: expected the summary exactly once, got {len(delivered_err)}")
        others = [s.get("text") for s in sends if chat(s.get("chat")) == where_err and "SUBAGENT-SUMMARY" not in (s.get("text") or "")]
        if others:
            failures.append(f"20005: something other than the summary was sent (fallback?): {others}")
        kept = [line for line in log.splitlines() if "qq-private-20005: turn ended with finish=error" in line
                and "completed answer(s); sending them" in line]
        retried = [line for line in log.splitlines() if "qq-private-20005" in line
                   and ("trying once more" in line or "fallback text" in line)]
        notes.append(f"bridge 20005: {kept[0].split(' WARNING ')[-1] if kept else 'no finish=error-with-answers line'}")
        if not kept:
            failures.append("20005: the bridge did not log sending the completed answers of a finish=error turn")
        if retried:
            failures.append(f"20005: the bridge retried or fell back although the summary was complete: {retried}")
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
