"""Per-target world state (groups, friends, message table) and OneBot action handlers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from . import __version__, protocol
from .scenario import WorldSpec

RETCODE_BAD_PARAM = 100

DEFAULT_NOOP_ACTIONS = frozenset(
    {
        "set_input_status",
        "mark_msg_as_read",
        "mark_private_msg_as_read",
        "mark_group_msg_as_read",
        "set_msg_emoji_like",
        "send_like",
        "group_poke",
        "friend_poke",
        "send_poke",
        "set_friend_add_request",
        "set_group_add_request",
        "set_group_ban",
        "set_group_whole_ban",
        "set_group_kick",
        "set_group_card",
        "set_group_name",
        "set_group_leave",
        "set_group_special_title",
        "set_restart",
        "clean_cache",
    }
)


@dataclass
class StoredMessage:
    message_id: int
    message_type: str  # "group" | "private"
    user_id: int  # sender
    segments: list[dict]
    time: int
    group_id: int | None = None
    origin: str = "event"  # "event" (injected by the stub) | "bot" (sent by the runtime)
    event_id: str | None = None
    deleted: bool = False


@dataclass
class World:
    spec: WorldSpec
    self_id: int
    nickname: str
    message_format: str
    now: Callable[[], int]
    messages: dict[int, StoredMessage] = field(default_factory=dict)
    _next_id: int = 0

    def __post_init__(self) -> None:
        self._next_id = self.spec.message_id_base

    # ------------------------------------------------------------------ messages

    def next_message_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def store(self, msg: StoredMessage) -> StoredMessage:
        self.messages[msg.message_id] = msg
        return msg

    def message_for_event(self, event_id: str) -> StoredMessage | None:
        for msg in reversed(list(self.messages.values())):
            if msg.event_id == event_id:
                return msg
        return None

    # ------------------------------------------------------------------ helpers

    def _member_info(self, group_id: int, user_id: int) -> dict | None:
        group = self.spec.groups.get(group_id)
        if group is None:
            return None
        if user_id == self.self_id:
            nickname, card, role = self.nickname, "", "member"
        else:
            member = group.members.get(user_id)
            if member is None:
                return None
            nickname, card, role = member.nickname, member.card, member.role
        return {
            "group_id": group_id,
            "user_id": user_id,
            "nickname": nickname,
            "card": card,
            "sex": "unknown",
            "age": 0,
            "area": "",
            "join_time": 0,
            "last_sent_time": 0,
            "level": "",
            "role": role,
            "unfriendly": False,
            "title": "",
            "title_expire_time": 0,
            "card_changeable": False,
        }

    def _group_info(self, group_id: int) -> dict | None:
        group = self.spec.groups.get(group_id)
        if group is None:
            return None
        return {
            "group_id": group.group_id,
            "group_name": group.name,
            "member_count": len(group.members) + 1,
            "max_member_count": 500,
        }

    @staticmethod
    def _as_int(params: dict, key: str) -> int | None:
        value = params.get(key)
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _send(self, message_type: str, target: int, params: dict, segments: list[dict] | None = None) -> dict:
        if segments is None:
            segments = protocol.normalize_message(params.get("message"), auto_escape=bool(params.get("auto_escape")))
        mid = self.next_message_id()
        self.store(
            StoredMessage(
                message_id=mid,
                message_type=message_type,
                user_id=self.self_id if message_type == "group" else target,
                group_id=target if message_type == "group" else None,
                segments=segments,
                time=self.now(),
                origin="bot",
            )
        )
        return protocol.ok({"message_id": mid})

    # ------------------------------------------------------------------ dispatch

    def handle(self, action: str, params: Any) -> dict:
        """Answer an action. Returns a response frame without ``echo``."""
        if not isinstance(params, dict):
            params = {}
        for suffix in ("_async", "_rate_limited"):
            if action.endswith(suffix) and len(action) > len(suffix):
                inner = self.handle(action[: -len(suffix)], params)
                if inner.get("retcode") == protocol.RETCODE_NOT_FOUND:
                    return inner
                return protocol.async_ok()
        handler = getattr(self, f"_a_{action}", None)
        if handler is not None:
            return handler(params)
        if action in DEFAULT_NOOP_ACTIONS or action in self.spec.noop_actions:
            return protocol.ok(None)
        return protocol.failed(protocol.RETCODE_NOT_FOUND, f"unsupported action: {action}")

    # ------------------------------------------------------------------ actions

    def _a_get_login_info(self, params: dict) -> dict:
        return protocol.ok({"user_id": self.self_id, "nickname": self.nickname})

    def _a_get_status(self, params: dict) -> dict:
        return protocol.ok({"online": True, "good": True, "stat": {}})

    def _a_get_version_info(self, params: dict) -> dict:
        return protocol.ok({"app_name": "onebot-stub", "app_version": __version__, "protocol_version": "v11"})

    def _a_can_send_image(self, params: dict) -> dict:
        return protocol.ok({"yes": True})

    def _a_can_send_record(self, params: dict) -> dict:
        return protocol.ok({"yes": True})

    def _a_send_private_msg(self, params: dict) -> dict:
        uid = self._as_int(params, "user_id")
        if uid is None:
            return protocol.failed(RETCODE_BAD_PARAM, "user_id is required")
        return self._send("private", uid, params)

    def _a_send_group_msg(self, params: dict) -> dict:
        gid = self._as_int(params, "group_id")
        if gid is None:
            return protocol.failed(RETCODE_BAD_PARAM, "group_id is required")
        return self._send("group", gid, params)

    def _a_send_msg(self, params: dict) -> dict:
        message_type = params.get("message_type")
        gid = self._as_int(params, "group_id")
        uid = self._as_int(params, "user_id")
        if message_type == "group" or (message_type is None and gid is not None):
            if gid is None:
                return protocol.failed(RETCODE_BAD_PARAM, "group_id is required")
            return self._send("group", gid, params)
        if uid is None:
            return protocol.failed(RETCODE_BAD_PARAM, "user_id is required")
        return self._send("private", uid, params)

    def _forward(self, message_type: str | None, params: dict) -> dict:
        gid = self._as_int(params, "group_id")
        uid = self._as_int(params, "user_id")
        if message_type is None:
            message_type = "group" if gid is not None else "private"
        target = gid if message_type == "group" else uid
        if target is None:
            return protocol.failed(RETCODE_BAD_PARAM, "group_id / user_id is required")
        nodes = params.get("messages") or []
        resp = self._send(message_type, target, params, segments=[{"type": "forward", "data": {"nodes": len(nodes)}}])
        resp["data"]["forward_id"] = f"fwd-{resp['data']['message_id']}"
        return resp

    def _a_send_group_forward_msg(self, params: dict) -> dict:
        return self._forward("group", params)

    def _a_send_private_forward_msg(self, params: dict) -> dict:
        return self._forward("private", params)

    def _a_send_forward_msg(self, params: dict) -> dict:
        return self._forward(params.get("message_type"), params)

    def _a_get_forward_msg(self, params: dict) -> dict:
        return protocol.ok({"message": [], "messages": []})

    def _a_delete_msg(self, params: dict) -> dict:
        mid = self._as_int(params, "message_id")
        msg = self.messages.get(mid) if mid is not None else None
        if msg is None or msg.deleted:
            return protocol.failed(RETCODE_BAD_PARAM, f"message {params.get('message_id')!r} not found")
        msg.deleted = True
        return protocol.ok(None)

    def _a_get_msg(self, params: dict) -> dict:
        mid = self._as_int(params, "message_id")
        msg = self.messages.get(mid) if mid is not None else None
        if msg is None:
            return protocol.failed(RETCODE_BAD_PARAM, f"message {params.get('message_id')!r} not found")
        sender_nick = self.nickname if msg.user_id == self.self_id else self.spec.nickname(msg.user_id, msg.group_id)
        data = {
            "time": msg.time,
            "message_type": msg.message_type,
            "message_id": msg.message_id,
            "real_id": msg.message_id,
            "sender": {"user_id": msg.user_id, "nickname": sender_nick},
            "message": protocol.render_message(msg.segments, self.message_format),
            "raw_message": protocol.segments_to_cq(msg.segments),
        }
        if msg.group_id is not None:
            data["group_id"] = msg.group_id
        return protocol.ok(data)

    def _a_get_friend_list(self, params: dict) -> dict:
        return protocol.ok([{"user_id": uid, "nickname": nick, "remark": ""} for uid, nick in self.spec.friends.items()])

    def _a_get_stranger_info(self, params: dict) -> dict:
        uid = self._as_int(params, "user_id")
        if uid is None:
            return protocol.failed(RETCODE_BAD_PARAM, "user_id is required")
        nick = self.nickname if uid == self.self_id else self.spec.nickname(uid)
        return protocol.ok({"user_id": uid, "nickname": nick, "sex": "unknown", "age": 0})

    def _a_get_group_list(self, params: dict) -> dict:
        return protocol.ok([self._group_info(gid) for gid in self.spec.groups])

    def _a_get_group_info(self, params: dict) -> dict:
        gid = self._as_int(params, "group_id")
        info = self._group_info(gid) if gid is not None else None
        if info is None:
            return protocol.failed(RETCODE_BAD_PARAM, f"group {params.get('group_id')!r} not found")
        return protocol.ok(info)

    def _a_get_group_member_info(self, params: dict) -> dict:
        gid = self._as_int(params, "group_id")
        uid = self._as_int(params, "user_id")
        info = self._member_info(gid, uid) if gid is not None and uid is not None else None
        if info is None:
            return protocol.failed(RETCODE_BAD_PARAM, "member not found")
        return protocol.ok(info)

    def _a_get_group_member_list(self, params: dict) -> dict:
        gid = self._as_int(params, "group_id")
        group = self.spec.groups.get(gid) if gid is not None else None
        if group is None:
            return protocol.failed(RETCODE_BAD_PARAM, f"group {params.get('group_id')!r} not found")
        members = [self._member_info(gid, uid) for uid in group.members]
        members.append(self._member_info(gid, self.self_id))
        return protocol.ok(members)
