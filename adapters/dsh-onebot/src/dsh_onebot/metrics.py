"""Prometheus metrics for "stuck while the probes are green" (served at ``GET /metrics``).

The probes only say that the process is alive and the dsh runtime finished initializing; a runtime
that keeps every turn hanging, or a model route that fails every request, stays green. These metrics
show it on a dashboard instead (no alerting is wired here):

- per chat, the oldest input that is still unanswered (``*_oldest_pending_*``) and a ``*_chat_stalled``
  flag once it is older than ``BRIDGE_STALL_AFTER`` seconds. An input is answered only when her decision
  has really landed: a deliberate silence, a reply the OneBot side confirmed (or, in shadow mode, the
  recorded draft). A drafted reply whose send keeps failing leaves it pending, so a chat whose very first
  reply never gets out stalls just like one whose runtime hangs;
- per chat, how long it has waited for a delivered message since the first input after the last one
  (``*_awaiting_reply_seconds``, counted from the first input even before any reply ever succeeded), and
  when it last received input, last finished a turn and last delivered a message (0 = never). In judge
  mode most turns are deliberately silent, so this one is for reference;
- per chat, how many turns in a row ended with ``finish=error`` (reset by any turn that did not);
- counters of turns by outcome, sends, delayed retries and fallbacks.

Everything is kept in memory and rendered in the Prometheus text format, without a client library.
"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

PREFIX = "dsh_onebot"

#: Turn outcomes counted in ``dsh_onebot_turns_total``.
OUTCOMES = ("replied", "silent", "error", "timeout", "failed")


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    return "{" + ",".join(f'{k}="{_escape(str(v))}"' for k, v in sorted(labels.items())) + "}"


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


@dataclass
class ChatHealth:
    """What one chat (= one dsh Session) received and what came of it."""

    received: int = 0  # inputs that will be (or were) handed to her in a turn
    arrivals: dict[int, float] = field(default_factory=dict)  # input number -> wall time, unanswered only
    awaiting_since: float | None = None  # first input after the last delivered message
    last_received: float = 0.0
    last_turn_end: float = 0.0
    last_replied: float = 0.0
    error_streak: int = 0

    def oldest_pending(self) -> float | None:
        return min(self.arrivals.values()) if self.arrivals else None


class Metrics:
    def __init__(self, *, stall_after: float = 600.0, clock: Callable[[], float] = time.time) -> None:
        self.stall_after = stall_after
        self.clock = clock
        self.chats: dict[str, ChatHealth] = defaultdict(ChatHealth)
        self.counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
        self.info: dict[str, str] = {}
        self.gauges: dict[str, Callable[[], float]] = {}

    # ------------------------------------------------------------------ recording

    def inc(self, name: str, amount: float = 1.0, **labels: str) -> None:
        self.counters[(name, tuple(sorted(labels.items())))] += amount

    def received(self, chat: str) -> int:
        """One input for ``chat`` that a turn will cover; returns its number."""
        health = self.chats[chat]
        now = self.clock()
        health.received += 1
        health.arrivals[health.received] = now
        health.last_received = now
        if health.awaiting_since is None:
            health.awaiting_since = now
        return health.received

    def turn_finished(self, chat: str, outcome: str, kind: str) -> None:
        """One run of a turn ended with ``outcome`` (counts and the finish=error streak only).

        Whether its inputs are answered is decided later, by :meth:`handled`, once the answer landed.
        """
        health = self.chats[chat]
        self.inc("turns_total", outcome=outcome, kind=kind)
        if outcome in ("error", "timeout", "failed"):
            if outcome == "error":
                health.error_streak += 1
            return
        health.error_streak = 0
        health.last_turn_end = self.clock()

    def handled(self, chat: str, inputs: Iterable[int], *, delivered: bool = False) -> None:
        """Exactly these inputs are answered (silence, a confirmed send, a shadow record) or dropped.

        Only the inputs a turn actually carried: a silent judge turn never settles an earlier @ whose reply
        was lost. With ``delivered`` (the OneBot side confirmed this turn's reply) inputs received before the
        earliest of them are settled too: the chat demonstrably delivers again, and a lost reply is never
        resent (it stays counted in ``sends_total{result="failed"}``), so it would otherwise stay stalled forever.
        """
        health = self.chats[chat]
        inputs = list(inputs)
        for n in inputs:
            health.arrivals.pop(n, None)
        if delivered and inputs:
            cutoff = min(inputs)
            for n in [n for n in health.arrivals if n < cutoff]:
                del health.arrivals[n]

    def replied(self, chat: str) -> None:
        """A message reached the chat (the OneBot side confirmed the send)."""
        health = self.chats[chat]
        health.last_replied = self.clock()
        health.awaiting_since = None

    # ------------------------------------------------------------------ rendering

    def render(self) -> str:
        now = self.clock()
        out: list[str] = []

        def family(name: str, kind: str, help_: str, samples: list[tuple[dict[str, str], float]]) -> None:
            full = f"{PREFIX}_{name}"
            out.append(f"# HELP {full} {help_}")
            out.append(f"# TYPE {full} {kind}")
            for labels, value in samples:
                out.append(f"{full}{_labels(labels)} {_number(value)}")

        family("info", "gauge", "Static build information.", [(self.info, 1)])
        for name, getter in sorted(self.gauges.items()):
            try:
                value = float(getter())
            except Exception:  # a broken gauge must not break the whole page
                continue
            family(name, "gauge", name.replace("_", " ") + ".", [({}, value)])

        by_name: dict[str, list[tuple[dict[str, str], float]]] = defaultdict(list)
        for (name, labels), value in sorted(self.counters.items()):
            by_name[name].append((dict(labels), value))
        helps = {
            "events_total": "OneBot events by kind (after deduplication).",
            "duplicates_total": "Redelivered OneBot events that were dropped.",
            "turns_total": "Finished bridge turns by outcome and kind.",
            "sends_total": "Messages sent to the chat by result.",
            "fail_retries_total": "Delayed retries of addressed turns that failed, by result.",
            "fallbacks_total": "Fallback replies sent after an addressed turn failed twice.",
            "unsolicited_total": "Turns the bridge did not start (reminders, subagents) by result.",
            "shadow_records_total": "Shadow-mode records written, by decision.",
            "clock_calls_total": "Calls of her read-only clock tool (mcp__clock__now).",
        }
        for name in sorted(by_name):
            family(name, "counter", helps.get(name, name), by_name[name])

        chats = sorted(self.chats.items())

        def per_chat(fn: Callable[[ChatHealth], float | None]) -> list[tuple[dict[str, str], float]]:
            rows = []
            for chat, health in chats:
                value = fn(health)
                if value is not None:
                    rows.append(({"chat": chat}, value))
            return rows

        family("chat_received_total", "counter", "Inputs a turn covers (addressed messages, pokes, judged batches).",
               per_chat(lambda h: h.received))
        family("chat_pending", "gauge", "Inputs whose answer has not landed yet.",
               per_chat(lambda h: len(h.arrivals)))
        family("chat_oldest_pending_seconds", "gauge", "Age of the oldest unanswered input (0 = none).",
               per_chat(lambda h: round(now - h.oldest_pending(), 3) if h.oldest_pending() is not None else 0))
        family("chat_stalled", "gauge", "1 when the oldest pending input is older than BRIDGE_STALL_AFTER seconds.",
               per_chat(lambda h: 1 if h.oldest_pending() is not None and now - h.oldest_pending() > self.stall_after else 0))
        family("chat_error_streak", "gauge", "Turns in a row that ended with finish=error.",
               per_chat(lambda h: h.error_streak))
        family("chat_awaiting_reply_seconds", "gauge",
               "Seconds since the first input after the last delivered message (0 = nothing waiting).",
               per_chat(lambda h: round(now - h.awaiting_since, 3) if h.awaiting_since is not None else 0))
        family("chat_last_received_timestamp_seconds", "gauge", "Unix time of the last input (0 = never).",
               per_chat(lambda h: round(h.last_received, 3)))
        family("chat_last_turn_end_timestamp_seconds", "gauge", "Unix time of the last turn that did not fail (0 = never).",
               per_chat(lambda h: round(h.last_turn_end, 3)))
        family("chat_last_replied_timestamp_seconds", "gauge", "Unix time of the last message delivered to the chat (0 = never).",
               per_chat(lambda h: round(h.last_replied, 3)))
        return "\n".join(out) + "\n"
