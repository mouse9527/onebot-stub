"""Scenario scripts (YAML or JSON): world, events with expected reply labels, faults."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import protocol
from .faults import ActionFault, TimedFault, parse_faults
from .util import parse_duration

MESSAGE_KINDS = frozenset({"private_message", "group_message"})
EVENT_KINDS = frozenset(
    {
        "private_message",
        "group_message",
        "poke",
        "recall",
        "group_increase",
        "group_decrease",
        "friend_request",
        "group_request",
        "raw",
        "repeat",
    }
)


class ScenarioError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("invalid scenario:\n  - " + "\n  - ".join(errors))


@dataclass
class Member:
    user_id: int
    nickname: str = ""
    card: str = ""
    role: str = "member"


@dataclass
class Group:
    group_id: int
    name: str = ""
    members: dict[int, Member] = field(default_factory=dict)


@dataclass
class WorldSpec:
    groups: dict[int, Group] = field(default_factory=dict)
    friends: dict[int, str] = field(default_factory=dict)
    noop_actions: set[str] = field(default_factory=set)
    message_id_base: int = 1000

    def nickname(self, user_id: int, group_id: int | None = None) -> str:
        if group_id is not None and group_id in self.groups:
            member = self.groups[group_id].members.get(user_id)
            if member:
                return member.nickname
        if user_id in self.friends:
            return self.friends[user_id]
        for group in self.groups.values():
            if user_id in group.members:
                return group.members[user_id].nickname
        return ""


@dataclass
class EventSpec:
    id: str
    kind: str
    index: int
    at: float | None = None
    delay: float = 0.0
    after: str | None = None
    after_reply: str | None = None
    reply_timeout: float = 60.0
    group_id: int | None = None
    user_id: int | None = None
    target_id: int | None = None
    operator_id: int | None = None
    segments: list[dict] = field(default_factory=list)
    should_reply: bool | None = None
    ref: str | None = None
    comment: str = ""
    sub_type: str | None = None
    payload: dict | None = None
    pad_bytes: int = 0
    note: str = ""


@dataclass
class Scenario:
    name: str
    self_id: int
    nickname: str
    message_format: str
    base_time: int | None  # None = use the wall clock
    heartbeat_interval: float
    send_lifecycle: bool
    lifecycle_delay: float
    world: WorldSpec
    events: list[EventSpec]
    action_faults: list[ActionFault]
    timed_faults: list[TimedFault]

    def event(self, event_id: str) -> EventSpec:
        for ev in self.events:
            if ev.id == event_id:
                return ev
        raise KeyError(event_id)


# --------------------------------------------------------------------------- loading

def load_file(path: str | Path) -> dict:
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    if p.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ScenarioError([f"{p}: top level must be a mapping"])
    return data


def load_scenario(path: str | Path) -> Scenario:
    return parse_scenario(load_file(path), default_name=Path(path).stem)


def _int(value: Any, where: str, errors: list[str]) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        errors.append(f"{where}: expected an integer, got {value!r}")
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        errors.append(f"{where}: expected an integer, got {value!r}")
        return None


def _duration(value: Any, where: str, errors: list[str], default: float | None = None) -> float | None:
    if value is None:
        return default
    try:
        return parse_duration(value, field=where)
    except ValueError as exc:
        errors.append(str(exc))
        return default


def _parse_world(raw: Any, errors: list[str]) -> WorldSpec:
    world = WorldSpec()
    if raw is None:
        return world
    if not isinstance(raw, dict):
        errors.append("world: must be a mapping")
        return world
    for gi, g in enumerate(raw.get("groups") or []):
        if not isinstance(g, dict):
            errors.append(f"world.groups[{gi}]: must be a mapping")
            continue
        gid = _int(g.get("group_id"), f"world.groups[{gi}].group_id", errors)
        if gid is None:
            errors.append(f"world.groups[{gi}]: group_id is required")
            continue
        group = Group(group_id=gid, name=str(g.get("name", "")))
        for mi, m in enumerate(g.get("members") or []):
            if not isinstance(m, dict):
                errors.append(f"world.groups[{gi}].members[{mi}]: must be a mapping")
                continue
            uid = _int(m.get("user_id"), f"world.groups[{gi}].members[{mi}].user_id", errors)
            if uid is None:
                errors.append(f"world.groups[{gi}].members[{mi}]: user_id is required")
                continue
            role = str(m.get("role", "member"))
            if role not in ("owner", "admin", "member"):
                errors.append(f"world.groups[{gi}].members[{mi}].role: must be owner/admin/member")
            group.members[uid] = Member(uid, str(m.get("nickname", "")), str(m.get("card", "")), role)
        world.groups[gid] = group
    for fi, f in enumerate(raw.get("friends") or []):
        if not isinstance(f, dict):
            errors.append(f"world.friends[{fi}]: must be a mapping")
            continue
        uid = _int(f.get("user_id"), f"world.friends[{fi}].user_id", errors)
        if uid is None:
            errors.append(f"world.friends[{fi}]: user_id is required")
            continue
        world.friends[uid] = str(f.get("nickname", ""))
    noop = raw.get("noop_actions") or []
    if not isinstance(noop, list):
        errors.append("world.noop_actions: must be a list")
    else:
        world.noop_actions = {str(a) for a in noop}
    base = _int(raw.get("message_id_base", 1000), "world.message_id_base", errors)
    if base is not None:
        world.message_id_base = base
    return world


def _parse_segment(raw: Any, where: str, self_id: int, errors: list[str]) -> dict | None:
    if isinstance(raw, str):
        return protocol.text_segment(raw)
    if not isinstance(raw, dict) or not raw:
        errors.append(f"{where}: segment must be a string or mapping")
        return None
    if "type" in raw:
        data = raw.get("data") or {}
        if not isinstance(data, dict):
            errors.append(f"{where}: data must be a mapping")
            return None
        return {"type": str(raw["type"]), "data": dict(data)}
    if len(raw) != 1:
        errors.append(f"{where}: shorthand segment must have exactly one key, got {sorted(raw)}")
        return None
    (key, value), = raw.items()
    if key == "text":
        return protocol.text_segment(str(value))
    if key == "at":
        if value == "self":
            return protocol.at_segment(self_id)
        if value == "all":
            return protocol.at_segment("all")
        uid = _int(value, f"{where}.at", errors)
        return protocol.at_segment(uid) if uid is not None else None
    if key == "image":
        if isinstance(value, str):
            return protocol.image_segment(value)
        if isinstance(value, dict) and value.get("url"):
            return protocol.image_segment(str(value["url"]), value.get("file"))
        errors.append(f"{where}.image: needs a url")
        return None
    if key == "face":
        fid = _int(value, f"{where}.face", errors)
        return protocol.face_segment(fid) if fid is not None else None
    if key == "reply":
        if isinstance(value, int) and not isinstance(value, bool):
            return protocol.reply_segment(value)
        # reference to an earlier event id, resolved when the event is built
        return {"type": "reply", "data": {}, "ref": str(value)}
    errors.append(f"{where}: unknown segment shorthand {key!r}")
    return None


def parse_scenario(raw: dict, *, default_name: str = "scenario") -> Scenario:
    errors: list[str] = []

    bot = raw.get("bot") or {}
    if not isinstance(bot, dict):
        errors.append("bot: must be a mapping")
        bot = {}
    self_id = _int(bot.get("self_id", 10000), "bot.self_id", errors) or 10000
    nickname = str(bot.get("nickname", "MockBot"))

    fmt = str(raw.get("message_format", "array"))
    if fmt not in ("array", "string"):
        errors.append("message_format: must be 'array' or 'string'")

    base_time_raw = raw.get("base_time", "now")
    base_time = None if base_time_raw in (None, "now") else _int(base_time_raw, "base_time", errors)

    heartbeat = _duration(raw.get("heartbeat_interval"), "heartbeat_interval", errors, default=5.0) or 0.0

    conn = raw.get("connection") or {}
    if not isinstance(conn, dict):
        errors.append("connection: must be a mapping")
        conn = {}
    send_lifecycle = bool(conn.get("lifecycle", True))
    lifecycle_delay = _duration(conn.get("lifecycle_delay"), "connection.lifecycle_delay", errors, default=0.0) or 0.0

    world = _parse_world(raw.get("world"), errors)

    try:
        action_faults, timed_faults = parse_faults(raw.get("faults") or [])
    except ValueError as exc:
        errors.append(str(exc))
        action_faults, timed_faults = [], []

    events_raw = raw.get("events")
    if not isinstance(events_raw, list) or not events_raw:
        errors.append("events: must be a non-empty list")
        events_raw = []

    default_group = next(iter(world.groups), None)
    events: list[EventSpec] = []
    seen: dict[str, EventSpec] = {}
    for i, e in enumerate(events_raw):
        where = f"events[{i}]"
        if not isinstance(e, dict):
            errors.append(f"{where}: must be a mapping")
            continue
        eid = str(e.get("id", f"e{i + 1}"))
        where = f"events[{i}] ({eid})"
        if eid in seen:
            errors.append(f"{where}: duplicate id")
        kind = str(e.get("kind", ""))
        if kind not in EVENT_KINDS:
            errors.append(f"{where}: kind must be one of {sorted(EVENT_KINDS)}")
            continue
        ev = EventSpec(id=eid, kind=kind, index=i, comment=str(e.get("comment", "")), note=str(e.get("note", "")))

        timing_keys = [k for k in ("at", "after", "after_reply") if e.get(k) is not None]
        if len(timing_keys) > 1:
            errors.append(f"{where}: use only one of at / after / after_reply, got {timing_keys}")
        ev.at = _duration(e.get("at"), f"{where}.at", errors)
        ev.delay = _duration(e.get("delay"), f"{where}.delay", errors, default=0.0) or 0.0
        for key in ("after", "after_reply"):
            ref = e.get(key)
            if ref is None:
                continue
            ref = str(ref)
            if ref not in seen:
                errors.append(f"{where}.{key}: {ref!r} must name an earlier event")
            setattr(ev, key, ref)
        ev.reply_timeout = _duration(e.get("timeout"), f"{where}.timeout", errors, default=60.0) or 0.0

        sr = e.get("should_reply")
        if sr is not None and not isinstance(sr, bool):
            errors.append(f"{where}.should_reply: must be true / false")
        ev.should_reply = sr if isinstance(sr, bool) else None

        ev.group_id = _int(e.get("group_id"), f"{where}.group_id", errors)
        ev.user_id = _int(e.get("user_id"), f"{where}.user_id", errors)
        ev.target_id = _int(e.get("target_id"), f"{where}.target_id", errors)
        ev.operator_id = _int(e.get("operator_id"), f"{where}.operator_id", errors)
        ev.sub_type = str(e["sub_type"]) if e.get("sub_type") is not None else None

        if kind in MESSAGE_KINDS:
            segs_raw = e.get("segments")
            if segs_raw is None and e.get("text") is not None:
                segs_raw = [{"text": str(e["text"])}]
            if not isinstance(segs_raw, list) or not segs_raw:
                errors.append(f"{where}: message events need 'segments' (list) or 'text'")
                segs_raw = []
            segs = [_parse_segment(s, f"{where}.segments[{j}]", self_id, errors) for j, s in enumerate(segs_raw)]
            ev.segments = [s for s in segs if s is not None]
            if e.get("mention"):
                ev.segments.insert(0, protocol.at_segment(self_id))
            for s in ev.segments:
                ref = s.get("ref")
                if ref is not None and (ref not in seen or seen[ref].kind not in MESSAGE_KINDS):
                    errors.append(f"{where}: reply ref {ref!r} must name an earlier message event")

        if kind in ("group_message", "group_increase", "group_decrease", "group_request"):
            if ev.group_id is None:
                ev.group_id = default_group
            if ev.group_id is None:
                errors.append(f"{where}: group_id is required (no groups in world)")
        if kind in MESSAGE_KINDS | {"poke", "group_increase", "group_decrease", "friend_request", "group_request"}:
            if ev.user_id is None:
                ev.user_id = _default_user(world, ev.group_id if kind != "private_message" else None)
            if ev.user_id is None:
                errors.append(f"{where}: user_id is required")
        if kind == "poke":
            if ev.target_id is None:
                ev.target_id = self_id
        if kind in ("recall", "repeat"):
            ref = e.get("ref")
            if ref is None or str(ref) not in seen:
                errors.append(f"{where}.ref: must name an earlier event")
            else:
                ev.ref = str(ref)
                if kind == "recall" and seen[ev.ref].kind not in MESSAGE_KINDS:
                    errors.append(f"{where}.ref: recall needs a message event")
        if kind == "raw":
            payload = e.get("payload")
            if not isinstance(payload, dict):
                errors.append(f"{where}.payload: raw events need a mapping payload")
            else:
                if payload.get("echo"):
                    errors.append(f"{where}.payload: event frames must not carry echo")
                ev.payload = payload
            pad = _int(e.get("pad_bytes", 0), f"{where}.pad_bytes", errors)
            ev.pad_bytes = max(0, pad or 0)
        if kind in ("friend_request", "group_request"):
            ev.payload = {"comment": str(e.get("comment_text", e.get("request_comment", ""))), "flag": str(e.get("flag", eid))}

        events.append(ev)
        seen[eid] = ev

    if errors:
        raise ScenarioError(errors)

    return Scenario(
        name=str(raw.get("name", default_name)),
        self_id=self_id,
        nickname=nickname,
        message_format=fmt,
        base_time=base_time,
        heartbeat_interval=heartbeat,
        send_lifecycle=send_lifecycle,
        lifecycle_delay=lifecycle_delay,
        world=world,
        events=events,
        action_faults=action_faults,
        timed_faults=timed_faults,
    )


def _default_user(world: WorldSpec, group_id: int | None) -> int | None:
    if group_id is not None and group_id in world.groups and world.groups[group_id].members:
        return next(iter(world.groups[group_id].members))
    if world.friends:
        return next(iter(world.friends))
    for group in world.groups.values():
        if group.members:
            return next(iter(group.members))
    return None
