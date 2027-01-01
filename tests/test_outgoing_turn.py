"""The checks that compare a text, a picture or a helper with the conversation before it."""
import json
import os
import time

import pytest

from claude_ops.hooks import flows, outgoing_turn

TEXTS = {"texts": {"send": ["body"]}}
NOW = "2026-01-02T10:00:00.000Z"


def user(text, **more):
    return {"type": "user", "timestamp": NOW, "message": {"content": text}, **more}


def use(name, given, at=NOW, number="t1"):
    return {"type": "assistant", "timestamp": at, "message": {"content": [{"type": "tool_use", "id": number, "name": name, "input": given}]}}


def result(content, at=NOW, number="t1", **more):
    return {"type": "user", "timestamp": at, "message": {"content": [{"type": "tool_result", "tool_use_id": number, "content": content, **more}]}}


def call(tool, given, settings, records, **more):
    return flows.Call({"tool_name": tool, "tool_input": given, "records": records, **more}, settings)


def holds(answer, words=""):
    return isinstance(answer, flows.Hold) and words in answer.say


def test_without_a_conversation_nothing_is_known(tmp_path):
    bare = flows.Call({"tool_name": "send", "tool_input": {"body": "#12 is merged and 99 came."}}, TEXTS)
    gone = flows.Call({"tool_name": "send", "tool_input": {"body": "#12 is merged and 99 came."}, "transcript_path": str(tmp_path / "x")}, TEXTS)
    for check in (outgoing_turn.sourced, outgoing_turn.counted):
        assert check(bare) is None and check(gone) is None


def test_the_conversation_is_read_from_its_file(tmp_path):
    path = tmp_path / "talk.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [use("Bash", {"command": "show 12"}), result("12 merged")]) + "\nno json\n")
    given = {"tool_name": "send", "transcript_path": str(path)}
    assert outgoing_turn.sourced(flows.Call({**given, "tool_input": {"body": "#12 is merged."}}, TEXTS)) == flows.Pass()
    assert holds(outgoing_turn.sourced(flows.Call({**given, "tool_input": {"body": "#13 is merged."}}, TEXTS)), "#13")


@pytest.mark.parametrize("body, words", [
    ("The change #13 is merged.", "names #13"), ("The file plan.py is fixed now.", "names plan.py"),
    ("Let me check the door.", "announces a check"), ("I will verify it.", "announces a check"),
    ("Open [the page](https://example.org/b).", "https://example.org/b"),
])
def test_a_claim_without_its_source_is_held(body, words):
    records = [use("Bash", {"command": "show 12"}), result("12 merged, see https://example.org/a"), use("send", {"body": "#13 and plan.py"}, number="t2")]
    assert holds(outgoing_turn.sourced(call("send", {"body": body}, TEXTS, records)), words)


@pytest.mark.parametrize("body", [
    "The change #12 is merged.", "The change #13 comes later.", "I checked the door.",
    "Open [the page](https://example.org/a).", "Open [the page](https://example.org/a). It is short.", "The door is open.",
])
def test_a_claim_with_its_source_passes(body):
    records = [user("please"), use("Bash", {"command": "show 12"}), result([{"type": "text", "text": "12 merged, see https://example.org/a"}])]
    assert outgoing_turn.sourced(call("send", {"body": body}, TEXTS, records)) == flows.Pass()


def test_a_state_needs_a_reading_since_the_newest_message():
    fresh = {**TEXTS, "turn": True}
    old = [user("look"), use("Bash", {"command": "show 12"}), result("12 merged")]
    body = {"body": "The change #12 is merged."}
    assert outgoing_turn.sourced(call("send", body, fresh, old)) == flows.Pass()
    asked = [*old, user("and now?")]
    assert outgoing_turn.sourced(call("send", body, TEXTS, asked)) == flows.Pass()
    assert holds(outgoing_turn.sourced(call("send", body, fresh, asked)), "you read nothing in this turn")
    assert outgoing_turn.sourced(call("send", {"body": "I will begin on Monday."}, fresh, asked)) == flows.Pass()
    other = [*asked, use("Bash", {"command": "show 13"}), result("13 open")]
    assert holds(outgoing_turn.sourced(call("send", body, fresh, other)), "nothing you read in this turn names #12")
    meta = [*old, user("a reminder", isMeta=True)]
    assert outgoing_turn.sourced(call("send", body, fresh, meta)) == flows.Pass()


