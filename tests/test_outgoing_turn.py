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
    ("Open [the page](https://example.org/b).", "https://example.org/b"), ("I merged #13.", "names #13"), ("PR 13 has failed.", "names PR 13"),
    ("The change #1 is merged, and #120 is merged.", "names #120"), ("#13 is merged, so tell me when you are ready.", "#13"),
    ("No problem, #13 is merged.", "#13"), ("Let me check the door on the left.", "announces"), ("Open [the site](https://example.net).", "https://example.net"),
])
def test_a_claim_without_its_source_is_held(body, words):
    records = [use("Bash", {"command": "show 12"}), result("12 merged, see https://example.org/a"), use("send", {"body": "#13 and plan.py"}, number="t2")]
    assert holds(outgoing_turn.sourced(call("send", {"body": body}, TEXTS, records)), words)


@pytest.mark.parametrize("body", [
    "The change #12 is merged.", "The change #13 comes later.", "I checked the door.",
    "Open [the page](https://example.org/a).", "Open [the page](https://example.org/a). It is short.", "The door is open.",
    "If #13 is merged, the door opens.", "Is #13 merged, or is it still open?", "I did not read whether #13 is merged.", "Once plan.py is fixed, I send it.",
    "The list in notes.md is up to you.", "I will confirm by Friday.", "I will look at it on Monday.", "Open [the page](https://example.org/b).", "Open [the site](https://example.org).", "Node.js is installed.",
    "plan.py is fixed.", "notes.md is fixed.", "1a2b3c4 is merged.",
])
def test_a_claim_with_its_source_passes(body):
    records = [user("please"), use("Bash", {"command": "show 12"}), result([{"type": "text", "text": "12 merged, see https://example.org/a and https://example.org/b/?tab=1 "
                                                                            '\x1b[32mplan.py\x1b[0m {"out":"M\\tnotes.md"} v1.2-5-g1a2b3c4'}])]
    assert outgoing_turn.sourced(call("send", {"body": body}, TEXTS, records)) == flows.Pass()


def test_a_state_needs_a_reading_since_the_newest_message():
    fresh = {**TEXTS, "turn": True}
    old = [user("look"), use("Bash", {"command": "show 12"}), result("12 merged")]
    body = {"body": "The change #12 is merged."}
    assert outgoing_turn.sourced(call("send", body, fresh, old)) == flows.Pass()
    asked = [*old, user("and now?")]
    assert outgoing_turn.sourced(call("send", body, TEXTS, asked)) == flows.Pass()
    assert holds(outgoing_turn.sourced(call("send", body, fresh, asked)), "nothing you read in this turn names #12")
    assert holds(outgoing_turn.sourced(call("send", {"body": "That is repaired now."}, fresh, [user("and now?")])), "you read nothing in this turn")
    assert outgoing_turn.sourced(call("send", {"body": "I will begin on Monday."}, fresh, asked)) == flows.Pass()
    other = [*asked, use("Bash", {"command": "show 13"}), result("13 open")]
    assert holds(outgoing_turn.sourced(call("send", body, fresh, other)), "nothing you read in this turn names #12")
    told = [user("the door is open, tell Bob")]
    assert outgoing_turn.sourced(call("send", {"body": "The door is open."}, fresh, told)) == flows.Pass()
    assert outgoing_turn.sourced(call("send", {"body": "Nothing is waiting for you."}, fresh, told)) == flows.Pass()
    assert outgoing_turn.sourced(call("send", body, fresh, [*old, user("<note>a job ended</note>")])) == flows.Pass()
    for asks in ("Is #12 merged?", "is the door open or closed?", "How is the office?"):
        said = "The change #12 is merged." if "#" in asks else "The server is off." if "office" in asks else "The door is open."
        assert holds(outgoing_turn.sourced(call("send", {"body": said}, fresh, [user(asks)])))
    picture = {"type": "user", "message": {"content": [{"type": "image"}]}}
    assert holds(outgoing_turn.sourced(call("send", body, fresh, [*old, picture])), "#12")
    meta = [*old, user("a reminder", isMeta=True)]
    assert outgoing_turn.sourced(call("send", body, fresh, meta)) == flows.Pass()


