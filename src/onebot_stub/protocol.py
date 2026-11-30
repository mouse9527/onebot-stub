"""OneBot v11 frames: message segments, CQ codes, event and response builders.

Written from the OneBot v11 specification (https://github.com/botuniverse/onebot-11).
Event frames never carry ``echo`` -- the bridges we target treat any frame with a
non-empty ``echo`` as an API response and drop it from the message stream.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

MISSING: Any = object()

SEND_ACTIONS = frozenset(
    {
        "send_private_msg",
        "send_group_msg",
        "send_msg",
        "send_private_forward_msg",
        "send_group_forward_msg",
        "send_forward_msg",
    }
)

RETCODE_OK = 0
RETCODE_ASYNC = 1
RETCODE_BAD_REQUEST = 1400
RETCODE_UNAUTHORIZED = 1401
RETCODE_FORBIDDEN = 1403
RETCODE_NOT_FOUND = 1404


# --------------------------------------------------------------------------- CQ codes

def escape_cq(text: str, *, param: bool = False) -> str:
    text = text.replace("&", "&amp;").replace("[", "&#91;").replace("]", "&#93;")
    if param:
        text = text.replace(",", "&#44;")
    return text


def unescape_cq(text: str) -> str:
    return text.replace("&#44;", ",").replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")


_CQ_RE = re.compile(r"\[CQ:([A-Za-z0-9_.\-]+)((?:,[^\]]*)?)\]")


def parse_cq(message: str) -> list[dict]:
    """Parse a CQ-code string into a segment array."""
    segments: list[dict] = []
    pos = 0
    for m in _CQ_RE.finditer(message):
        if m.start() > pos:
            segments.append(text_segment(unescape_cq(message[pos : m.start()])))
        data: dict[str, str] = {}
        params = m.group(2)
        if params:
            for part in params[1:].split(","):
                if not part:
                    continue
                key, _, value = part.partition("=")
                data[key] = unescape_cq(value)
        segments.append({"type": m.group(1), "data": data})
        pos = m.end()
    if pos < len(message):
        segments.append(text_segment(unescape_cq(message[pos:])))
    return segments


def _cq_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def segments_to_cq(segments: Iterable[dict]) -> str:
    out: list[str] = []
    for seg in segments:
        seg_type = seg.get("type")
        data = seg.get("data") or {}
        if seg_type == "text":
            out.append(escape_cq(str(data.get("text", ""))))
            continue
        params = "".join(f",{k}={escape_cq(_cq_value(v), param=True)}" for k, v in data.items() if v is not None)
        out.append(f"[CQ:{seg_type}{params}]")
    return "".join(out)


def normalize_message(value: Any, *, auto_escape: bool = False) -> list[dict]:
    """Turn an action's ``message`` param (string / segment / array) into a segment array."""
    if value is None:
        return []
    if isinstance(value, str):
        return [text_segment(value)] if auto_escape else parse_cq(value)
    if isinstance(value, dict):
        return [value] if "type" in value else []
    if isinstance(value, list):
        segs: list[dict] = []
        for item in value:
            if isinstance(item, str):
                segs.append(text_segment(item))
            elif isinstance(item, dict) and "type" in item:
                segs.append(item)
        return segs
    return []


def plain_text(segments: Iterable[dict]) -> str:
    parts = []
    for seg in segments:
        data = seg.get("data") or {}
        if seg.get("type") == "text":
            parts.append(str(data.get("text", "")))
        elif seg.get("type") == "at":
            parts.append(f"@{data.get('qq', '')}")
        else:
            parts.append(f"[{seg.get('type')}]")
    return "".join(parts)


def reply_ids(segments: Iterable[dict]) -> list[int]:
    """Message ids referenced by ``reply`` segments."""
    out = []
    for seg in segments:
        if seg.get("type") == "reply":
            raw = (seg.get("data") or {}).get("id")
            try:
                out.append(int(raw))
            except (TypeError, ValueError):
                continue
    return out


# --------------------------------------------------------------------------- segments

def text_segment(text: str) -> dict:
    return {"type": "text", "data": {"text": text}}


def at_segment(qq: int | str) -> dict:
    return {"type": "at", "data": {"qq": str(qq)}}


def image_segment(url: str, file: str | None = None) -> dict:
    return {"type": "image", "data": {"file": file or url.rsplit("/", 1)[-1] or "image.png", "url": url}}


def reply_segment(message_id: int) -> dict:
    return {"type": "reply", "data": {"id": str(message_id)}}


def face_segment(face_id: int) -> dict:
    return {"type": "face", "data": {"id": str(face_id)}}


# --------------------------------------------------------------------------- events

def _base(self_id: int, time: int, post_type: str) -> dict:
    return {"time": int(time), "self_id": int(self_id), "post_type": post_type}


def render_message(segments: list[dict], fmt: str) -> Any:
    return segments_to_cq(segments) if fmt == "string" else [dict(s) for s in segments]


def private_message_event(
    *, self_id: int, time: int, message_id: int, user_id: int, segments: list[dict], fmt: str,
    nickname: str = "", sub_type: str = "friend",
) -> dict:
    frame = _base(self_id, time, "message")
    frame.update(
        {
            "message_type": "private",
            "sub_type": sub_type,
            "message_id": message_id,
            "user_id": user_id,
            "message": render_message(segments, fmt),
            "raw_message": segments_to_cq(segments),
            "font": 0,
            "sender": {"user_id": user_id, "nickname": nickname, "sex": "unknown", "age": 0},
        }
    )
    return frame


