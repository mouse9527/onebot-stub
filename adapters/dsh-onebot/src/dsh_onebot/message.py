"""OneBot v11 message parsing and prompt rendering."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_CQ = re.compile(r"\[CQ:([A-Za-z0-9_.-]+)((?:,[^\]]*)?)\]")

# The reply the model gives when it decides not to speak.
SILENT_TOKEN = "[SILENT]"

_MEDIA = {"record": "语音", "video": "视频", "file": "文件"}


def _cq_unescape(text: str, *, in_param: bool = False) -> str:
    if in_param:
        text = text.replace("&#44;", ",")
    return text.replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")


def parse_message(message: Any) -> list[dict]:
    """Normalize a OneBot ``message`` (segment array, single segment or CQ string) to segments."""
    if isinstance(message, list):
        return [s for s in message if isinstance(s, dict) and isinstance(s.get("type"), str)]
    if isinstance(message, dict) and isinstance(message.get("type"), str):
        return [message]
    if not isinstance(message, str):
        return []
    segments: list[dict] = []
    pos = 0
    for m in _CQ.finditer(message):
        if m.start() > pos:
            segments.append({"type": "text", "data": {"text": _cq_unescape(message[pos : m.start()])}})
        data: dict[str, str] = {}
        for pair in filter(None, m.group(2).split(",")):
            key, _, value = pair.partition("=")
            data[key] = _cq_unescape(value, in_param=True)
        segments.append({"type": m.group(1), "data": data})
        pos = m.end()
    if pos < len(message):
        segments.append({"type": "text", "data": {"text": _cq_unescape(message[pos:])}})
    return segments


def _str(value: Any) -> str:
    return "" if value is None else str(value)


def mentions(segments: list[dict], self_id: int | None) -> bool:
    if self_id is None:
        return False
    return any(s.get("type") == "at" and _str((s.get("data") or {}).get("qq")) == str(self_id) for s in segments)


def reply_target(segments: list[dict]) -> str | None:
    for s in segments:
        if s.get("type") == "reply":
            ident = _str((s.get("data") or {}).get("id"))
            if ident:
                return ident
    return None


def render_text(segments: list[dict], self_id: int | None, self_name: str = "你") -> str:
    """Plain-text view of a message for the model. Media become placeholders in phase 1."""
    parts: list[str] = []
    for s in segments:
        kind = s.get("type")
        data = s.get("data") or {}
        if kind == "text":
            parts.append(_str(data.get("text")))
        elif kind == "at":
            qq = _str(data.get("qq"))
            if self_id is not None and qq == str(self_id):
                parts.append(f"@{self_name}")
            elif qq == "all":
                parts.append("@全体成员")
            else:
                parts.append(f"@{_str(data.get('name')) or qq}")
        elif kind == "image":
            parts.append("[图片]")
        elif kind == "face":
            parts.append("[表情]")
        elif kind in _MEDIA:
            parts.append(f"[{_MEDIA[kind]}]")
        elif kind == "reply":
            continue
        elif kind in ("forward", "node"):
            parts.append("[合并转发]")
        else:
            parts.append(f"[{kind}]")
    return "".join(parts).strip()


def sender_name(event: dict) -> str:
    sender = event.get("sender") or {}
    name = _str(sender.get("card")) or _str(sender.get("nickname")) or _str(event.get("user_id"))
    return f"{name}({_str(event.get('user_id'))})"


@dataclass
class ContextLine:
    message_id: str
    who: str
    text: str
    seq: int | None = None  # input number in the metrics (judge mode only; see metrics.Metrics.received)


def build_group_prompt(group_id: int, context: list[ContextLine], who: str, text: str, *, poke: bool = False) -> str:
    """Prompt for one group turn. Always starts with ``[`` so dsh never routes it as a /command."""
    lines = [f"[QQ 群 {group_id}]"]
    if context:
        lines.append("你没有被 @ 时群里的消息（仅供了解上下文）：")
        lines.extend(f"{c.who}: {c.text}" for c in context)
        lines.append("---")
    if poke:
        lines.append(f"{who} 戳了戳你。")
    else:
        lines.append(f"{who} 对你说: {text}")
    lines.append(f"（如果你决定不回应，只回复 {SILENT_TOKEN}）")
    return "\n".join(lines)


#: Header line of a judge prompt (un-@ group messages handed to her to decide on).
JUDGE_HEADER = "群里的新消息（没有 @ 你）："


def build_judge_prompt(group_id: int, lines: list[ContextLine]) -> str:
    """Prompt for un-@ group messages: she sees them and decides herself whether to speak."""
    out = [f"[QQ 群 {group_id}] {JUDGE_HEADER}"]
    out.extend(f"{c.who}: {c.text}" for c in lines)
    out.append("---")
    out.append(
        "没有人 @ 你。你自己决定要不要接话：想说就直接回复要发到群里的话；"
        f"不想说（多数时候都不必说），只回复 {SILENT_TOKEN}。"
    )
    return "\n".join(out)


def build_private_prompt(who: str, text: str, *, poke: bool = False) -> str:
    if poke:
        return f"[QQ 私聊]\n{who} 戳了戳你。"
    return f"[QQ 私聊]\n{who}: {text}"


def is_silent(reply: str) -> bool:
    stripped = reply.strip()
    return not stripped or stripped.startswith(SILENT_TOKEN)