@pytest.mark.parametrize("body, words", [
    ("We counted 431 doors.", "431"), ("The rest costs 8 percent.", "does not say of what"), ("It takes 2,500 steps.", "2,500"),
    ("We counted 431 doors, 430 were closed and 1 was open.", "431, 430"), ("We have 431 doors and 200 gates, 631 together.", "631"),
    ("It costs 1.250,00 euros.", "1.250,00"), ("It costs €1.250.", "1.250"), ("It costs 1.250 EUR.", "1.250"), ("It costs 45,20 €.", "45,20"),
    ("It costs 21.431 €.", "21.431"), ("It costs €1.412.", "1.412"), ("It costs 412,17 €.", "412,17"), ("It costs €1.350, and more.", "1.350"),
    ("It costs 1.350.000,00 €.", "1.350.000,00"),
    ("Row 415 250,45 € each, or 250.45.", "415 250,45"), ("The total was 1 350,00 in May.", "1 350,00"),
    ("It costs 9,90 €.", "9,90"), ("It costs €9.", "9"), ("It costs 5 euros.", "5"), ("It costs 1 350,00 €.", "1 350,00"),
    ("We counted 1431 rows.", "1431"), ("Rows 1,45 failed.", "1,45"), ("It costs EUR 1.350.", "1.350"), ("It costs £1.350.", "1.350"), ("Prices are 16,45 and 13,50.", "16,45, 13,50"),
    ("The job ran in 431 seconds.", "431"), ("We passed 45/60 tests.", "45"),
])
def test_a_number_from_nowhere_is_held(body, words):
    assert holds(outgoing_turn.counted(call("send", {"body": body}, TEXTS, [result("412 doors, 1,171 steps in 1.431 s, 21 and 86, row 17")])), words)


@pytest.mark.parametrize("body", [
    "We counted 412 doors.", "It takes about 1,200 steps.", "It costs 40 percent of the price, which is 412.", "I am 100% sure about 412.", "The battery is at 40 percent of 412.", "It has 9.5k rows, and 412.",
    "It has 412MB.", "It took 14.7 hours.", "There are 30 open and 25 closed doors, 55 together, of 412.", "The 40k rows cost 412.",
])
def test_a_number_that_was_read_passes(body):
    assert outgoing_turn.counted(call("send", {"body": body}, TEXTS, [result("[8,412,17,2026,3,1000,7,99,25] 1,171 steps, 9500 rows, 14.714285714285714, 40%, 30 open, 25 closed")])) == flows.Pass()


@pytest.mark.parametrize("body, known", [
    ("It costs 388.18.", "388,18"), ("It costs 1.250,00 euros.", "1,250.00"), ("It costs 1,250 euros.", "1.250,00 €"), ("It costs € 1.250 now.", "1250"),
    ("It costs 45,20 €.", "45.20"), ("It costs 1,250 euros.", "1.250 €"), ("It is 1.250 long.", "1.25"),
    ("Rows 14,15 failed.", "row 14, row 15"), ("Rows 14,15 and 16 failed.", "[14, 15, 16]"), ("Rows 3,14,15 failed.", "3 14 15"), ("The rate is 1.085 EUR per dollar.", "1.0853"),
    ("Fuel is €1.859.", "1.8594"), ("A kWh is 0.125 euros.", "0.1254"), ("IP 192.168.100.200,22 open.", "192.168.100.200 22"), ("Version 2.100.200,45 came.", "2.100.200 45"),
    ("It costs EUR 21.250.", "21250"), ("It costs **21.250** €.", "21250"), ("It costs 21.250,- €.", "21250"), ("It costs 1,45 €.", "1,45"), ("It costs 1 250,00 €.", "1250"), ("It costs 1\u202f250,00 €.", "1250"), ("Room 12 250,00 € each.", "250.00"),
    ("It costs 0 €.", "nothing"), ("The total was 1 250,00 in May.", "1250"), ("It costs 1 250,00 and is stated in euros.", "1250"), ("Call 20 250,00 now.", "20250"),
    ("It costs 1 250 300,45 €.", "1 250 300,45 €"), ("Row 1 431 250,45 € each.", "row 1431, price 250.45"), ("Rows 12 431,12 failed.", "12 431 12"),
    ("It costs 45 €\n3 shops have it.", "45"), ("It costs 45 € 3 times.", "45"), ("It changed to EUR\n3 files moved.", "nothing"), ("We have 5 euro coins.", "nothing"), ("There are 3 files for 45,20 €.", "45.20"), ("We waited 9 days and paid €45.", "45"),
    ("See https://example.org/14,15 now.", "nothing"), ("See item-431,12 now.", "nothing"), ("At 10:30,45 came.", "45"), ("#120,45 came.", "45"),
    ("On 2/1/2026,45 came.", "45"), ("On 1 May 2026,45 came.", "45"), ("On May 14,15 doors.", "15"), ("Rows 14,15 failed, 29 together.", "14 15"),
    ("It costs 21.250 to 31.500 €.", "21250 31500"), ("It costs €21.250, and more.", "21250"), ("There were 21,45k.", "21450"), ("It is 100,00% of it.", "nothing"),
    ("It costs 1.250.000,00 €.", "1250000"), ("It costs 388.2.", "388.18"), ("It costs 388.", "388.18"), ("It took 415.", "412"),
    ("It took about 415.", "412"), ("It took about 41 minutes.", "2460"), ("It took 41 minutes.", "2460"),
])
def test_a_rounded_number_is_known_and_a_near_one_only_when_it_says_so(body, known):
    answer = outgoing_turn.counted(call("send", {"body": body}, TEXTS, [result(known)]))
    assert holds(answer) == (body in ("It took 415.", "It took 41 minutes."))


