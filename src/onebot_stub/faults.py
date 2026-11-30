"""Fault injection rules.

Two kinds of rules live in a scenario's ``faults`` list:

* **action faults** -- ``match`` + ``do``: change how the stub answers an action
  (failed retcode, ``status: async``, delayed reply, record-only/no reply, close the
  connection when the action arrives);
* **timed faults** -- ``at`` + ``do``: at a timeline offset of every round, drop the
  connection for a while or stop sending heartbeats for a while.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .util import parse_duration


@dataclass
class FaultDecision:
    label: str
    retcode: int | None = None
    message: str = ""
    status_async: bool = False
    delay: float = 0.0
    drop: bool = False
    close: bool = False


@dataclass
class ActionFault:
    action: str
    nth: set[int] | None = None
    every: int | None = None
    targets: set[str] | None = None
    retcode: int | None = None
    message: str = ""
    status_async: bool = False
    delay: float = 0.0
    drop: bool = False
    close: bool = False
    label: str = ""

    def applies_to(self, target: str) -> bool:
        return self.targets is None or target in self.targets

    def matches(self, action: str, count: int) -> bool:
        if self.action != "*" and self.action != action:
            return False
        if self.nth is not None:
            return count in self.nth
        if self.every is not None:
            return count % self.every == 0
        return True

    def decision(self) -> FaultDecision:
        return FaultDecision(
            label=self.label,
            retcode=self.retcode,
            message=self.message,
            status_async=self.status_async,
            delay=self.delay,
            drop=self.drop,
            close=self.close,
        )


@dataclass
class TimedFault:
    at: float
    kind: str  # "disconnect" | "stop_heartbeat"
    duration: float = 0.0
    targets: set[str] | None = None
    label: str = ""

    def applies_to(self, target: str) -> bool:
        return self.targets is None or target in self.targets


@dataclass
class FaultState:
    """Per-target counters for action faults."""

    rules: list[ActionFault]
    target: str
    counts: dict[str, int] = field(default_factory=dict)
    total: int = 0

    def decide(self, action: str) -> FaultDecision | None:
        self.total += 1
        self.counts[action] = self.counts.get(action, 0) + 1
        for rule in self.rules:
            if not rule.applies_to(self.target):
                continue
            count = self.total if rule.action == "*" else self.counts[action]
            if rule.matches(action, count):
                return rule.decision()
        return None


def _targets(raw: Any, where: str) -> set[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return {raw}
    if isinstance(raw, list) and all(isinstance(t, str) for t in raw):
        return set(raw)
    raise ValueError(f"{where}.targets: must be a target name or a list of names")


def _parse_action_fault(i: int, raw: dict) -> ActionFault:
    where = f"faults[{i}]"
    match = raw.get("match")
    do = raw.get("do")
    if not isinstance(match, dict) or not isinstance(do, dict):
        raise ValueError(f"{where}: action faults need 'match' and 'do' mappings")
    action = match.get("action")
    if not isinstance(action, str) or not action:
        raise ValueError(f"{where}.match.action: required (use '*' for any action)")
    rule = ActionFault(action=action, targets=_targets(raw.get("targets"), where))
    if "nth" in match:
        nth = match["nth"]
        values = nth if isinstance(nth, list) else [nth]
        if not values or not all(isinstance(v, int) and not isinstance(v, bool) and v >= 1 for v in values):
            raise ValueError(f"{where}.match.nth: must be a positive integer or a list of them")
        rule.nth = set(values)
    if "every" in match:
        every = match["every"]
        if not isinstance(every, int) or isinstance(every, bool) or every < 1:
            raise ValueError(f"{where}.match.every: must be a positive integer")
        rule.every = every

    known = {"retcode", "message", "status", "delay", "drop", "close"}
    unknown = set(do) - known
    if unknown:
        raise ValueError(f"{where}.do: unknown keys {sorted(unknown)} (known: {sorted(known)})")
    if "retcode" in do:
        rc = do["retcode"]
        if not isinstance(rc, int) or isinstance(rc, bool) or rc == 0:
            raise ValueError(f"{where}.do.retcode: must be a non-zero integer")
        rule.retcode = rc
    rule.message = str(do.get("message", ""))
    if "status" in do:
        if do["status"] != "async":
            raise ValueError(f"{where}.do.status: only 'async' is supported")
        rule.status_async = True
    if "delay" in do:
        rule.delay = parse_duration(do["delay"], field=f"{where}.do.delay")
    rule.drop = bool(do.get("drop", False))
    rule.close = bool(do.get("close", False))
    if not (rule.retcode or rule.status_async or rule.delay or rule.drop or rule.close):
        raise ValueError(f"{where}.do: nothing to do")
    if rule.retcode is not None and rule.status_async:
        raise ValueError(f"{where}.do: retcode and status: async are exclusive")
    parts = [f"{k}={v}" for k, v in do.items()]
    rule.label = str(raw.get("label") or f"{action}:" + ",".join(parts))
    return rule


def _parse_timed_fault(i: int, raw: dict) -> TimedFault:
    where = f"faults[{i}]"
    at = parse_duration(raw["at"], field=f"{where}.at")
    do = raw.get("do")
    if not isinstance(do, dict) or len(do) != 1:
        raise ValueError(f"{where}.do: timed faults need exactly one of disconnect / stop_heartbeat")
    (kind, spec), = do.items()
    if kind not in ("disconnect", "stop_heartbeat"):
        raise ValueError(f"{where}.do: unknown timed fault {kind!r}")
    duration = 0.0
    if isinstance(spec, dict):
        duration = parse_duration(spec.get("for", 0), field=f"{where}.do.{kind}.for")
    elif spec is True or spec is None:
        duration = 0.0
    else:
        duration = parse_duration(spec, field=f"{where}.do.{kind}")
    if kind == "stop_heartbeat" and duration <= 0:
        raise ValueError(f"{where}.do.stop_heartbeat: needs a positive 'for' duration")
    label = str(raw.get("label") or f"{kind}@{at:g}s/{duration:g}s")
    return TimedFault(at=at, kind=kind, duration=duration, targets=_targets(raw.get("targets"), where), label=label)


def parse_faults(raw: Any) -> tuple[list[ActionFault], list[TimedFault]]:
    if not isinstance(raw, list):
        raise ValueError("faults: must be a list")
    action_faults: list[ActionFault] = []
    timed_faults: list[TimedFault] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"faults[{i}]: must be a mapping")
        if "at" in item:
            timed_faults.append(_parse_timed_fault(i, item))
        else:
            action_faults.append(_parse_action_fault(i, item))
    timed_faults.sort(key=lambda f: f.at)
    return action_faults, timed_faults
