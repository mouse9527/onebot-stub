"""Assertions for the e2e job: stub report verdicts + what dsh sent to the model.

Usage: python check.py --scenario scenario.yaml --report out/report.json --llm-log llm.jsonl [--label run1]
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

# Tools that must not exist at all (shell, files, web, workflow / code execution, plugin manager, Office /
# document tools, runtime inspection, recommendation cards).
BANNED = re.compile(
    r"^(bash|pwsh|shell|exec|job|jobs_.*|read|write|edit|multi_?edit|apply_patch|glob|grep|ls|"
    r"(read|write|edit|list)_.*file.*|web_(search|fetch)|fetch|workflow.*|plugin_manager|cordis_.*|"
    r"office_.*|.*office.*|document_.*|present.*|ask_user_question|.*working_directory.*|.*recommend.*|.*action_card.*)$",
    re.IGNORECASE,
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--llm-log", required=True)
    ap.add_argument("--label", default="run")
    ap.add_argument("--min-requests", type=int, default=1)
    args = ap.parse_args()

    scenario = yaml.safe_load(Path(args.scenario).read_text(encoding="utf-8"))
    expected = {e["id"]: ("hit" if e["should_reply"] else "silent_ok") for e in scenario["events"] if "should_reply" in e}
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    target = report["targets"][0]
    verdicts = {e["id"]: e["verdict"] for e in target["events"] if e.get("should_reply") is not None}
    summary = target["summary"]

    requests = [json.loads(line) for line in Path(args.llm_log).read_text(encoding="utf-8").splitlines() if line.strip()]
    tools = sorted({t for r in requests for t in r["tools"] if t})
    banned = [t for t in tools if BANNED.match(t)]
    developer = sum(1 for r in requests if "developer" in r["roles"])
    max_completion = sum(1 for r in requests if r.get("max_completion_tokens") is not None)
    unauth = sum(1 for r in requests if not r.get("has_bearer"))
    unmentioned_texts = [e["text"] for e in scenario["events"] if e.get("should_reply") is False and e.get("text")]
    # An addressed turn renders as "<who> 对你说: <text>"; un-@ text may only appear as context lines.
    woke_on_unmentioned = [t for t in unmentioned_texts if any(f"对你说: {t}" in u for r in requests for u in r["user_texts"])]
    context_seen = [t for t in unmentioned_texts if any(t in u for r in requests for u in r["user_texts"])]

    failures = []
    if verdicts != expected:
        failures.append(f"verdicts {verdicts} != expected {expected}")
    if summary.get("unattributed_sends"):
        failures.append(f"{summary['unattributed_sends']} unattributed sends")
    if len(requests) < args.min_requests:
        failures.append(f"only {len(requests)} model requests")
    if banned:
        failures.append(f"banned tools offered to the model: {banned}")
    if developer:
        failures.append(f"{developer} requests used the developer role (compat.supportsDeveloperRole not applied)")
    if max_completion:
        failures.append(f"{max_completion} requests used max_completion_tokens (compat.maxTokensField not applied)")
    if unauth:
        failures.append(f"{unauth} requests without a bearer key (apiKeyEnv not resolved)")
    if woke_on_unmentioned:
        failures.append(f"un-@ messages woke the model: {woke_on_unmentioned}")

    lines = [
        f"### dsh e2e — {args.label}",
        "",
        "| event | expected | verdict |",
        "|---|---|---|",
        *[f"| {k} | {v} | {verdicts.get(k)} |" for k, v in expected.items()],
        "",
        f"- sends: {summary.get('sends')}, unattributed: {summary.get('unattributed_sends')}, "
        f"latency p50/max ms: {summary.get('latency_ms_p50')} / {summary.get('latency_ms_max')}",
        f"- model requests: {len(requests)}; models: {sorted({r['model'] for r in requests})}; "
        f"developer-role requests: {developer}; max_completion_tokens requests: {max_completion}",
        f"- tools offered to the model ({len(tools)}): {', '.join(f'`{t}`' for t in tools) or '(none)'}",
        f"- banned tools offered: {banned or 'none'}",
        f"- un-@ messages that reached the model as context of a later @: {context_seen or 'none'}",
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