def test_a_number_from_a_picture_of_this_turn_is_not_called_unread():
    seen = [user("go"), use("screenshot", {}), result([{"type": "image"}])]
    assert outgoing_turn.counted(call("send", {"body": "It costs 388.18."}, TEXTS, seen)) == flows.Pass()
    assert holds(outgoing_turn.counted(call("send", {"body": "It costs 388.18."}, TEXTS, [*seen, user("and now?")])), "388.18")


@pytest.mark.parametrize("body", ["We have 3 doors.", "It is 14:55 on 28 December 2026.", "See #431 and version 2.14.99.", "They said \"431 doors\".", "Meet on 2026-01-28.",
                                  "Meet on 28/01/2026.", "Meet on Jan. 28.", "I ask again in 30 minutes.", "It is there 24/7.", "a-" * 50_000, "a." * 50_000])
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


def test_the_line_is_the_same_in_other_marks_and_the_newest_reading_counts():
    line = "Not allowed: touching the owner\u2019s roses. Only the owner can lift that."
    got = ITEM.replace("Not allowed: touching the roses. Only the owner can lift that.", f"- {line}") + "\n## Another note\nNot allowed: smoking."
    brief = f"Order 1a2b3c4d\n## Limits\n> {line}"
    assert outgoing_turn.passed_on(call("start", {"brief": brief}, PASS_ON, [result(ITEM), result(got)])) == flows.Pass()
    assert holds(outgoing_turn.passed_on(call("start", {"brief": brief}, PASS_ON, [result(got), result(ITEM)])), "touching the roses")
    assert holds(outgoing_turn.passed_on(call("start", {"brief": "1a2b3c4d"}, PASS_ON, [result(json.dumps({"order": ITEM}))])), "the roses")
    assert holds(outgoing_turn.passed_on(call("message", {"chat": "garden", "kind": "work", "text": "Do 1a2b3c4d."}, PASS_ON, [result(ITEM)], facts={"chat": "me"})))
    asked = ITEM.replace("Ask: Cut", "Ask: From garden. Cut")
    assert outgoing_turn.passed_on(call("message", {"chat": "garden", "kind": "work", "text": "May I begin 1a2b3c4d?"}, PASS_ON, [result(asked)], facts={"chat": "me"})) is None


