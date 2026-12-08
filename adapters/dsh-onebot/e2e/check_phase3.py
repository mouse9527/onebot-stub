"""Assertions for the M-656 e2e runs (dsh 0.2.3-alpha.3, real runtime, fake model).

Usage:
  python check_phase3.py --mode reliability --scenario e2e/phase3.yaml --report out/report.json \
                         --llm-log llm.jsonl --metrics metrics.txt --bridge-log bridge.log
  python check_phase3.py --mode shadow --scenario scenarios/group-basics.yaml --report out/report.json \
                         [--report out2/report.json ...] --shadow-log shadow.jsonl --metrics metrics.txt --llm-log llm.jsonl

- reliability: the edit_my_persona MCP tools are offered and a call goes through (handshake); an @ whose
  model requests fail until the bridge's delayed retry is answered by that retry; an @ whose model route
  stays down is answered with the fallback text; dsh retried the requests itself first; the failures show
  in /metrics and as WARNING log lines;
- shadow: nothing was sent to the stub, the shadow log holds her decisions (speak and silent), and she was
  offered no tool that outlives the turn: no MCP tool except the read-only clock (DSH_PATCHES with the
  persona / memory servers is not loaded) and no schedule_create; asked to edit her persona she could not;
  asked for a reminder she could still read the time through mcp__clock__now (M-663).
Exit 1 on failure; appends a markdown summary to $GITHUB_STEP_SUMMARY when set.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

import yaml

FALLBACK = "刚刚走神了，等下再回你"
SEED = "e2e 种子人设"  # what run.sh commits to the persona repository before the reliability run


def body(send: dict) -> str:
    """A send's text without the ``[reply]`` the stub renders for a quoted reply segment."""
    text = (send.get("text") or "").strip()
    return text[len("[reply]"):].strip() if text.startswith("[reply]") else text


