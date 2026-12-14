"""json_line.fit: a record as JSON under a length, shortened in its content and never cut in its text."""
from __future__ import annotations

import datetime as dt
import json

import pytest

from claude_ops.json_line import SHORTENED, fit


def _run(n_files: int, reason: str = "the file changed while it was read", error: str | None = None) -> dict:
    """A run record as a job writes it: counts, a long list, a nested detail, and the reason at the end."""
    return {"status": "held", "outcome": "partial", "copied": n_files, "skipped": 3, "ok": False,
            "detail": {"files": [f"/data/folder-{i:05d}/a long file name {i}.bin" for i in range(n_files)],
                       "notes": "x" * 5000, "tries": 2},
            "reason": reason, **({"error": error} if error else {})}


def test_a_record_that_fits_is_written_in_full():
    r = {"status": "held", "copied": 3, "files": ["a", "b", "c"], "reason": "fine"}
    assert fit(r, 4000) == json.dumps(r)


def test_a_record_exactly_at_the_limit_is_unchanged_and_one_over_is_shortened():
    r = {"a": "x" * 500}
    text = json.dumps(r)
    assert fit(r, len(text)) == text
    out = fit(r, len(text) - 1)
    assert len(out) <= len(text) - 1 and json.loads(out) != r


@pytest.mark.parametrize("n", [50, 500, 5000])
def test_a_long_record_parses_stays_under_the_limit_and_keeps_counts_reason_and_error(n):
    reason = "held back because " + "the checksum differed " * 20
    r = _run(n, reason=reason, error="Traceback: " + "line " * 100)
    out = fit(r, 4000)
    assert len(out) <= 4000
    got = json.loads(out)
    assert (got["status"], got["copied"], got["skipped"], got["ok"], got["detail"]["tries"]) == ("held", n, 3, False, 2)
    assert got["reason"] == reason and got["error"] == r["error"]
    assert got[SHORTENED] == len(json.dumps(r))
    files = got["detail"]["files"]
    assert files[0] == r["detail"]["files"][0]
    assert files[-1].endswith("more left out)") and str(n - (len(files) - 1)) in files[-1]
    assert got["detail"]["notes"].startswith("xxx") and "more characters left out" in got["detail"]["notes"]


def test_the_slice_it_replaces_breaks_the_line_and_loses_the_reason():
    r = _run(500)
    sliced = json.dumps(r)[:4000]
    with pytest.raises(json.JSONDecodeError):
        json.loads(sliced)
    assert "reason" not in sliced
    assert json.loads(fit(r, 4000))["reason"] == r["reason"]


def test_whole_fields_too_long_for_the_limit_are_shortened_last():
    r = {"count": 7, "reason": "r" * 5000}
    out = fit(r, 300)
    got = json.loads(out)
    assert len(out) <= 300 and got["count"] == 7 and got["reason"].startswith("rrr")


def test_other_fields_can_be_kept_whole():
    r = {"why": "w" * 600, "list": list(range(2000))}
    got = json.loads(fit(r, 1500, whole=("why",)))
    assert got["why"] == r["why"]


def test_a_whole_field_keeps_a_list_or_an_object_whole_too():
    # longer than the 400 characters a text keeps, and more than the 10 entries a list keeps, on the first try
    lines = [f"line {i}: " + "t" * 450 for i in range(12)]
    r = {"error": lines, "reason": {"step": "copy", "said": "s" * 500}, "noise": "z" * 20000}
    out = fit(r, 8000)
    got = json.loads(out)
    assert len(out) <= 8000 and got["error"] == lines and got["reason"] == r["reason"]
    assert got["noise"].startswith("zzz") and len(got["noise"]) < 20000


def test_a_whole_list_too_long_for_the_limit_is_shortened_last():
    r = {"count": 2, "error": ["e" * 400 for _ in range(50)]}
    out = fit(r, 600)
    got = json.loads(out)
    assert len(out) <= 600 and got["count"] == 2 and got["error"][-1].endswith("left out)")


def test_a_whole_field_that_fits_alone_but_not_beside_the_rest_is_shortened_too():
    # numbers are never shortened, so 30 long ones leave too little room for a reason that fits the limit alone
    # (30 keys and a reason stay under the 40 keys where an object starts to leave keys out)
    r = {**{f"n{i:02d}": 1_000_000_000 + i for i in range(30)}, "reason": "r" * 600}
    assert len(json.dumps({"reason": r["reason"]})) < 900 < len(json.dumps(r))
    out = fit(r, 900)
    got = json.loads(out)
    assert len(out) <= 900 and all(got[f"n{i:02d}"] == 1_000_000_000 + i for i in range(30))
    assert got["reason"].startswith("rrr") and len(got["reason"]) < 600


def test_a_whole_field_keeps_its_whole_value_at_any_depth():
    # each error is longer than the 400 characters a text keeps on the first try, inside a list entry and deeper
    said = "e" * 450
    r = {"runs": [{"id": i, "error": f"run {i}: {said}", "log": "l" * 3000} for i in range(3)],
         "detail": {"step": {"error": said, "notes": "n" * 3000}}}
    out = fit(r, 4000)
    got = json.loads(out)
    assert len(out) <= 4000 and [x["error"] for x in got["runs"]] == [f"run {i}: {said}" for i in range(3)]
    assert got["detail"]["step"]["error"] == said and len(got["detail"]["step"]["notes"]) < 3000


def test_a_record_that_already_says_how_long_it_was_keeps_its_own_length():
    first = json.loads(fit({"files": [f"file {i}" for i in range(2000)], "n": 2000}, 1200))
    again = json.loads(fit({**first, "extra": "x" * 5000}, 800))
    assert again[SHORTENED] == first[SHORTENED] and again["n"] == 2000


def test_an_object_with_many_keys_keeps_its_numbers_and_says_how_many_keys_it_left_out():
    r = {f"path/{i}": {"size": i, "name": "n" * 50} for i in range(300)}
    r.update({"total": 300, "reason": "many"})
    got = json.loads(fit(r, 3000))
    assert got["total"] == 300 and got["reason"] == "many" and got["keys_left_out"] > 0


def test_a_list_at_the_top_says_how_many_entries_it_left_out():
    out = fit(list(range(5000)), 200)
    got = json.loads(out)
    assert len(out) <= 200 and got[0] == 0 and got[-1].endswith("left out)")


def test_indent_and_default_are_json_dumps_own():
    r = {"when": dt.datetime(2026, 1, 2, 3, 4, 5), "items": ["a" * 100] * 200, "reason": "x"}
    out = fit(r, 2000, indent=1)
    assert "\n" in out and len(out) <= 2000
    assert json.loads(out)["when"] == "2026-01-02 03:04:05"


def test_a_limit_too_small_for_anything_is_refused():
    with pytest.raises(ValueError):
        fit({"a": "x" * 100}, 5)
