from onebot_stub import protocol as p


def test_cq_roundtrip_escapes_special_chars():
    segs = [
        p.text_segment("a&b [x], y"),
        p.at_segment(10000),
        p.image_segment("http://stub/p,1.png", file="p,1.png"),
        p.reply_segment(1001),
    ]
    cq = p.segments_to_cq(segs)
    assert cq.startswith("a&amp;b &#91;x&#93;, y[CQ:at,qq=10000]")
    assert "url=http://stub/p&#44;1.png" in cq
    assert p.parse_cq(cq) == segs


def test_parse_cq_plain_text_and_params():
    assert p.parse_cq("hi") == [p.text_segment("hi")]
    assert p.parse_cq("[CQ:face,id=14]ok") == [{"type": "face", "data": {"id": "14"}}, p.text_segment("ok")]
    assert p.parse_cq("[CQ:shake]") == [{"type": "shake", "data": {}}]


def test_normalize_message_variants():
    assert p.normalize_message("[CQ:at,qq=1] hi") == [p.at_segment(1), p.text_segment(" hi")]
    assert p.normalize_message("[CQ:at,qq=1]", auto_escape=True) == [p.text_segment("[CQ:at,qq=1]")]
    assert p.normalize_message({"type": "text", "data": {"text": "x"}}) == [p.text_segment("x")]
    assert p.normalize_message(["x", p.face_segment(1)]) == [p.text_segment("x"), p.face_segment(1)]
    assert p.normalize_message(None) == []
    assert p.normalize_message(42) == []


def test_reply_ids_and_plain_text():
    segs = [p.reply_segment(1005), p.at_segment(10000), p.text_segment(" hi"), p.image_segment("http://x/a.png")]
    assert p.reply_ids(segs) == [1005]
    assert p.plain_text(segs) == "[reply]@10000 hi[image]"


def test_group_message_event_array_and_string():
    segs = [p.at_segment(10000), p.text_segment(" hi")]
    ev = p.group_message_event(
        self_id=10000, time=1700000000, message_id=1001, group_id=30003, user_id=20001, segments=segs,
        fmt="array", nickname="Alice", card="A", role="owner",
    )
    assert ev["post_type"] == "message" and ev["message_type"] == "group" and ev["sub_type"] == "normal"
    assert ev["message"] == segs
    assert ev["raw_message"] == "[CQ:at,qq=10000] hi"
    assert ev["sender"]["role"] == "owner" and ev["sender"]["card"] == "A"
    assert "echo" not in ev
    ev_s = p.group_message_event(
        self_id=10000, time=1, message_id=1, group_id=1, user_id=2, segments=segs, fmt="string"
    )
    assert ev_s["message"] == "[CQ:at,qq=10000] hi"


def test_private_message_event():
    ev = p.private_message_event(
        self_id=10000, time=1, message_id=7, user_id=20001, segments=[p.text_segment("hey")], fmt="array",
        nickname="Alice",
    )
    assert ev["message_type"] == "private" and ev["sub_type"] == "friend"
    assert ev["sender"]["nickname"] == "Alice"
    assert "group_id" not in ev and "echo" not in ev


def test_notice_and_meta_events():
    poke = p.poke_event(self_id=1, time=1, user_id=2, target_id=1, group_id=3)
    assert (poke["post_type"], poke["notice_type"], poke["sub_type"], poke["group_id"]) == ("notice", "notify", "poke", 3)
    private_poke = p.poke_event(self_id=1, time=1, user_id=2, target_id=1)
    assert "group_id" not in private_poke and private_poke["sender_id"] == 2
    recall = p.group_recall_event(self_id=1, time=1, group_id=3, user_id=2, operator_id=2, message_id=99)
    assert recall["notice_type"] == "group_recall" and recall["message_id"] == 99
    assert p.friend_recall_event(self_id=1, time=1, user_id=2, message_id=5)["notice_type"] == "friend_recall"
    inc = p.group_member_event(self_id=1, time=1, increase=True, group_id=3, user_id=4, operator_id=4)
    assert inc["notice_type"] == "group_increase" and inc["sub_type"] == "approve"
    dec = p.group_member_event(self_id=1, time=1, increase=False, group_id=3, user_id=4, operator_id=4)
    assert dec["notice_type"] == "group_decrease" and dec["sub_type"] == "leave"
    hb = p.heartbeat_event(self_id=1, time=1, interval_ms=5000)
    assert hb["meta_event_type"] == "heartbeat" and hb["interval"] == 5000 and hb["status"]["online"] is True
    lc = p.lifecycle_event(self_id=1, time=1)
    assert lc["meta_event_type"] == "lifecycle" and lc["sub_type"] == "connect"
    fr = p.friend_request_event(self_id=1, time=1, user_id=2, comment="hi", flag="f")
    assert fr["post_type"] == "request" and fr["request_type"] == "friend"
    for frame in (poke, recall, inc, hb, lc, fr):
        assert "echo" not in frame


def test_responses():
    assert p.ok({"a": 1}, echo="x") == {
        "status": "ok", "retcode": 0, "data": {"a": 1}, "message": "", "wording": "", "echo": "x"
    }
    assert "echo" not in p.ok(None)
    assert p.failed(1404, "nope")["status"] == "failed"
    assert p.async_ok()["retcode"] == 1 and p.async_ok()["status"] == "async"


def test_chat_keys():
    assert p.chat_of_send("send_group_msg", {"group_id": "30003"}) == ("group", 30003)
    assert p.chat_of_send("send_private_msg", {"user_id": 5}) == ("private", 5)
    assert p.chat_of_send("send_msg", {"message_type": "group", "group_id": 1, "user_id": 2}) == ("group", 1)
    assert p.chat_of_send("send_msg", {"user_id": 2}) == ("private", 2)
    assert p.chat_of_send("send_msg", {"group_id": 9}) == ("group", 9)
    assert p.chat_of_send("send_group_msg", {}) is None
    assert p.chat_of_event({"post_type": "message", "group_id": 1, "user_id": 2}) == ("group", 1)
    assert p.chat_of_event({"post_type": "message", "user_id": 2}) == ("private", 2)
    assert p.chat_of_event({"post_type": "meta_event"}) is None