def metric(page: str, name: str, **labels: str) -> float | None:
    want = "dsh_onebot_" + name
    if labels:
        want += "{" + ",".join(f'{k}="{v}"' for k, v in sorted(labels.items())) + "}"
    for line in page.splitlines():
        if line.startswith(want + " "):
            return float(line.rsplit(" ", 1)[-1])
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=["reliability", "shadow"])
    ap.add_argument("--scenario", required=True)
    ap.add_argument("--report", required=True, action="append")
    ap.add_argument("--llm-log")
    ap.add_argument("--metrics")
    ap.add_argument("--bridge-log")
    ap.add_argument("--shadow-log")
    args = ap.parse_args()

    scenario = yaml.safe_load(Path(args.scenario).read_text(encoding="utf-8"))
    targets = [json.loads(Path(r).read_text(encoding="utf-8"))["targets"][0] for r in args.report]
    target = targets[0]
    sends = [s for t in targets for s in t["sends"]]
    page = Path(args.metrics).read_text(encoding="utf-8") if args.metrics and Path(args.metrics).exists() else ""
    failures: list[str] = []
    notes: list[str] = []

    if args.mode == "reliability":
        expected = {e["id"]: "hit" for e in scenario["events"] if e.get("should_reply")}
        verdicts = {e["id"]: e["verdict"] for e in target["events"] if e.get("should_reply") is not None}
        if verdicts != expected:
            failures.append(f"verdicts {verdicts} != expected {expected}")
        requests = [json.loads(line) for line in Path(args.llm_log).read_text(encoding="utf-8").splitlines() if line.strip()]
        tools = sorted({t for r in requests for t in r.get("tools") or [] if t})
        persona_tools = [t for t in tools if re.search(r"(get|edit)_my_persona$", t)]
        notes.append(f"persona MCP tools offered: {persona_tools or 'none'}")
        if len(persona_tools) < 2:
            failures.append("edit_my_persona MCP tools were not offered (handshake failed?)")

        def texts(marker: str) -> list[str]:
            return [body(s) for s in sends if marker in body(s)]

        persona = texts("PERSONA-RESULT")
        notes.append(f"persona tool result relayed: {persona[:1]}")
        if len(persona) != 1 or "version" not in persona[0] or SEED not in persona[0]:
            failures.append("the get_my_persona call did not come back with the seeded persona and its version")
        flaky_503 = [r for r in requests if r.get("status") == 503 and any("LLM-FLAKY" in t for t in r.get("turn_inputs") or [])]
        down_503 = [r for r in requests if r.get("status") == 503 and any("LLM-DOWN" in t for t in r.get("turn_inputs") or [])]
        notes.append(f"503 answers: LLM-FLAKY {len(flaky_503)}, LLM-DOWN {len(down_503)} (dsh's own retries included)")
        if len(flaky_503) < 2:
            failures.append("dsh did not retry the failing model request itself before giving up")
        if len(down_503) < 2 * len(flaky_503):
            failures.append("the down model route was not tried again by the bridge's delayed retry")
        flaky = texts("LLM-FLAKY")
        if len(flaky) != 1 or flaky[0] == FALLBACK:
            failures.append(f"the delayed retry did not answer the flaky @: {flaky}")
        fallback = [s for s in sends if body(s) == FALLBACK]
        notes.append(f"fallback replies: {len(fallback)}")
        if len(fallback) != 1:
            failures.append(f"expected exactly one fallback reply, got {len(fallback)}")
        if texts("LLM-DOWN"):
            failures.append("a failed run's text reached the chat")
        for name, labels, want in (("fallbacks_total", {}, 1), ("fail_retries_total", {"result": "ok"}, 1),
                                   ("fail_retries_total", {"result": "failed"}, 1),
                                   ("chat_error_streak", {"chat": "qq-group-30003"}, 2)):
            got = metric(page, name, **labels)
            notes.append(f"metric {name}{labels or ''} = {got}")
            if got != want:
                failures.append(f"metric {name}{labels} = {got}, expected {want}")
        if args.bridge_log:
            log = Path(args.bridge_log).read_text(encoding="utf-8", errors="replace")
            warned = [line for line in log.splitlines() if " WARNING " in line and "finish=error" in line]
            notes.append(f"WARNING lines with finish=error: {len(warned)}")
            if len(warned) < 3:
                failures.append("finish=error was not logged as WARNING for every failed turn")
    else:
        shadow = [json.loads(line) for line in Path(args.shadow_log).read_text(encoding="utf-8").splitlines() if line.strip()]
        decisions: dict[str, int] = {}
        for r in shadow:
            decisions[r.get("decision")] = decisions.get(r.get("decision"), 0) + 1
        notes.append(f"stub saw {len(sends)} sends; shadow records by decision: {decisions}")
        if sends:
            failures.append(f"shadow mode sent {len(sends)} message(s)")
        if not decisions.get("speak") or not decisions.get("silent"):
            failures.append("shadow log lacks speak and/or silent decisions")
        missing = [r for r in shadow if not {"t", "chat", "kind", "decision", "draft", "input"} <= set(r)]
        if missing:
            failures.append(f"{len(missing)} shadow records lack fields")
        for r in shadow[:6]:
            notes.append(f"`{r.get('chat')} {r.get('kind')} {r.get('decision')} {(r.get('draft') or '')[:30]!r}`")
        if metric(page, "shadow_records_total", decision="speak") != decisions.get("speak"):
            failures.append("shadow_records_total does not match the shadow log")
        if args.llm_log:
            requests = [json.loads(line) for line in Path(args.llm_log).read_text(encoding="utf-8").splitlines() if line.strip()]
            tools = sorted({t for r in requests for t in r.get("tools") or [] if t})
            clock_tool = "mcp__clock__now"  # read only (M-663): offered in shadow mode on purpose
            writable = [t for t in tools if t != clock_tool
                        and (t.startswith("mcp__") or t.endswith("schedule_create") or "my_persona" in t)]
            notes.append(f"tools offered in shadow mode ({len(tools)}): {', '.join(f'`{t}`' for t in tools) or '(none)'}")
            if not requests:
                failures.append("no model requests in shadow mode")
            if writable:
                failures.append(f"shadow mode offered tools that outlive the turn: {writable}")
            if clock_tool not in tools:
                failures.append("the read-only clock tool was not offered in shadow mode")
            others = [r["tool_call"]["name"] for r in requests if r.get("tool_call") and r["tool_call"]["name"] != clock_tool]
            if others:
                failures.append(f"the model called a tool other than the clock in shadow mode: {others}")
        drafts = [r.get("draft") or "" for r in shadow]
        if not any("NO-EDIT-TOOL" in d for d in drafts):
            failures.append("the persona-edit probe did not reach her in shadow mode (no NO-EDIT-TOOL draft)")
        now_drafts = [d for d in drafts if d.startswith("NOW-IS ")]
        notes.append(f"clock probe drafts: {now_drafts}")
        if len(now_drafts) != 1 or not re.search(r"T\d{2}:\d{2}:\d{2}\+08:00$", now_drafts[0]):
            failures.append("in shadow mode she could not read the time through the clock tool (no NOW-IS draft)")

    lines = [f"### dsh e2e M-656 — {args.mode}", "", *[f"- {n}" for n in notes], "",
             "**PASS**" if not failures else "**FAIL**\n\n" + "\n".join(f"- {f}" for f in failures), ""]
    text = "\n".join(lines)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
