import json

from claude_ops import transcript

M = transcript.MARKER
REFUSED = (f"{M} Your message to another session was refused (1 recipient: uds:/path/to/peer.sock; "
           "msg_id: 0d0e0f10-1111-4222-8333-444455556666): that session is not accepting cross-session "
           "messages (the feature is off there, or a setting or policy there refuses them). Not delivered "
           "to that session's Claude. Do not wait for a reply and do not resend; tell the user, or choose "
           "another approach.")


def _notice(text, uuid="u-1", ts="2026-01-05T10:00:00.000Z", **kw):
    # the shape Claude Code writes for a notice it queues into the sender's conversation
    return {"parentUuid": "p-0", "isSidechain": False, "type": "user",
            "message": {"role": "user", "content": text}, "isMeta": True, "uuid": uuid,
            "timestamp": ts, "sessionId": "s1", **kw}


def _write(path, records, tail=b""):
    with open(path, "wb") as fh:
        for r in records:
            fh.write(json.dumps(r).encode() + b"\n")
        fh.write(tail)
    return path


def test_a_refused_notice_is_read_with_its_parts(tmp_path):
    p = _write(tmp_path / "t.jsonl", [_notice(REFUSED)])
    notices, end = transcript.delivery_notices(p)
    assert end == p.stat().st_size
    assert notices == [{
        "key": "u-1", "timestamp": "2026-01-05T10:00:00.000Z", "text": REFUSED, "kind": "refused",
        "route": "local", "count": 1, "recipients": ["uds:/path/to/peer.sock"],
        "msg_ids": ["0d0e0f10-1111-4222-8333-444455556666"], "reason": None}]


def test_content_as_a_list_is_read_from_its_first_element(tmp_path):
    p = _write(tmp_path / "t.jsonl", [_notice([{"type": "text", "text": REFUSED}])])
    assert [n["kind"] for n in transcript.delivery_notices(p)[0]] == ["refused"]


def test_the_tool_description_quoting_the_marker_is_not_a_notice(tmp_path):
    # the near miss: SendMessage's own description holds the marker in the middle of a sentence
    desc = ("A successful send means the message reached that session, not that its Claude read it: "
            f"a session can refuse them outright, and for a session on this machine a `{M}` tells you "
            "when that happens.")
    records = [
        {"type": "attachment", "uuid": "a-1", "attachment": {
            "type": "deferred_tools_record", "entries": [{"name": "SendMessage", "description": desc}]}},
        _notice(desc, uuid="u-2"),  # even in a meta record, text that does not START with it is not one
        {"type": "user", "uuid": "u-3", "message": {"content": [
            {"type": "tool_result", "content": f"queued there, a {M} follows if that session refuses it"}]}},
    ]
    p = _write(tmp_path / "t.jsonl", records)
    assert transcript.delivery_notices(p)[0] == []


def test_a_person_quoting_a_notice_is_not_a_notice(tmp_path):
    typed = {"type": "user", "uuid": "u-4", "message": {"role": "user", "content": REFUSED}}
    peer = _notice(REFUSED, uuid="u-5", origin={"kind": "peer", "from": "uds:/path/to/other.sock"})
    meta_false = _notice(REFUSED, uuid="u-6", isMeta=False)
    system = {"type": "system", "uuid": "u-7", "isMeta": True, "content": REFUSED}
    p = _write(tmp_path / "t.jsonl", [typed, peer, meta_false, system])
    assert transcript.delivery_notices(p)[0] == []


def test_an_unknown_wording_is_kept_and_nothing_is_guessed(tmp_path):
    text = f"{M} Something new happened to a message (msg_id: abc)."
    p = _write(tmp_path / "t.jsonl", [_notice(text)])
    (n,), _ = transcript.delivery_notices(p)
    assert n["key"] == "u-1" and n["text"] == text and n["kind"] == "unknown"
    assert [n[k] for k in ("route", "count", "recipients", "msg_ids", "reason")] == [None] * 5


def test_a_half_written_last_line_waits_for_the_next_read(tmp_path):
    first = _notice(REFUSED)
    second = json.dumps(_notice(REFUSED, uuid="u-2")).encode()
    p = _write(tmp_path / "t.jsonl", [first], tail=second[:40])
    notices, end = transcript.delivery_notices(p)
    assert [n["key"] for n in notices] == ["u-1"]
    assert end == len(json.dumps(first).encode()) + 1
    with open(p, "ab") as fh:
        fh.write(second[40:] + b"\n")
    notices, end2 = transcript.delivery_notices(p, end)
    assert [n["key"] for n in notices] == ["u-2"]
    assert end2 == p.stat().st_size
    assert transcript.delivery_notices(p, end2) == ([], end2)


def test_reading_from_an_offset_skips_what_was_read(tmp_path):
    p = _write(tmp_path / "t.jsonl", [_notice(REFUSED, uuid="u-1"), {"type": "assistant", "uuid": "x"}])
    _, end = transcript.delivery_notices(p)
    with open(p, "ab") as fh:
        fh.write(json.dumps(_notice(REFUSED, uuid="u-2")).encode() + b"\n")
    notices, _ = transcript.delivery_notices(p, end)
    assert [n["key"] for n in notices] == ["u-2"]


def test_a_record_without_uuid_is_keyed_by_its_line_offset(tmp_path):
    other = {"type": "assistant", "uuid": "x"}
    rec = _notice(REFUSED)
    del rec["uuid"]
    p = _write(tmp_path / "t.jsonl", [other, rec])
    (n,), _ = transcript.delivery_notices(p)
    assert n["key"] == f"@{len(json.dumps(other).encode()) + 1}"