@pytest.mark.parametrize("body, words", [
    ("We counted 431 doors.", "431"), ("The rest costs 8 percent.", "does not say of what"), ("It takes 2,500 steps.", "2,500"),
])
def test_a_number_from_nowhere_is_held(body, words):
    assert holds(outgoing_turn.counted(call("send", {"body": body}, TEXTS, [result("412 doors, 1,171 steps")])), words)


@pytest.mark.parametrize("body", [
    "We counted 412 doors.", "It takes about 1,200 steps.", "It costs 40 percent of the price, which is 412.",
])
def test_a_number_that_was_read_passes(body):
    assert outgoing_turn.counted(call("send", {"body": body}, TEXTS, [result("412 doors, 1,171 steps, 40%")])) == flows.Pass()


@pytest.mark.parametrize("body, known", [
    ("It costs 388.18.", "388,18"), ("It costs 388.2.", "388.18"), ("It costs 388.", "388.18"), ("It took 415.", "412"),
    ("It took about 415.", "412"), ("It took about 41 minutes.", "2460"), ("It took 41 minutes.", "2460"),
])
def test_a_rounded_number_is_known_and_a_near_one_only_when_it_says_so(body, known):
    answer = outgoing_turn.counted(call("send", {"body": body}, TEXTS, [result(known)]))
    assert holds(answer) == (body in ("It took 415.", "It took 41 minutes."))


@pytest.mark.parametrize("body", ["We have 3 doors.", "It is 14:55 on 28 December 2026.", "See #431 and version 2.14.99.", "They said \"431 doors\"."])
def test_a_text_without_a_count_is_no_moment(body):
    assert outgoing_turn.counted(call("send", {"body": body}, TEXTS, [result("nothing")])) is None


PICTURES = {"pictures": {"ask": ["pictures", "questions"]}, "pages": {"publish": "path"}, "drafts": {"publish": {"show": False}}}


def stamp(at):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at))


def test_a_picture_has_to_be_looked_at_after_its_last_change(tmp_path):
    path = tmp_path / "map.png"
    given = {"questions": [{"text": "Which?", "pictures": [{"path": str(path), "title": "a map"}]}]}
    look = [use("Read", {"file_path": str(path)}, stamp(1000)), result([{"type": "image"}], stamp(1001))]
    assert holds(outgoing_turn.pictures(call("ask", given, PICTURES, look)), "does not exist")
    path.write_bytes(b"x")
    os.utime(path, (900, 900))
    assert outgoing_turn.pictures(call("ask", given, PICTURES, look)) == flows.Pass()
    assert holds(outgoing_turn.pictures(call("ask", given, PICTURES, [])), "have not looked")
    other = [use("Read", {"file_path": str(tmp_path / "other" / "map.png")}), result([{"type": "image"}])]
    assert holds(outgoing_turn.pictures(call("ask", given, PICTURES, other)), "have not looked")
    failed = [look[0], result("no such file", stamp(1001), is_error=True)]
    assert holds(outgoing_turn.pictures(call("ask", given, PICTURES, failed)), "have not looked")
    os.utime(path, (2000, 2000))
    assert holds(outgoing_turn.pictures(call("ask", given, PICTURES, look)), "changed after")


def test_a_screenshot_tool_shows_its_picture_and_a_command_does_not(tmp_path):
    path = tmp_path / "shot.png"
    path.write_bytes(b"x")
    os.utime(path, (900, 900))
    given = {"pictures": [str(path)]}
    shown = [use("screenshot", {"filename": str(path)}), result([{"type": "image"}])]
    drawn = [use("Bash", {"command": f"draw {path}"}), result([{"type": "text", "text": "ok"}])]
    assert outgoing_turn.pictures(call("ask", given, PICTURES, shown)) == flows.Pass()
    assert holds(outgoing_turn.pictures(call("ask", given, PICTURES, drawn)), "have not looked")


