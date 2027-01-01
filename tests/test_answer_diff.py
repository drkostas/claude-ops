import json

import pytest

from claude_ops.answer_diff import missing, unused


def j(value):
    return json.dumps(value)


def test_the_same_answer_and_one_with_more_lose_nothing():
    old = j({"a": 1, "b": {"c": "Saved. Nothing else."}, "d": [], "e": None})
    assert missing(old, old) == []
    assert missing(old, j({"a": 1.0, "b": {"c": "Nothing else. Saved. New."}, "d": [], "e": None, "f": 2})) == []


@pytest.mark.parametrize("old, new", [(3, 4), (1, True), (True, 1), (0, False), (None, 0), ("5", 5),
                                      (5, "5"), ("", "x"), ([], [1]), ({}, {"a": 1})])
def test_a_changed_value_is_a_problem(old, new):
    assert len(missing(j({"n": old}), j({"n": new}))) == 1


def test_a_long_decimal_is_not_rounded():
    assert missing('{"n": 0.10000000000000000001}', '{"n": 0.1}')


def test_a_lost_field_and_a_dropped_one():
    old, new = j({"meta": {"time": 1, "host": "example.org"}}), j({})
    assert missing(old, new) == ['meta.time: gone (was 1)', 'meta.host: gone (was "example.org")']
    assert missing(old, new, {"meta": "noise"}) == []
    assert missing(old, new, {"meta.time": "noise"}) == ['meta.host: gone (was "example.org")']


def test_a_key_with_a_dot_is_not_a_path():
    old = j({"a.b": 1})
    assert missing(old, j({"a": {"b": 1}}))
    assert missing(old, "{}", {'["a.b"]': "noise"}) == []


def test_a_lost_sentence_in_text():
    old = "The file was saved. Two tests failed.\nRun them again"
    assert missing(old, "Two  tests failed\nRun them again.\nThe file was saved.") == []
    assert missing(old, "The file was saved. Run them again.") == ["lost sentence 'Two tests failed'"]


def test_a_sentence_inside_a_longer_one_does_not_count():
    assert missing("3 files changed.", "13 files changed.")
    assert missing("The build passed", "The build passed only on one machine")


@pytest.mark.parametrize("old, new", [
    ("1. Stop the server.\n2. Delete the folder.", "1. Delete the folder.\n2. Stop the server."),
    ("Delete no. 5. Keep no. 6.", "Delete no. 6. Keep no. 5."),
    ("Ask Dr. Smith. Avoid Dr. Jones.", "Ask Dr. Jones. Avoid Dr. Smith."),
    ("Keep logs, e.g. A. Delete caches, e.g. B.", "Keep logs, e.g. B. Delete caches, e.g. A."),
    ("Is it saved? No. Is it running? Yes.", "Is it saved? Yes. Is it running? No."),
    ("Run git add .", "Run git add"), ("Saved to build/.", "Saved to build/"), ("cwd:\n.", "cwd:")])
def test_a_period_that_ends_no_sentence(old, new):
    assert missing(old, old) == []
    assert missing(old, new)


def test_a_lost_sentence_in_a_json_string():
    assert missing(j({"msg": "Done. Restart needed."}), j({"msg": "Done."})) == ["msg: lost sentence 'Restart needed'"]


def test_invalid_json_on_one_side_is_compared_as_text():
    assert missing('{"a": 1}', '{"a": 1')
    assert missing("Saved.", '{"a": "Saved."}')
    assert missing('{"a": 1,', '{"a": 1,') == []


def test_a_key_written_twice_is_not_hidden():
    assert missing('{"a": 1, "a": 2}', '{"a": 2}')


def test_a_reordered_list():
    old = j({"rows": [{"id": 1, "s": "up"}, {"id": 2, "s": "down"}]})
    assert missing(old, j({"rows": [{"id": 2, "s": "down"}, {"id": 1, "s": "up", "x": 0}]})) == []
    swapped = missing(old, j({"rows": [{"id": 1, "s": "down"}, {"id": 2, "s": "up"}]}))
    assert len(swapped) == 2


def test_two_equal_items_need_two():
    assert len(missing("[7, 7]", "[7]")) == 1


def test_a_list_match_moves_to_make_room():
    assert missing(j([{"a": 1}, {"a": 1, "b": 2}]), j([{"a": 1, "b": 2}, {"a": 1}])) == []


def test_fields_of_items_and_whole_items_can_be_dropped():
    old = j({"rows": [{"id": 1, "t": 5}, {"id": 2, "t": 6}]})
    used = set()
    drops = {"rows[].t": "noise"}
    assert missing(old, j({"rows": [{"id": 2}, {"id": 1}]}), drops, used=used) == []
    assert unused(used, drops) == []
    assert missing(old, j({"rows": [{"id": 1}]}), drops)
    assert missing(old, j({"rows": [{"id": 1, "t": 5}]}), {"rows[]": "only the first is shown"}) == []


def test_a_reworded_sentence_keeps_its_values():
    rule = {"There are {n} files in {dir}.": "{dir}: {n} files"}
    old = "There are 3 files in /path/to."
    assert missing(old, "/path/to: 3 files", reworded=rule) == []
    assert missing(j([old]), j(["/path/to: 3 files"]), reworded=rule) == []
    for new in ("/path/to: 4 files", "/path/to: 13 files", "/path/too: 3 files"):
        assert missing(old, new, reworded=rule), new


@pytest.mark.parametrize("rule", [{"{n} files in {dir}": "{n} files"}, {"One. Two": "x"}, {"x": ""},
                                  {"{n} ok": "{n} {state}"}, {"Nothing was saved": "{x}"}])
def test_a_template_that_cannot_keep_its_promise_is_refused(rule):
    with pytest.raises(ValueError):
        missing("a", "a", reworded=rule)


def test_entries_unused_across_every_call():
    drops = {"a": "noise", "b": "noise", "never": "stale"}
    rules = {"{n} ok": "ok {n}", "{n} bad": "bad {n}"}
    used = set()
    assert missing(j({"a": 1, "b": 2}), j({"b": 2}), drops, rules, used) == []
    assert missing("4 ok", "ok 4", drops, rules, used) == []
    # "b" was still there, so its entry excused nothing
    assert unused(used, drops, rules) == ["unused dropped entry: b", "unused dropped entry: never",
                                          "unused reworded entry: {n} bad"]


def test_a_reworded_entry_that_did_not_hold_is_not_used():
    used, rules = set(), {"{n} ok": "ok {n}"}
    assert missing("4 ok", "ok 5", reworded=rules, used=used)
    assert unused(used, reworded=rules) == ["unused reworded entry: {n} ok"]