def test_a_broken_line_in_the_middle_is_passed_over(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_bytes(b'{"type": "user", "x": "' + M.encode() + b'\n' + json.dumps(_notice(REFUSED)).encode() + b"\n")
    assert [n["key"] for n in transcript.delivery_notices(p)[0]] == ["u-1"]


def test_each_wording_claude_code_writes_gives_its_kind():
    sends = " (2 recipients: a, b; msg_id: m1, m2)"
    cases = {
        f"{M} 2 of your messages to another session were held by that session{sends}. NOT delivered": "held",
        f"{M} Your message to another session was denied by the recipient user{sends}. Not": "denied",
        f"{M} Your message to another session was not approved before expiry{sends}. Not": "expired",
        f"{M} Your message to another session was approved and released to that session{sends}.": "delivered",
        f"{M} Your message to another session was refused: that session is not accepting": "refused",
        f"{M} Do not resend now: one of your messages to another session was dropped at that session's "
        "inbox (msg_id: m1) and NOT delivered (its queue of undelivered peer messages was full).": "dropped",
        f"{M} Your message to a cloud or Remote Control session (msg_id: m1): that session reports that "
        "it does not accept cross-session messages (the feature is off there).": "refused",
        f"{M} Your message to a cloud or Remote Control session (msg_id: m1): that session reports that "
        "it is holding it. NOT delivered": "held",
        f"{M} 3 of your messages to a cloud or Remote Control session (msg_id: m1, m2, m3) are no longer "
        "waiting there, and it is not known": "taken",
    }
    for text, kind in cases.items():
        assert transcript.parse(text)["kind"] == kind, text
    held = transcript.parse(next(iter(cases)))
    assert (held["count"], held["recipients"], held["msg_ids"]) == (2, ["a", "b"], ["m1", "m2"])
    dropped = transcript.parse(list(cases)[5])
    assert dropped["reason"] == "its queue of undelivered peer messages was full"
    assert transcript.parse(list(cases)[4])["recipients"] == []
    assert transcript.parse(f"{M} Your message to a cloud or Remote Control session (msg_id: m1): "
                            "that session reports that it sang a song.")["kind"] == "unknown"


def test_a_cut_list_drops_the_ellipsis():
    text = f"{M} 7 of your messages to another session were refused (msg_id: a, b, c, d, e, …): that"
    parts = transcript.parse(text)
    assert parts["count"] == 7 and parts["msg_ids"] == ["a", "b", "c", "d", "e"]


def _user(text="go"):
    return {"type": "user", "message": {"content": text}}


def _result(text="fine"):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "content": text}]}}


def _says(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def test_the_last_turn_starts_at_the_newest_message_of_the_user(tmp_path):
    turn = [_user("second"), _says("I look"), _result(), {"type": "system"}, _says("Done é —")]
    p = _write(tmp_path / "t.jsonl", [_user("first"), _says("one"), _result(), _says("two"), *turn])
    assert transcript.last_turn(p) == turn


def test_a_turn_longer_than_many_blocks_is_whole(tmp_path):
    turn = [_user("go"), *(_result("x" * 700_000 + str(i)) for i in range(5)), _says("Done")]
    p = _write(tmp_path / "t.jsonl", [_user("first"), _says("one"), *turn])
    assert transcript.last_turn(p) == turn


def test_a_transcript_with_no_message_of_the_user_is_given_whole(tmp_path):
    records = [{"type": "summary"}, _result(), _says("Done")]
    assert transcript.last_turn(_write(tmp_path / "t.jsonl", records)) == records
    assert transcript.last_turn(_write(tmp_path / "e.jsonl", [])) == []


def test_a_line_still_being_written_is_left_out(tmp_path):
    turn = [_user("go"), _says("Done")]
    p = _write(tmp_path / "t.jsonl", turn, tail=b'{"type": "assistant", "message": {"content": [{"type": "te')
    assert transcript.last_turn(p) == turn


def test_nothing_before_the_last_turn_is_kept_or_parsed(tmp_path, monkeypatch):
    p, parsed, loads = tmp_path / "t.jsonl", [], json.loads
    with open(p, "wb") as fh:
        fh.truncate(3 << 30)  # three gigabytes before the turn, with no place on the disk
        fh.seek(0, 2)
        for r in (_user("first"), _user("go"), _says("Done")):
            fh.write(b"\n" + json.dumps(r).encode())
    monkeypatch.setattr(transcript.json, "loads", lambda s: parsed.append(len(s)) or loads(s))
    assert transcript.last_turn(p) == [_user("go"), _says("Done")]
    assert len(parsed) == 2


def test_the_final_text_of_a_stop_event_is_the_newest_record(tmp_path):
    p = _write(tmp_path / "t.jsonl", [_user("go"), _result()])  # the final text is not written yet
    turn = transcript.ended_turn({"transcript_path": str(p), "last_assistant_message": "Done"})
    assert turn[:2] == [_user("go"), _result()]
    assert [(r["type"], r["message"]["content"]) for r in turn[2:]] == [("assistant", "Done")]
    for said in ({}, {"last_assistant_message": ""}, {"last_assistant_message": None}):
        assert transcript.ended_turn({"transcript_path": str(p), **said}) == [_user("go"), _result()]
