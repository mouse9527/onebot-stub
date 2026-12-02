"""Who started a dsh turn, and what did it answer — read from the runtime's session events.

dsh 0.2.2-rc.2 has no IM subsystem: a scheduled reminder (or a finished background subagent)
wakes the chat's Session inside the runtime, and nothing on the SDK wire hands that turn's reply
to the bridge. The runtime does stream every Session's log events as ``session.event``
notifications, so the bridge follows them per turn:

- ``turn/start`` opens a turn;
- each ``user/message`` is one input the turn consumed (``source.kind`` is ``user`` for SDK
  input, ``schedule`` for reminders and schedule notices, ``runtime-context`` for the runtime's
  own context block);
- the last ``assistant/message`` of the turn is its reply;
- ``turn/end`` closes it.

A turn that consumed bridge input (our prompts always start with ``[QQ ``) belongs to the
bridge run that queued it; the bridge sends its reply itself. A turn that consumed only other
input is *unsolicited*: the bridge forwards its reply to the chat of that Session.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: Every prompt the bridge sends starts with this (see message.build_*_prompt).
BRIDGE_PREFIX = "[QQ "

_IGNORED_SOURCES = {"runtime-context"}


def _message(data: Any) -> dict | None:
    """The message carried by a user/assistant event (bare, or under ``message``)."""
    if not isinstance(data, dict):
        return None
    inner = data.get("message")
    return inner if isinstance(inner, dict) else data


def message_text(message: dict | None) -> str:
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")


def source_kind(message: dict | None) -> str | None:
    source = message.get("source") if isinstance(message, dict) else None
    kind = source.get("kind") if isinstance(source, dict) else None
    return kind if isinstance(kind, str) else None


def is_bridge_input(message: dict | None) -> bool:
    return source_kind(message) in (None, "user") and message_text(message).lstrip().startswith(BRIDGE_PREFIX)


@dataclass
class Turn:
    bridge: bool = False  # consumed at least one bridge prompt
    triggers: list[str] = field(default_factory=list)  # source kinds of other consumed input
    preview: str = ""  # first line of the first other input, for logs
    reply: str | None = None  # text of the last assistant message

    def consume(self, message: dict | None) -> None:
        kind = source_kind(message)
        if kind in _IGNORED_SOURCES:
            return
        if is_bridge_input(message):
            self.bridge = True
            return
        self.triggers.append(kind or "?")
        if not self.preview:
            self.preview = message_text(message).strip().splitlines()[0][:80] if message_text(message).strip() else ""

    @property
    def unsolicited(self) -> bool:
        return bool(self.triggers) and not self.bridge


@dataclass(frozen=True)
class Unsolicited:
    """A finished turn the bridge did not start."""

    session_id: str
    reply: str
    triggers: tuple[str, ...]
    preview: str


class TurnTracker:
    """Folds ``session.event`` notifications into per-Session turns (single-threaded use)."""

    def __init__(self) -> None:
        self._turns: dict[str, Turn] = {}

    def reset(self) -> None:
        """Forget open turns (the runtime they ran on is gone)."""
        self._turns.clear()

    def feed(self, method: str, payload: dict) -> Unsolicited | None:
        if method != "session.event" or not isinstance(payload, dict):
            return None
        session_id = payload.get("sessionId")
        event = payload.get("event")
        if not isinstance(session_id, str) or not isinstance(event, dict):
            return None
        kind = event.get("type")
        data = event.get("data")
        if kind == "turn/start":
            self._turns[session_id] = Turn()
            return None
        turn = self._turns.get(session_id)
        if turn is None:
            return None
        if kind == "user/message":
            turn.consume(_message(data))
        elif kind == "assistant/message":
            turn.reply = message_text(_message(data))
        elif kind == "turn/end":
            del self._turns[session_id]
            if turn.unsolicited:
                return Unsolicited(session_id, (turn.reply or "").strip(), tuple(turn.triggers), turn.preview)
        return None


def bridge_reply(events: list[dict], fallback: str) -> str:
    """The reply of the bridge's own turns in one run's root events.

    ``Session.run`` returns the last assistant text before the Session went idle, which can belong
    to a reminder turn queued right behind ours; that one is forwarded separately, so the bridge
    answers with the last reply of a turn that consumed its own prompt. Without turn structure in
    ``events`` the SDK's ``fallback`` is used.
    """
    turn: Turn | None = None
    seen_turn = False
    reply: str | None = None
    for event in events:
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        data = event.get("data")
        if kind == "turn/start":
            turn, seen_turn = Turn(), True
        elif turn is None:
            continue
        elif kind == "user/message":
            turn.consume(_message(data))
        elif kind == "assistant/message":
            turn.reply = message_text(_message(data))
        elif kind == "turn/end":
            if turn.bridge and turn.reply is not None:
                reply = turn.reply
            turn = None
    if turn is not None and turn.bridge and turn.reply is not None:
        reply = turn.reply
    if not seen_turn or reply is None:
        return fallback
    return reply