@pytest.mark.parametrize("tool, given, wanted", [
    ("start", {"brief": "Order 1a2b3c4d: cut it.\nNot allowed:  touching the roses. Only the owner\ncan lift that."}, flows.Pass()),
    ("start", {"brief": "Order 9a9b9c9d: cut the hedge."}, None),
    ("message", {"chat": "garden", "text": "About 1a2b3c4d: done.", "reply_to": "1a2b3c4d"}, None),
    ("message", {"chat": "garden", "text": "1a2b3c4d is done.", "kind": "note"}, None),
    ("message", {"chat": "garden", "text": "1a2b3c4d is done."}, None),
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
               [user("do not run many")], [user("Stop, I forbid you to run many.")], [user("Never run many again")], [user("run many", isCompactSummary=True)],
               [user("run many", origin={"kind": "peer"})],
               [use("Bash", {"command": "run many"})]):
        assert holds(outgoing_turn.helper(call("Many", {}, HELPER, no)), "after the user asked")
    assert outgoing_turn.helper(call("Many", {}, HELPER, [user("Please run many today"), result("x")])) == flows.Pass()
    for yes in ("[Image #1] run many please", "No problem, run many.", "Why not run many?", "I do not mind, run many.", "Not sure. Run many then."):
        assert outgoing_turn.helper(call("Many", {}, HELPER, [user(yes)])) == flows.Pass(), yes


def test_the_address_of_a_picture_is_read_as_a_page_shows_it(tmp_path):
    path = tmp_path / "my map.png"
    path.write_bytes(b"x")
    os.utime(path, (900, 900))
    look = [use("Read", {"file_path": str(path)}), result([{"type": "image"}])]
    page = tmp_path / "page.md"
    for shown in ("![x](my%20map.png)", "![x](<my map.png>)", '<img src="my map.png">', f"![x](file://{tmp_path}/my%20map.png)"):
        page.write_text(f"{shown}\n\n```\n![x](example.png)\n```\n")
        assert outgoing_turn.pictures(call("publish", {"path": str(page)}, PICTURES, look)) == flows.Pass(), shown
        assert holds(outgoing_turn.pictures(call("publish", {"path": str(page)}, PICTURES, [])), "have not looked"), shown
    assert outgoing_turn.pictures(call("ask", {"pictures": ["my map.png"]}, PICTURES, look, cwd=str(tmp_path))) == flows.Pass()
    (tmp_path / "map.png").write_bytes(b"x")
    other = [use("screenshot", {"q": "othermap.png"}), result([{"type": "image"}])]
    assert holds(outgoing_turn.pictures(call("ask", {"pictures": [str(tmp_path / "map.png")]}, PICTURES, other)), "have not looked")


@pytest.mark.parametrize("records", [
    [None, "x", 7, ["y"]], [{"type": "user"}, {"type": "user", "message": None}, {"type": "assistant", "message": "x"}],
    [use("Read", "map.png"), result("x", number=["t"])], [use(["a"], {"a": 1}, number=["t"])],
])
def test_odd_records_break_nothing(records, tmp_path):
    path = tmp_path / "map.png"
    path.write_bytes(b"x")
    body = {"body": "#13 is merged, 431 doors, " + "9" * 400}
    outgoing_turn.sourced(call("send", body, TEXTS, records))
    outgoing_turn.counted(call("send", body, TEXTS, records))
    outgoing_turn.pictures(call("ask", {"pictures": [str(path)]}, PICTURES, records))
    outgoing_turn.passed_on(call("start", {"brief": "1a2b3c4d"}, PASS_ON, records))
    outgoing_turn.helper(call("Many", {}, HELPER, records))
    outgoing_turn.pictures(call("publish", {"path": "a\0.md"}, PICTURES, records))


def test_long_texts_and_many_things_stay_quick():
    read = [result("word " * 800_000)]
    for body in (" ".join(str(100_000 + 7 * n) for n in range(12_000)), " ".join(f"file{n}.py is fixed." for n in range(3000)),
                 "#13 is merged " + "?" * 50_000 + "a", "Open https://example.org/a. " * 3000,
                 " ".join(f"{n}.{n + 100},00 €" for n in range(100, 800))):
        for check in (outgoing_turn.counted, outgoing_turn.sourced):
            began = time.process_time()
            check(call("send", {"body": body}, TEXTS, read))
            assert time.process_time() - began < 2, (check.__name__, body[:20])


def test_an_order_with_its_own_headings_keeps_its_line():
    got = "Item: 1a2b3c4d\nAsk: Cut the garden hedge.\n## Limits\nNot allowed: touching the roses. Only the owner can lift that.\nState: open"
    given = {"chat": "garden", "kind": "work", "text": "Do 1a2b3c4d."}
    assert holds(outgoing_turn.passed_on(call("message", given, PASS_ON, [result(got)], facts={"chat": "me"})), "the roses")
    outgoing_turn.passed_on(call("message", given, PASS_ON, [result(got)], facts="me"))


PAGE = {"stored": {"tool": "publish", "name": "title", "file": "path", "address": "book://page/"}, "named": {"ask": ["page"]},
        "drafts": {"publish": {"show": False}}}


def at(minute):
    return f"2026-01-02T10:{minute:02}:00.000Z"


def test_a_page_goes_out_after_it_was_seen(tmp_path):
    path = tmp_path / "plan.md"
    path.write_text("# Plan")
    minute = lambda n: outgoing_turn._when({"timestamp": at(n)})   # noqa: E731
    store = [use("publish", {"title": "plan", "path": str(path), "show": False}, at(5), "a"), result("ok", at(5), "a")]
    look = lambda n: [use("screenshot", {}, at(n), "b"), result([{"type": "image"}], at(n), "b")]   # noqa: E731
    for tool, given in [("send", {"body": "See [the plan](book://page/plan)."}), ("ask", {"page": "plan"}), ("publish", {"title": "plan", "path": str(path)})]:
        seen = lambda records: outgoing_turn.page_seen(call(tool, given, PAGE, records))   # noqa: B023, E731
        os.utime(path, (minute(2), minute(2)))
        assert holds(seen(store), "the page plan") and holds(seen(look(1) + store), "since it last changed")
        clock = lambda n: outgoing_turn._clock(minute(n))   # noqa: E731
        assert holds(seen(look(1) + store), f"(at {clock(2)}, and your last look was at {clock(1)})")
        assert holds(seen(store), f"(at {clock(2)}, and you have looked at no picture)")
        assert seen(look(3) + store) == seen(store + look(7)) == flows.Pass(), "a look before the page was stored counts too"
    os.utime(path, (minute(4), minute(4)))
    assert holds(outgoing_turn.page_seen(call("ask", {"page": "plan"}, PAGE, look(3) + store)), "plan")
    small = tmp_path / "cat.png"
    small.write_text("x")
    os.utime(small, (minute(1), minute(1)))
    cat = [use("Read", {"file_path": str(small)}, at(7), "b"), result([{"type": "image"}], at(7), "b")]
    assert holds(outgoing_turn.page_seen(call("ask", {"page": "plan"}, PAGE, store + cat))), "a picture from before the page shows something else"
    os.utime(small, (minute(6), minute(6)))
    assert outgoing_turn.page_seen(call("ask", {"page": "plan"}, PAGE, store + cat)) == flows.Pass()
    path.unlink()
    again = [use("publish", {"title": "plan", "path": str(path), "show": False}, at(10), "c"), result(json.dumps({"ok": False}), at(10), "c")]
    assert outgoing_turn.page_seen(call("ask", {"page": "plan"}, PAGE, again)) is None, "a store that was refused stored nothing"
    assert outgoing_turn.page_seen(call("ask", {"page": "plan"}, PAGE, look(3) + store)) == flows.Pass(), "without the file nobody can say"
    assert holds(outgoing_turn.page_seen(call("ask", {"page": "plan"}, PAGE, store)), "plan"), "but no look at all is still none"
    assert holds(outgoing_turn.page_seen(call("ask", {"page": "plan"}, PAGE, [use("publish", {"title": "plan", "path": "/gone.md"}, "", "a"), result("ok", "", "a")])), "last changed. Open"), "and a time that nobody knows is not named"
    untimed = [use("screenshot", {}, "", "b"), result([{"type": "image"}], "", "b")]
    assert outgoing_turn.page_seen(call("ask", {"page": "plan"}, PAGE, store + untimed)) == flows.Pass()
    several = {**PAGE, "stored": {**PAGE["stored"], "address": ["book://page/", "/go/page/"]}}
    for body in ("See https://example.org/go/page/plan", "See _book://page/plan_.", "See book://page/plan#part"):
        assert holds(outgoing_turn.page_seen(call("send", {"body": body}, several, store)), "plan")
    blind = [use("screenshot", {}, at(7), "b"), result([{"type": "image"}], at(7), "b", is_error=True)]
    assert holds(outgoing_turn.page_seen(call("ask", {"page": "plan"}, PAGE, store + blind)))


def test_a_page_that_was_not_stored_again_is_still_the_one_that_was_seen(tmp_path):
    talk, path = tmp_path / "talk.jsonl", tmp_path / "gone.md"
    store = lambda n, number: [use("publish", {"title": " plan ", "path": str(path), "show": False}, at(n), number)]   # noqa: E731
    look = [use("screenshot", {}, at(7), "b"), result([{"type": "image"}], at(7), "b")]
    path.write_text("# Plan")
    late = outgoing_turn._when({"timestamp": at(8)})
    os.utime(path, (late, late))

    def seen(records):
        talk.write_text("\n".join(json.dumps(r) for r in records) + "\n")
        return outgoing_turn.page_seen(flows.Call({"tool_name": "ask", "tool_input": {"page": "plan"}, "transcript_path": str(talk)}, PAGE))
    good = store(5, "a") + [result('{"ok": true, "pictures": {"ok": false}}', at(5), "a")] + look
    assert seen(good) == flows.Pass()
    assert holds(seen(good + store(10, "c") + [result("ok", at(10), "c")]), "plan")
    for no in (result('{"ok": false, "refused": true}', at(10), "c"), result([{"type": "text", "text": '{"result": "{\\"ok\\": false}"}'}], at(10), "c"),
               result("no", at(10), "c", is_error=True)):
        assert seen(good + store(10, "c") + [no]) == flows.Pass()
        assert seen(store(10, "c") + [no]) is None


def test_what_is_no_page_of_this_session_is_no_moment():
    store = [use("publish", {"title": "plan", "path": "/x/plan.md"}, at(1), "a")]
    for tool, given in [("send", {"body": "See book://page/other."}), ("send", {"body": "The plan is there."}), ("ask", {"page": None}), ("ask", {"page": ["plan"]}),
                        ("publish", {"title": "plan", "path": "/x/plan.md", "show": False})]:
        assert outgoing_turn.page_seen(call(tool, given, PAGE, store)) is None
    assert holds(outgoing_turn.page_seen(call("publish", {"title": "new", "path": "/x/new.md"}, PAGE, store)), "new")
    assert outgoing_turn.page_seen(flows.Call({"tool_name": "ask", "tool_input": {"page": "plan"}}, PAGE)) is None


@pytest.mark.parametrize("address, want", [
    ("https://example.org/a", False), ("https://example.org/a#second-part", False), ("https://example.org/a/#second-part", False),
    ("https://example.org/app#/other", True), ("https://example.org/ab", True), ("https://example.org/b#second-part", True),
    ("https://maps.example.org/search?q=baker", False), ("https://maps.example.org/place/7", True),
])
def test_an_address_is_known_by_its_page(address, want):
    records = [use("Bash", {"command": "list"}), result("https://example.org/a and https://example.org/app")]
    settings = {**TEXTS, "built": ["https://maps.example.org/search?", "", 7]}   # an empty start would let every address pass
    assert holds(outgoing_turn.sourced(call("send", {"body": f"Open [it]({address})."}, settings, records)), "stands in nothing you read") == want


def test_an_address_read_long_ago_is_known(tmp_path):
    path = tmp_path / "talk.jsonl"
    old = [use("Bash", {"command": "list"}), result("https://example.org/a")]
    said = use("send", {"body": "https://example.org/b"}, number="t2")
    path.write_text("\n".join(json.dumps(r) for r in [*old, said, *[result("x" * 900_000, number=f"n{n}") for n in range(6)]]) + "\n")
    answer = lambda name: outgoing_turn.sourced(flows.Call({"tool_name": "send", "transcript_path": str(path),
                                                            "tool_input": {"body": f"Open https://example.org/{name}. Again https://example.org/{name}."}}, TEXTS))
    assert answer("a") == flows.Pass()
    got = answer("b")                                   # the session only wrote it itself
    assert holds(got, "https://example.org/b") and got.say.count("example.org/b") == 1


@pytest.mark.parametrize("read, sent, want", [
    ("https://example.org/pull/1#c-5", "https://example.org/pull/1#c-5", False), ("https://example.org/pull/1/#c-5", "https://example.org/pull/1#c-5", False),
    ("https://example.org/pull/1#c-5", "https://example.org/pull/1", False), ("https://example.org/pull/1", "https://example.org/pull/1#c-999", True),
    ("https://example.org/mail/", "https://example.org/mail/#inbox/zzz", True), ("https://example.org/a?x=1&amp;y=2", "https://example.org/a?x=1&y=2", False),
    ("https://example.org/a?x=1\\u0026y=2", "https://example.org/a?x=1&y=2", False), ("https:\\/\\/example.org\\/a", "https://example.org/a", False),
    ("https://example.org/café", "https://example.org/caf%C3%A9", False), ("http://www.example.org/a", "https://example.org/a", False),
    ("https://example.org/a", "https://Example.org/a", False), ("https://example.org/b/?x=1", "https://example.org/b?x=1", False),
    ("https://notexample.org/a", "https://example.org/a", True), ("https://example.organic", "https://example.org", True),
    ("It is on example.org.", "https://example.org", False), ("https://Example.org/Docs", "https://Example.org/Docs", False),
    ("https://Example.org/docs", "https://example.org/docs", False), ("https://Example.org", "https://example.org", False),
    ("https://example.org/foo%20bar", "https://example.org/foo", True), ("https://example.org/report%2C2026", "https://example.org/report", True),
    ("https://example.org/foo%20bar", "https://example.org/foo%20bar", False), ("https://example.org/a", "https://example.org/a#step-2", False),
    ("https://example.org/a.py", "https://example.org/a.py#L120-L130", False), ("https://example.org/a", "https://example.org/a#comment-1234", True),
])
def test_an_address_is_the_same_in_every_spelling(read, sent, want, tmp_path):
    near = [use("Bash", {"command": "list"}), result(read)]
    assert holds(outgoing_turn.sourced(call("send", {"body": f"Open [it]({sent})."}, TEXTS, near)), "address") == want
    path = tmp_path / "talk.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [*near, *[result("x" * 900_000, number=f"n{n}") for n in range(6)]]) + "\n")
    far = flows.Call({"tool_name": "send", "transcript_path": str(path), "tool_input": {"body": f"Open [it]({sent})."}}, TEXTS)
    assert holds(outgoing_turn.sourced(far), "address") == want


@pytest.mark.parametrize("answer", [{"content": "no", "is_error": True}, {"content": '{"ok": false, "why": "%s"}'}])
def test_a_refusal_that_repeats_the_address_is_no_source(answer):
    body = {"body": "Open https://example.org/zzz and 431 doors."}
    first = outgoing_turn.sourced(call("send", body, TEXTS, [result("x")]))
    content = answer["content"] % first.say if "%s" in answer["content"] else first.say
    again = [result("x"), use("send", body, number="t9"), result(content, number="t9", **{k: v for k, v in answer.items() if k != "content"})]
    assert outgoing_turn.sourced(call("send", body, TEXTS, again)) == first
    sent = [result("x"), use("send", body, number="t9"), result('{"ok": true, "see": "https://example.org/zzz"}', number="t9")]
    assert outgoing_turn.sourced(call("send", body, TEXTS, sent)) == flows.Pass()


@pytest.mark.parametrize("built", ["https://maps.example.org/", None, 5, {}])
def test_an_odd_setting_lets_no_address_pass(built):
    assert holds(outgoing_turn.sourced(call("send", {"body": "Open https://example.org/zzz."}, {**TEXTS, "built": built}, [result("x")])), "zzz")


def test_an_unknown_address_behind_many_known_ones_is_found():
    known = " ".join(f"https://example.org/k{n}" for n in range(60))
    got = outgoing_turn.sourced(call("send", {"body": f"{known} https://example.org/zzz"}, TEXTS, [result(known)]))
    assert holds(got, "zzz") and "/k" not in got.say


def test_another_refusal_is_read_and_ours_is_none_even_alone():
    limit = [use("send", {"body": "x"}, number="t9"), result("Refused, the limit is 4000 characters", number="t9", is_error=True)]
    assert outgoing_turn.counted(call("send", {"body": "We allow 4000 characters."}, TEXTS, limit)) == flows.Pass()
    body = {"body": "Open https://example.org/zzz."}
    ours = outgoing_turn.sourced(call("send", body, TEXTS, [result("x")]))
    assert outgoing_turn.sourced(call("send", body, TEXTS, [result("x"), result(ours.say, number="t9", is_error=True)])) == ours


def test_addresses_in_another_spelling_hide_no_unknown_one():
    many = [f"http://www.example.org/k{n}" for n in range(60)]
    text = " ".join(x.replace("http://www.", "https://") for x in many)
    got = outgoing_turn.sourced(call("send", {"body": f"{text} https://example.org/zzz"}, TEXTS, [result(" ".join(many))]))
    assert holds(got, "zzz") and "/k" not in got.say
