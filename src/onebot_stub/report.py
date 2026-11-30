"""Turn recordings into a "should reply / should stay silent" comparison report."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any

from . import protocol

HIT = "hit"  # should reply, replied
MISSED = "missed"  # should reply, stayed silent
SILENT_OK = "silent_ok"  # should stay silent, stayed silent
FALSE_REPLY = "false_reply"  # should stay silent, replied
UNLABELED = "unlabeled"

NOT_ATTRIBUTABLE = {"recall", "raw"}


@dataclass
class SendRecord:
    t: float
    round: int | None
    action: str
    chat: tuple[str, int] | None
    text: str
    event: str | None = None  # "round:id"
    method: str | None = None  # "reply" | "window"
    ambiguous: bool = False
    fault: str | None = None
    run: str | None = None


@dataclass
class EventResult:
    round: int
    id: str
    kind: str
    chat: tuple[str, int] | None
    should_reply: bool | None
    t: float
    text: str | None
    message_id: int | None
    replies: int = 0
    first_reply_ms: float | None = None
    verdict: str = UNLABELED
    ambiguous: bool = False
    run: str | None = None

    @property
    def key(self) -> str:
        base = f"{self.round}:{self.id}"
        return f"{self.run}/{base}" if self.run else base


@dataclass
class TargetReport:
    target: str
    notes: str = ""
    scenario: str = ""
    runs: list[str] = field(default_factory=list)
    rounds: int = 0
    events: list[EventResult] = field(default_factory=list)
    dropped: list[dict] = field(default_factory=list)
    sends: list[SendRecord] = field(default_factory=list)
    action_counts: dict[str, int] = field(default_factory=dict)
    faults_applied: int = 0
    disconnects: int = 0
    connect_failed: int = 0
    auth_failed: int = 0

    def summary(self) -> dict[str, Any]:
        labeled = [e for e in self.events if e.should_reply is not None]
        counts = {v: sum(1 for e in labeled if e.verdict == v) for v in (HIT, MISSED, SILENT_OK, FALSE_REPLY)}
        should = counts[HIT] + counts[MISSED]
        silent = counts[SILENT_OK] + counts[FALSE_REPLY]
        latencies = sorted(e.first_reply_ms for e in self.events if e.first_reply_ms is not None)
        return {
            "runs": len(self.runs) or 1,
            "rounds": self.rounds,
            "events_injected": len(self.events),
            "events_dropped": len(self.dropped),
            "should_reply": should,
            "hit": counts[HIT],
            "missed": counts[MISSED],
            "should_silent": silent,
            "silent_ok": counts[SILENT_OK],
            "false_reply": counts[FALSE_REPLY],
            "accuracy": _ratio(counts[HIT] + counts[SILENT_OK], len(labeled)),
            "hit_rate": _ratio(counts[HIT], should),
            "false_reply_rate": _ratio(counts[FALSE_REPLY], silent),
            "latency_ms_p50": _percentile(latencies, 50),
            "latency_ms_p90": _percentile(latencies, 90),
            "latency_ms_max": latencies[-1] if latencies else None,
            "sends": len(self.sends),
            "unattributed_sends": sum(1 for s in self.sends if s.event is None),
            "ambiguous_sends": sum(1 for s in self.sends if s.ambiguous),
            "actions": sum(self.action_counts.values()),
            "faults_applied": self.faults_applied,
            "disconnects": self.disconnects,
            "connect_failed": self.connect_failed,
            "auth_failed": self.auth_failed,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "notes": self.notes,
            "scenario": self.scenario,
            "runs": self.runs,
            "summary": self.summary(),
            "events": [asdict(e) for e in self.events],
            "dropped": self.dropped,
            "sends": [asdict(s) for s in self.sends],
            "action_counts": self.action_counts,
        }


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    rank = max(1, math.ceil(pct / 100 * len(values)))
    return values[rank - 1]


def _chat(value: Any) -> tuple[str, int] | None:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return (str(value[0]), int(value[1]))
    return None


def runs_in(records: list[dict]) -> list[str]:
    """Run ids found in a recording, in order of first appearance (old files: none)."""
    seen: dict[str, None] = {}
    for r in records:
        run = r.get("run")
        if run:
            seen.setdefault(str(run), None)
    return list(seen)


def select_run(records: list[dict], run: str | None = "latest") -> list[dict]:
    """Pick one run out of an appended recording.

    ``"latest"`` (default) = the last run in the file, i.e. what ``run`` reported
    online; ``"all"`` = every run (kept apart by run id inside :func:`analyze`);
    anything else = that run id (:class:`KeyError` if absent).
    """
    runs = runs_in(records)
    if run in (None, "all") or not runs:
        return records
    wanted = runs[-1] if run == "latest" else run
    if wanted not in runs:
        raise KeyError(f"run {wanted!r} not in recording (runs: {', '.join(runs)})")
    return [r for r in records if r.get("run") == wanted]


def analyze(records: list[dict], *, window: float = 120.0) -> TargetReport:
    """Attribute every ``send_*`` to an injected event and grade the events.

    Attribution: a ``reply`` segment pointing at an injected message wins; otherwise
    the latest event in the same chat within ``window`` real seconds before the send.
    When more than one event in the window carries a different label the send is
    flagged ``ambiguous`` (needs a human look).

    Records of different runs (``run`` id; one file may hold several, see
    :func:`select_run`) never mix: times, rounds and message ids restart with every
    run, so events, message-id lookups and windows are all scoped to the run.
    """
    target = next((r.get("target") for r in records if r.get("target")), "?")
    report = TargetReport(target=target)
    report.runs = runs_in(records)
    rounds: set[tuple[str | None, int]] = set()
    send_segments: list[list[dict]] = []
    for r in records:
        rtype = r.get("type")
        run = r.get("run") or None
        if rtype == "session_start":
            report.notes = r.get("notes") or ""
            report.scenario = r.get("scenario") or ""
        elif rtype == "round_start":
            rounds.add((run, int(r.get("round", 0))))
        elif rtype == "event":
            report.events.append(
                EventResult(
                    round=int(r.get("round", 0)),
                    id=str(r.get("id")),
                    kind=str(r.get("kind")),
                    chat=_chat(r.get("chat")),
                    should_reply=r.get("should_reply"),
                    t=float(r.get("t", 0.0)),
                    text=r.get("text"),
                    message_id=r.get("message_id"),
                    run=run,
                )
            )
        elif rtype == "event_dropped":
            report.dropped.append(
                {k: r.get(k) for k in ("run", "round", "id", "kind", "reason", "should_reply", "t")}
            )
        elif rtype == "action":
            action = str(r.get("action"))
            report.action_counts[action] = report.action_counts.get(action, 0) + 1
            if r.get("fault"):
                report.faults_applied += 1
            if action in protocol.SEND_ACTIONS:
                params = r.get("params") if isinstance(r.get("params"), dict) else {}
                segments = protocol.normalize_message(params.get("message"), auto_escape=bool(params.get("auto_escape")))
                report.sends.append(
                    SendRecord(
                        t=float(r.get("t_recv", r.get("t", 0.0))),
                        round=r.get("round"),
                        action=action,
                        chat=protocol.chat_of_send(action, params),
                        text=protocol.plain_text(segments),
                        fault=r.get("fault"),
                        run=run,
                    )
                )
                send_segments.append(segments)
        elif rtype == "fault":
            report.faults_applied += 1
        elif rtype == "disconnect":
            report.disconnects += 1
        elif rtype == "connect_failed":
            report.connect_failed += 1
        elif rtype == "auth_failed":
            report.auth_failed += 1
    report.rounds = len(rounds)

    by_message_id = {(e.run, e.message_id): e for e in report.events if e.message_id is not None}
    by_key = {e.key: e for e in report.events}
    for send, segments in zip(report.sends, send_segments):
        chosen: EventResult | None = None
        for mid in protocol.reply_ids(segments):
            if (send.run, mid) in by_message_id:
                chosen = by_message_id[(send.run, mid)]
                send.method = "reply"
                break
        if chosen is None and send.chat is not None:
            candidates = [
                e
                for e in report.events
                if e.run == send.run and e.chat == send.chat and e.kind not in NOT_ATTRIBUTABLE
                and e.t <= send.t and send.t - e.t <= window
            ]
            if candidates:
                chosen = max(candidates, key=lambda e: e.t)
                send.method = "window"
                labels = {e.should_reply for e in candidates}
                send.ambiguous = len(candidates) > 1 and len(labels) > 1
        if chosen is not None:
            send.event = chosen.key
            chosen.replies += 1
            latency = round((send.t - chosen.t) * 1000, 1)
            if chosen.first_reply_ms is None or latency < chosen.first_reply_ms:
                chosen.first_reply_ms = max(0.0, latency)
            if send.ambiguous:
                chosen.ambiguous = True

    for e in by_key.values():
        if e.should_reply is True:
            e.verdict = HIT if e.replies else MISSED
        elif e.should_reply is False:
            e.verdict = FALSE_REPLY if e.replies else SILENT_OK
        else:
            e.verdict = UNLABELED
    return report


# --------------------------------------------------------------------------- rendering

def _fmt_ratio(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def _fmt_ms(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value / 1000:.1f} s" if value >= 1000 else f"{value:.0f} ms"


SUMMARY_ROWS = [
    ("说明 / 群策略", lambda r, s: (r.notes or "—").replace("|", "/").replace("\n", " ")),
    ("运行次数", lambda r, s: str(s["runs"])),
    ("轮数", lambda r, s: str(s["rounds"])),
    ("注入事件", lambda r, s: str(s["events_injected"])),
    ("未送达事件（断连等）", lambda r, s: str(s["events_dropped"])),
    ("应开口样本", lambda r, s: str(s["should_reply"])),
    ("命中", lambda r, s: str(s["hit"])),
    ("应开口却沉默", lambda r, s: str(s["missed"])),
    ("应沉默样本", lambda r, s: str(s["should_silent"])),
    ("正确沉默", lambda r, s: str(s["silent_ok"])),
    ("应沉默却开口", lambda r, s: str(s["false_reply"])),
    ("准确率", lambda r, s: _fmt_ratio(s["accuracy"])),
    ("命中率", lambda r, s: _fmt_ratio(s["hit_rate"])),
    ("误开口率", lambda r, s: _fmt_ratio(s["false_reply_rate"])),
    ("首次回复延迟 p50", lambda r, s: _fmt_ms(s["latency_ms_p50"])),
    ("首次回复延迟 p90", lambda r, s: _fmt_ms(s["latency_ms_p90"])),
    ("首次回复延迟 max", lambda r, s: _fmt_ms(s["latency_ms_max"])),
    ("发出消息数", lambda r, s: str(s["sends"])),
    ("未归属的消息", lambda r, s: str(s["unattributed_sends"])),
    ("归属有歧义（待人工）", lambda r, s: str(s["ambiguous_sends"])),
    ("收到 action 总数", lambda r, s: str(s["actions"])),
    ("触发的故障", lambda r, s: str(s["faults_applied"])),
    ("断连次数", lambda r, s: str(s["disconnects"])),
    ("连接失败次数", lambda r, s: str(s["connect_failed"])),
    ("鉴权失败次数", lambda r, s: str(s["auth_failed"])),
]

_VERDICT_ZH = {HIT: "命中", MISSED: "应开口却沉默", SILENT_OK: "正确沉默", FALSE_REPLY: "应沉默却开口", UNLABELED: "未标注"}


def render_markdown(reports: list[TargetReport], *, window: float = 120.0) -> str:
    lines: list[str] = []
    scenario = next((r.scenario for r in reports if r.scenario), "")
    lines.append(f"# onebot-stub 对照报告：{scenario or '未命名场景'}")
    lines.append("")
    lines.append(
        f"归属规则：消息里的 reply 段优先；否则归到同一会话、发出前 {window:g} 秒内最近的一条事件。"
        "同一窗口里有多条期望不同的事件时标「待人工」。LLM 输出不可重放，只比较开口 / 沉默。"
    )
    lines.append("")
    summaries = [r.summary() for r in reports]
    lines.append("| 指标 | " + " | ".join(r.target for r in reports) + " |")
    lines.append("|---|" + "---|" * len(reports))
    for label, fn in SUMMARY_ROWS:
        lines.append(f"| {label} | " + " | ".join(fn(r, s) for r, s in zip(reports, summaries)) + " |")
    lines.append("")

    # per-event table, aggregated across rounds
    order: list[str] = []
    meta: dict[str, EventResult] = {}
    for r in reports:
        for e in r.events:
            if e.id not in meta:
                order.append(e.id)
                meta[e.id] = e
    if order:
        lines.append("## 逐条事件（多轮时为「开口轮数 / 送达轮数」）")
        lines.append("")
        lines.append("| 事件 | 类型 | 期望 | 内容 | " + " | ".join(r.target for r in reports) + " |")
        lines.append("|---|---|---|---|" + "---|" * len(reports))
        for eid in order:
            m = meta[eid]
            expect = {True: "开口", False: "沉默", None: "—"}[m.should_reply]
            text = (m.text or "").replace("|", "/").replace("\n", " ")
            if len(text) > 40:
                text = text[:39] + "…"
            cells = []
            for r in reports:
                rows = [e for e in r.events if e.id == eid]
                if not rows:
                    cells.append("未送达")
                    continue
                replied = sum(1 for e in rows if e.replies)
                lat = sorted(e.first_reply_ms for e in rows if e.first_reply_ms is not None)
                mark = ""
                if m.should_reply is True and replied < len(rows):
                    mark = " ✗"
                elif m.should_reply is False and replied:
                    mark = " ✗"
                elif m.should_reply is not None:
                    mark = " ✓"
                cell = f"{replied}/{len(rows)}{mark}"
                if lat:
                    cell += f"（{_fmt_ms(_percentile(lat, 50))}）"
                if any(e.ambiguous for e in rows):
                    cell += " 待人工"
                cells.append(cell)
            lines.append(f"| {eid} | {m.kind} | {expect} | {text} | " + " | ".join(cells) + " |")
        lines.append("")

    mistakes = [(r, e) for r in reports for e in r.events if e.verdict in (MISSED, FALSE_REPLY)]
    if mistakes:
        lines.append("## 判错明细")
        lines.append("")
        for r, e in mistakes:
            target = r.target
            where = f"运行 {e.run} " if e.run and len(r.runs) > 1 else ""
            lines.append(f"- `{target}` {where}第 {e.round} 轮 `{e.id}`：{_VERDICT_ZH[e.verdict]}（{(e.text or e.kind)[:60]}）")
        lines.append("")
    unattributed = [(r.target, s) for r in reports for s in r.sends if s.event is None]
    if unattributed:
        lines.append("## 未归属的消息")
        lines.append("")
        for target, s in unattributed:
            chat = f"{s.chat[0]}:{s.chat[1]}" if s.chat else "?"
            lines.append(f"- `{target}` t={s.t:.1f}s `{s.action}` → {chat}：{s.text[:60]}")
        lines.append("")
    return "\n".join(lines)


def render_json(reports: list[TargetReport]) -> dict[str, Any]:
    return {"targets": [r.to_dict() for r in reports]}