def test_the_pictures_of_a_page_are_found_beside_it(tmp_path):
    (tmp_path / "a.png").write_bytes(b"x")
    page = tmp_path / "page.md"
    page.write_text("# A page\n\n![a map](a.png)\n\n![far](https://example.org/b.png)\n")
    answer = outgoing_turn.pictures(call("publish", {"path": str(page)}, PICTURES, []))
    assert holds(answer, str(tmp_path / "a.png")) and "b.png" not in answer.say
    assert outgoing_turn.pictures(call("publish", {"path": str(page), "show": False}, PICTURES, [])) is None
    page.write_text("# A page\n")
    assert outgoing_turn.pictures(call("publish", {"path": str(page)}, PICTURES, [])) is None


PASS_ON = {"texts": {"message": ["text"], "start": ["brief"]}, "signed": ["message"]}
ITEM = ("## Handover\n\nItem: 1a2b3c4d-0000-4000-8000-000000000000\nAsk: Cut the hedge.\n"
        "Not allowed: touching the roses. Only the owner can lift that.\nState: open")


@pytest.mark.parametrize("brief", [
    "Order 1a2b3c4d: cut the hedge.", "Order 1a2b3c4d: cut the hedge.\nNot allowed: the roses. Only the owner can lift that.",
])
def test_an_order_that_loses_the_line_is_held(brief):
    answer = outgoing_turn.passed_on(call("start", {"brief": brief}, PASS_ON, [result(ITEM)]))
    assert holds(answer, "Not allowed: touching the roses. Only the owner can lift that.")


@pytest.mark.parametrize("tool, given, wanted", [
    ("start", {"brief": "Order 1a2b3c4d: cut it.\nNot allowed:  touching the roses. Only the owner\ncan lift that."}, flows.Pass()),
    ("start", {"brief": "Order 9a9b9c9d: cut the hedge."}, None),
    ("message", {"chat": "garden", "text": "About 1a2b3c4d: done.", "reply_to": "1a2b3c4d"}, None),
    ("message", {"chat": "garden", "text": "1a2b3c4d is done.", "kind": "note"}, None),
    ("message", {"chat": "garden", "text": "May 1a2b3c4d go out?", "go_ask": True}, None),
    ("message", {"chat": "me", "text": "Go on with 1a2b3c4d.", "kind": "work"}, None),
])
def test_what_passes_no_order_on(tool, given, wanted):
    assert outgoing_turn.passed_on(call(tool, given, PASS_ON, [result(ITEM)], facts={"chat": "me"})) == wanted


HELPER = {"kinds": {"look": {"type": ["reader", "guide"], "model": "small"}, "read": {"model": "*"}, "other": {}}, "own_model": ["guide"],
          "asked": {"Many": r"\brun many\b"}}


@pytest.mark.parametrize("given, words", [
    ({"description": "count the doors"}, "Begin the description"), ({"description": "dance: doors"}, "Begin the description"),
    ({"description": "look: doors", "subagent_type": "writer", "model": "small"}, "reader or guide"),
    ({"description": "look: doors", "subagent_type": "reader", "model": "large"}, '"small"'),
    ({"description": "read: doors"}, "names its model"),
])
def test_a_helper_of_the_wrong_kind_is_held(given, words):
    assert holds(outgoing_turn.helper(call("Agent", given, HELPER, [])), words)


@pytest.mark.parametrize("given", [
    {"description": "look: doors", "subagent_type": "reader", "model": "small"}, {"description": "Look: doors", "subagent_type": "guide"},
    {"description": "read: doors", "model": "large"}, {"description": "other: doors"},
])
def test_a_helper_of_its_kind_passes(given):
    assert outgoing_turn.helper(call("Agent", given, HELPER, [])) == flows.Pass()


def test_a_tool_that_waits_for_the_word_of_the_user():
    for no in ([], [result("run many")], [user("<note>run many</note>")], [user("[bot] run many")], [user("run many", isMeta=True)],
               [use("Bash", {"command": "run many"})]):
        assert holds(outgoing_turn.helper(call("Many", {}, HELPER, no)), "after the user asked")
    assert outgoing_turn.helper(call("Many", {}, HELPER, [user("Please run many today"), result("x")])) == flows.Pass()
