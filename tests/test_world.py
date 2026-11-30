from conftest import ALICE, GROUP, SELF_ID, base_scenario

from onebot_stub.faults import FaultState, parse_faults
from onebot_stub.scenario import parse_scenario
from onebot_stub.world import World


def make_world(fmt: str = "array") -> World:
    sc = parse_scenario(base_scenario(message_format=fmt, world={**base_scenario()["world"], "noop_actions": ["x_custom"]}))
    return World(spec=sc.world, self_id=SELF_ID, nickname="MockBot", message_format=fmt, now=lambda: 1700000000)


def test_login_and_info_actions():
    w = make_world()
    assert w.handle("get_login_info", {})["data"] == {"user_id": SELF_ID, "nickname": "MockBot"}
    assert w.handle("get_status", {})["data"]["online"] is True
    assert w.handle("get_version_info", {})["data"]["protocol_version"] == "v11"
    assert w.handle("can_send_image", {})["data"] == {"yes": True}
    info = w.handle("get_group_info", {"group_id": GROUP})
    assert info["status"] == "ok" and info["data"]["group_name"] == "测试群" and info["data"]["member_count"] == 3
    assert w.handle("get_group_info", {"group_id": 1})["status"] == "failed"
    member = w.handle("get_group_member_info", {"group_id": str(GROUP), "user_id": ALICE})
    assert member["data"]["nickname"] == "Alice" and member["data"]["role"] == "owner"
    me = w.handle("get_group_member_info", {"group_id": GROUP, "user_id": SELF_ID})
    assert me["data"]["nickname"] == "MockBot"
    assert w.handle("get_group_member_info", {"group_id": GROUP, "user_id": 1})["retcode"] == 100
    assert len(w.handle("get_group_member_list", {"group_id": GROUP})["data"]) == 3
    assert w.handle("get_group_list", {})["data"][0]["group_id"] == GROUP
    assert w.handle("get_friend_list", {})["data"] == [{"user_id": ALICE, "nickname": "Alice", "remark": ""}]
    assert w.handle("get_stranger_info", {"user_id": ALICE})["data"]["nickname"] == "Alice"


def test_send_get_delete_message():
    w = make_world()
    r1 = w.handle("send_group_msg", {"group_id": GROUP, "message": [{"type": "text", "data": {"text": "hi"}}]})
    r2 = w.handle("send_private_msg", {"user_id": ALICE, "message": "[CQ:face,id=1]yo"})
    r3 = w.handle("send_msg", {"message_type": "group", "group_id": GROUP, "message": "x"})
    ids = [r["data"]["message_id"] for r in (r1, r2, r3)]
    assert ids == [1001, 1002, 1003]
    got = w.handle("get_msg", {"message_id": 1002})["data"]
    assert got["message_type"] == "private" and got["message"][0]["type"] == "face"
    assert got["raw_message"] == "[CQ:face,id=1]yo"
    g = w.handle("get_msg", {"message_id": "1001"})["data"]
    assert g["group_id"] == GROUP and g["sender"]["user_id"] == SELF_ID
    assert w.handle("delete_msg", {"message_id": 1001})["status"] == "ok"
    assert w.handle("delete_msg", {"message_id": 1001})["status"] == "failed"
    assert w.handle("get_msg", {"message_id": 999})["retcode"] == 100
    assert w.handle("send_group_msg", {"message": "no group"})["retcode"] == 100
    assert w.handle("send_msg", {"message": "nobody"})["retcode"] == 100
    fwd = w.handle("send_group_forward_msg", {"group_id": GROUP, "messages": [{}, {}]})
    assert fwd["data"]["forward_id"].startswith("fwd-")


def test_string_format_get_msg():
    w = make_world("string")
    mid = w.handle("send_group_msg", {"group_id": GROUP, "message": "a[CQ:at,qq=1]"})["data"]["message_id"]
    assert w.handle("get_msg", {"message_id": mid})["data"]["message"] == "a[CQ:at,qq=1]"


def test_unknown_noop_and_async_suffix():
    w = make_world()
    assert w.handle("definitely_not_an_action", {})["retcode"] == 1404
    assert w.handle("set_input_status", {})["status"] == "ok"
    assert w.handle("x_custom", {})["status"] == "ok"
    resp = w.handle("send_group_msg_async", {"group_id": GROUP, "message": "x"})
    assert resp["status"] == "async" and resp["retcode"] == 1
    assert len(w.messages) == 1
    assert w.handle("nope_async", {})["retcode"] == 1404
    assert w.handle("get_login_info", "not a dict")["status"] == "ok"


def test_fault_state_counting():
    rules, _ = parse_faults(
        [
            {"match": {"action": "send_group_msg", "nth": 2}, "do": {"retcode": 1200}},
            {"match": {"action": "get_msg", "every": 2}, "do": {"drop": True}},
            {"match": {"action": "*", "nth": 6}, "do": {"close": True}},
            {"match": {"action": "get_status"}, "do": {"delay": 1}, "targets": ["other"]},
        ]
    )
    st = FaultState(rules, "me")
    seq = ["send_group_msg", "send_group_msg", "get_msg", "get_msg", "get_status", "get_login_info", "send_group_msg"]
    decisions = [st.decide(a) for a in seq]
    labels = [d.label if d else None for d in decisions]
    assert decisions[0] is None
    assert decisions[1].retcode == 1200
    assert decisions[2] is None and decisions[3].drop
    assert decisions[4] is None  # targeted at another target
    assert decisions[5].close  # 6th action overall
    assert decisions[6] is None  # 3rd send_group_msg
    assert labels[1].startswith("send_group_msg:")
