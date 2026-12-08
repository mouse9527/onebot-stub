"""Who started a dsh turn, and what did it answer — read from the runtime's session events.

dsh has no IM subsystem: a scheduled reminder (or a finished background subagent) wakes the
chat's Session inside the runtime, and nothing on the SDK wire hands that turn's reply to the
bridge. The runtime does stream every Session's log events as ``session.event`` notifications,
so the bridge follows them per turn:

- ``turn/start`` opens a turn;
- each ``user/message`` is one input the turn consumed (``source.kind`` is ``user`` for SDK
  input, ``schedule`` for reminders and schedule notices, ``agent-message`` for a message a
  subagent sent, ``subagent-settled`` for "a background subagent finished", ``runtime-context``
  for the runtime's own context block);
- each ``assistant/message`` without a tool call ends one step with an answer; a turn can hold
  several such steps (see below);
- ``turn/end`` closes it.

A turn that consumed bridge input (our prompts always start with ``[QQ ``) belongs to the
bridge run that queued it; the bridge sends its reply itself. A turn that consumed only other
input is *unsolicited*: the bridge forwards its reply to the chat of that Session.

What a turn says (M-668): input that arrives while a turn runs is spliced into its next step, so
one turn can answer several times. Since dsh 0.2.3-alpha.3 a subagent that reports through
``send_message`` reaches its parent as an ``agent-message`` and its "finished" notice
(``subagent-settled``) follows as a separate input: she writes the summary in one step and
answers the notice with ``[SILENT]`` in the next (0.2.2-rc.2 delivered both as one notice, one
step). ``[SILENT]`` only means "nothing to add to this step", so the turn's replies are all its
non-silent step answers, in order; an identical answer repeated right after itself is sent once.
Text that accompanies a tool call is narration on the way to an answer and is never sent, unless
the turn ends without any step answer (then its last assistant text is used, as before).

A later step can also fail: the model requests of the step answering the "finished" notice run out of
dsh's retries and the turn ends with ``finish=error``. dsh writes a failed request as
``assistant/attempt``, never as ``assistant/message``, so the step answers recorded before it are
complete answers; :meth:`Turn.answered` lists them (without the last-text fallback, which on a failed
turn may be narration) and the bridge still sends them instead of retrying or answering the fallback text.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .message import is_silent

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


_TOOL_CALL_BLOCKS = {"tool-call", "tool_call", "toolCall", "tool-use", "tool_use"}


def has_tool_call(message: dict | None) -> bool:
    """Whether an assistant message requests a tool (its step goes on with the tool's result)."""
    if not isinstance(message, dict):
        return False
    if message.get("tool_calls") or message.get("toolCalls"):
        return True
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") in _TOOL_CALL_BLOCKS for b in content)


def source_kind(message: dict | None) -> str | None:
    source = message.get("source") if isinstance(message, dict) else None
    kind = source.get("kind") if isinstance(source, dict) else None
    return kind if isinstance(kind, str) else None


def is_bridge_input(message: dict | None) -> bool:
    return source_kind(message) in (None, "user") and message_text(message).lstrip().startswith(BRIDGE_PREFIX)


def _said(texts: list[str]) -> tuple[str, ...]:
    """Non-silent texts in order, an identical text repeated right after itself kept once."""
    out: list[str] = []
    for text in texts:
        text = text.strip()
        if is_silent(text) or (out and out[-1] == text):
            continue
        out.append(text)
    return tuple(out)


@dataclass
class Turn:
    bridge: bool = False  # consumed at least one bridge prompt
    triggers: list[str] = field(default_factory=list)  # source kinds of other consumed input
    preview: str = ""  # first line of the first other input, for logs
    reply: str | None = None  # text of the last assistant message
    answers: list[str] = field(default_factory=list)  # texts of the assistant messages without a tool call

    def answer(self, message: dict | None) -> None:
        self.reply = message_text(message)
        if not has_tool_call(message):
            self.answers.append(self.reply)

    def replies(self) -> tuple[str, ...]:
        """What she said in this turn, in order; empty when she stayed silent (see the module doc)."""
        return _said(self.answers if self.answers else [self.reply or ""])

    def answered(self) -> tuple[str, ...]:
        """Her completed non-silent step answers only (no last-text fallback): what a failed turn still said."""
        return _said(self.answers)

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
    reply: str  # text of its last assistant message (the draft of a silence)
    triggers: tuple[str, ...]
    preview: str
    #: What to send, in order; empty = she stayed silent. ``None``: derive it from ``reply``.
    replies: tuple[str, ...] | None = None


def _end_kind(data: Any) -> str | None:
    """``reason.kind`` of a turn/end event (``completed``, ``error``, ``aborted``, ...)."""
    reason = data.get("reason") if isinstance(data, dict) else None
    kind = reason.get("kind") if isinstance(reason, dict) else None
    return kind if isinstance(kind, str) else None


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
            turn.answer(_message(data))
        elif kind == "turn/end":
            del self._turns[session_id]
            if turn.unsolicited:
                # a failed turn says only what it completed (its last text may be narration of a tool call)
                said = turn.answered() if _end_kind(data) == "error" else turn.replies()
                return Unsolicited(session_id, (turn.reply or "").strip(), tuple(turn.triggers), turn.preview, said)
        return None


@dataclass(frozen=True)
class Reply:
    """What the bridge's own turn of one run said."""

    last: str  # text of its last assistant message (the draft of a silence)
    replies: tuple[str, ...]  # what to send, in order (empty = she stayed silent)
    #: Her completed step answers only (see :meth:`Turn.answered`): what to send when the run ended with
    #: ``finish=error``. Empty without turn structure (the SDK's text of a failed run is a diagnostic).
    answered: tuple[str, ...] = ()


def _fallback(text: str) -> Reply:
    text = text or ""
    return Reply(text, () if is_silent(text) else (text.strip(),))


def bridge_reply(events: list[dict], fallback: str) -> Reply:
    """The reply of the bridge's own turn in one run's root events.

    ``Session.run`` returns the last assistant text before the Session went idle, which can belong
    to a reminder turn queued right behind ours; that one is forwarded separately, so the bridge
    answers with the replies of the last turn that consumed its own prompt. Within that turn every
    non-silent step answer counts (see the module doc). Without turn structure in ``events`` the
    SDK's ``fallback`` text is used.
    """
    turn: Turn | None = None
    seen_turn = False
    found: Turn | None = None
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
            turn.answer(_message(data))
        elif kind == "turn/end":
            if turn.bridge and turn.reply is not None:
                found = turn
            turn = None
    if turn is not None and turn.bridge and turn.reply is not None:
        found = turn
    if not seen_turn or found is None:
        return _fallback(fallback)
    return Reply(found.reply or "", found.replies(), found.answered())