def group_message_event(
    *, self_id: int, time: int, message_id: int, group_id: int, user_id: int, segments: list[dict], fmt: str,
    nickname: str = "", card: str = "", role: str = "member",
) -> dict:
    frame = _base(self_id, time, "message")
    frame.update(
        {
            "message_type": "group",
            "sub_type": "normal",
            "message_id": message_id,
            "group_id": group_id,
            "user_id": user_id,
            "anonymous": None,
            "message": render_message(segments, fmt),
            "raw_message": segments_to_cq(segments),
            "font": 0,
            "sender": {
                "user_id": user_id,
                "nickname": nickname,
                "card": card,
                "sex": "unknown",
                "age": 0,
                "area": "",
                "level": "",
                "role": role,
                "title": "",
            },
        }
    )
    return frame


def poke_event(*, self_id: int, time: int, user_id: int, target_id: int, group_id: int | None = None) -> dict:
    frame = _base(self_id, time, "notice")
    frame.update({"notice_type": "notify", "sub_type": "poke", "user_id": user_id, "target_id": target_id})
    if group_id is not None:
        frame["group_id"] = group_id
    else:
        frame["sender_id"] = user_id
    return frame


def group_recall_event(
    *, self_id: int, time: int, group_id: int, user_id: int, operator_id: int, message_id: int
) -> dict:
    frame = _base(self_id, time, "notice")
    frame.update(
        {
            "notice_type": "group_recall",
            "group_id": group_id,
            "user_id": user_id,
            "operator_id": operator_id,
            "message_id": message_id,
        }
    )
    return frame


def friend_recall_event(*, self_id: int, time: int, user_id: int, message_id: int) -> dict:
    frame = _base(self_id, time, "notice")
    frame.update({"notice_type": "friend_recall", "user_id": user_id, "message_id": message_id})
    return frame


def group_member_event(
    *, self_id: int, time: int, increase: bool, group_id: int, user_id: int, operator_id: int, sub_type: str | None = None
) -> dict:
    frame = _base(self_id, time, "notice")
    frame.update(
        {
            "notice_type": "group_increase" if increase else "group_decrease",
            "sub_type": sub_type or ("approve" if increase else "leave"),
            "group_id": group_id,
            "operator_id": operator_id,
            "user_id": user_id,
        }
    )
    return frame


def friend_request_event(*, self_id: int, time: int, user_id: int, comment: str, flag: str) -> dict:
    frame = _base(self_id, time, "request")
    frame.update({"request_type": "friend", "user_id": user_id, "comment": comment, "flag": flag})
    return frame


def group_request_event(
    *, self_id: int, time: int, group_id: int, user_id: int, comment: str, flag: str, sub_type: str = "add"
) -> dict:
    frame = _base(self_id, time, "request")
    frame.update(
        {"request_type": "group", "sub_type": sub_type, "group_id": group_id, "user_id": user_id,
         "comment": comment, "flag": flag}
    )
    return frame


def heartbeat_event(*, self_id: int, time: int, interval_ms: int) -> dict:
    frame = _base(self_id, time, "meta_event")
    frame.update(
        {"meta_event_type": "heartbeat", "status": {"online": True, "good": True}, "interval": int(interval_ms)}
    )
    return frame


def lifecycle_event(*, self_id: int, time: int, sub_type: str = "connect") -> dict:
    frame = _base(self_id, time, "meta_event")
    frame.update({"meta_event_type": "lifecycle", "sub_type": sub_type})
    return frame


# --------------------------------------------------------------------------- responses

def response(*, status: str, retcode: int, data: Any = None, echo: Any = MISSING, message: str = "") -> dict:
    frame = {"status": status, "retcode": retcode, "data": data, "message": message, "wording": message}
    if echo is not MISSING:
        frame["echo"] = echo
    return frame


def ok(data: Any = None, echo: Any = MISSING) -> dict:
    return response(status="ok", retcode=RETCODE_OK, data=data, echo=echo)


def failed(retcode: int, message: str = "", echo: Any = MISSING) -> dict:
    return response(status="failed", retcode=retcode, data=None, echo=echo, message=message)


def async_ok(echo: Any = MISSING) -> dict:
    return response(status="async", retcode=RETCODE_ASYNC, data=None, echo=echo)


def chat_of_event(frame: dict) -> tuple[str, int] | None:
    """Chat key of an event frame: ``("group", gid)`` or ``("private", uid)``."""
    if frame.get("group_id") is not None:
        return ("group", int(frame["group_id"]))
    if frame.get("user_id") is not None and frame.get("post_type") in ("message", "notice", "request"):
        return ("private", int(frame["user_id"]))
    return None


def chat_of_send(action: str, params: dict) -> tuple[str, int] | None:
    """Chat key targeted by a ``send_*`` action."""
    params = params or {}
    group_id = params.get("group_id")
    user_id = params.get("user_id")
    message_type = params.get("message_type")
    try:
        if action in ("send_group_msg", "send_group_forward_msg"):
            return ("group", int(group_id)) if group_id is not None else None
        if action in ("send_private_msg", "send_private_forward_msg"):
            return ("private", int(user_id)) if user_id is not None else None
        if message_type == "group" or (message_type is None and group_id is not None):
            return ("group", int(group_id)) if group_id is not None else None
        if user_id is not None:
            return ("private", int(user_id))
    except (TypeError, ValueError):
        return None
    return None
