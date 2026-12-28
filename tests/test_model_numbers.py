"""model_numbers: numbers with their origin beside the prices, and the effort levels of Claude Code's page."""
from __future__ import annotations

import json
import threading

import pytest

from claude_ops import cli, model_numbers as mn, model_prices as mp
from test_model_prices import DAY, OPUS, PAGE, later

ROW = {"value": 60.0, "low": 55.0, "high": 65.0, "unit": "dollars for one point", "how": "measured", "by": "us", "on": "a week",
       "cases": 146, "source": "fit.py"}
EFFORTS = """## Adjust effort

| Model | Levels |
| :- | :- |
| Opus 9 and later | `low`, `medium`, `high` |
| Sonnet 8 | `low`, `high` |

The order is this.

1. The model's default effort is not this line, because it goes on
5. The model's default effort:

   * `medium`: Opus 9 and later
   * `high`: other models in the [effort levels table](#adjust)

   If somebody sets another one, that is used.

   * `low`: a list that is not about the default
"""


@pytest.fixture
def file(tmp_path):
    at = tmp_path / "prices.json"
    assert mp.update(at, get=lambda: PAGE, now=DAY).ok
    return at


def test_a_number_is_kept_with_its_origin_beside_the_prices(file):
    kept = mn.keep({"limit/opus": ROW}, file, now=DAY)
    assert (kept.names, kept.left, kept.nothing) == (["limit/opus"], [], [])
    table = mp.load(file)
    assert mn.value("limit/opus", table) == 60.0 and mn.get("limit/opus", table)["at"].startswith("2026-01-02")
    assert mp.rates("claude-opus-9-1", table=table).output == 20
    with pytest.raises(LookupError):
        mn.get("limit/sonnet", table)


@pytest.mark.parametrize("change, says", [
    ({"how": "guessed"}, "`how` is one of"), ({"how": None}, "`how` is one of"),
    ({"source": " "}, "does not say its source"), ({"by": None, "on": ""}, "its by, on"), ({"unit": ""}, "its unit"),
    ({"low": None, "high": None}, "a measured number has a range"), ({"cases": None}, "number of cases"),
    ({"low": None}, "`low` and `high`"), ({"low": 61.0}, "not between"), ({"value": 66.0}, "not between"),
    ({"value": float("nan")}, "not a number"), ({"value": True}, "not a number"), ({"value": "60"}, "not a number"),
    ({"value": None}, "needs `why`"), ({"sorce": "x"}, "unknown field sorce"),
])
def test_a_number_without_its_origin_is_refused_and_nothing_is_written(file, change, says):
    before = file.read_bytes()
    with pytest.raises(mn.NotANumber, match=says):
        mn.keep({"good": ROW, "bad": {**ROW, **change}}, file)
    assert file.read_bytes() == before


def test_a_row_without_a_value_field_is_refused(file):
    with pytest.raises(mn.NotANumber, match="has no value"):
        mn.keep({"bad": {k: v for k, v in ROW.items() if k != "value"}}, file)


def test_a_published_number_needs_no_range(file):
    row = {k: v for k, v in ROW.items() if k not in ("low", "high", "cases")}
    assert mn.keep({"a": {**row, "how": "published"}, "b": {**row, "how": "calculated"}}, file).names == ["a", "b"]


@pytest.mark.parametrize("value, left", [(65.0, False), (55.0, False), (65.1, True), (54.9, True)])
def test_a_number_that_leaves_its_old_range_is_named_and_kept(file, value, left):
    mn.keep({"n": ROW}, file, now=DAY)
    kept = mn.keep({"n": {**ROW, "value": value, "low": 40.0, "high": 80.0}}, file, now=later(days=1))
    old = {"name": "n", "value": value, "low": 55.0, "high": 65.0, "at": DAY.isoformat(timespec="seconds")}
    assert kept.left == ([old] if left else [])
    row = mn.get("n", mp.load(file))
    assert row["value"] == value and [b["value"] for b in row["before"]] == [60.0]


def test_a_number_in_another_unit_is_a_new_number(file):
    mn.keep({"n": ROW}, file, now=DAY)
    kept = mn.keep({"n": {**ROW, "unit": "euros", "value": 6.0, "low": 5.0, "high": 7.0}}, file, now=later(days=1))
    assert kept.left == [] and mn.get("n", mp.load(file))["before"][0]["unit"] == "dollars for one point"


def test_when_nothing_could_be_told_the_last_good_number_stays_with_its_day(file):
    mn.keep({"n": ROW, "never": {"value": None, "why": "too few cases"}}, file, now=DAY)
    kept = mn.keep({"n": {"value": None, "why": "too few cases since the change"}}, file, now=later(days=3))
    table = mp.load(file)
    row = mn.get("n", table)
    assert kept.nothing == ["n"] and row["value"] == 60.0 and row["at"][:10] == "2026-01-02" and row["last_try"]["at"][:10] == "2026-01-05"
    with pytest.raises(LookupError):
        mn.get("never", table)
    assert any("never: not known. too few cases" in line for line in mn.show(table))
    mn.keep({"n": ROW}, file, now=later(days=4))
    assert "last_try" not in mn.get("n", mp.load(file))


def test_only_a_year_of_earlier_values_is_kept(file, monkeypatch):
    monkeypatch.setattr(mn, "MOST_BEFORE", 2)
    for i in range(5):
        mn.keep({"n": {**ROW, "value": 60.0 + i}}, file, now=later(days=i))
    assert [b["value"] for b in mn.get("n", mp.load(file))["before"]] == [62.0, 63.0]


def test_a_reading_of_the_prices_keeps_the_numbers_also_one_that_failed_or_ran_meanwhile(file):
    mn.keep({"a": ROW}, file)

    def slow_page():
        mn.keep({"meanwhile": ROW}, file)
        return PAGE.replace(OPUS, OPUS.replace("$20", "$25"))
    assert mp.update(file, get=slow_page).ok
    assert set(mp.load(file)["numbers"]) == {"a", "meanwhile"} and mp.rates("claude-opus-9-1", table=mp.load(file)).output == 25

    def broken_page():
        mn.keep({"later": ROW}, file)
        raise OSError("no network")
    assert not mp.update(file, get=broken_page).ok
    assert set(mp.load(file)["numbers"]) == {"a", "meanwhile", "later"}


@pytest.mark.parametrize("slow_one", ["fails", "sees the same", "sees the page before"])
def test_a_slow_reading_never_puts_older_prices_back(file, slow_one):
    dearer = PAGE.replace(OPUS, OPUS.replace("$20", "$25"))

    def slow():
        assert [c["after"] for c in mp.update(file, get=lambda: dearer, now=later(hours=1)).changes] == ["25"]
        if slow_one == "fails":
            raise OSError("no network")
        return dearer if slow_one == "sees the same" else PAGE
    got = mp.update(file, get=slow, now=later(hours=2))
    table = mp.load(file)
    if slow_one == "sees the page before":      # a page that really goes back is a change like any other, and is written down
        assert [(c["before"], c["after"]) for c in table["changes"]] == [("20", "25"), ("25", "20")]
        return
    assert mp.rates("claude-opus-9-1", table=table).output == 25 and [c["after"] for c in table["changes"]] == ["25"]
    assert got.changes == [] and got.ok == (slow_one != "fails") and table["last_try"]["ok"] == got.ok


def test_two_programs_at_once_lose_nothing(file):
    jobs = [threading.Thread(target=mn.keep, args=({f"n{i}": ROW}, file)) for i in range(12)]
    [j.start() for j in jobs]
    [j.join() for j in jobs]
    assert len(mp.load(file)["numbers"]) == 12


def test_the_effort_levels_and_the_default_are_read_as_the_page_words_them():
    assert mn.parse_efforts(EFFORTS) == {
        "levels": {"Opus 9 and later": ["low", "medium", "high"], "Sonnet 8": ["low", "high"]},
        "defaults": {"medium": "Opus 9 and later", "high": "other models in the effort levels table"}}


@pytest.mark.parametrize("page, says", [
    ("<html>", "no table of effort levels and no list of default levels"),
    (EFFORTS.replace("| Model | Levels |", "| Model | Steps |"), "no table of effort levels"),
    (EFFORTS.replace("5. The model's default effort:", "5. Something else:"), "no list of default levels"),
    (EFFORTS.replace("`low`, `high` |", "all |"), "not understood"),
])
def test_a_page_that_looks_different_is_refused(page, says):
    with pytest.raises(mp.PageChanged, match=says):
        mn.parse_efforts(page)


def test_a_changed_level_is_said_once_and_kept(file):
    assert mn.update_efforts(file, get=lambda: EFFORTS, now=DAY) == (True, [])
    other = EFFORTS.replace("| `low`, `medium`, `high` |", "| `low`, `medium`, `high`, `max` |").replace("* `medium`:", "* `high2`:")
    ok, words = mn.update_efforts(file, get=lambda: other, now=later(days=1))
    assert ok and words == [
        "Effort levels in Claude Code for Opus 9 and later: low, medium, high before, low, medium, high, max now.",
        "Models that start at effort medium: Opus 9 and later before, not on the page now.",
        "Models that start at effort high2: not on the page before, Opus 9 and later now."]
    assert mn.update_efforts(file, get=lambda: other, now=later(days=2)) == (True, [])
    assert [c["at"][:10] for c in mp.load(file)["efforts"]["changes"]] == ["2026-01-03"] * 3


def test_a_page_that_cannot_be_read_leaves_the_levels_and_says_why(file):
    mn.update_efforts(file, get=lambda: EFFORTS, now=DAY)

    def down():
        raise OSError("no network")
    ok, words = mn.update_efforts(file, get=down, now=later(days=1))
    e = mp.load(file)["efforts"]
    assert not ok and "could not be read: no network" in words[0] and e["read_at"][:10] == "2026-01-02" and len(e["levels"]) == 2
    assert "brought nothing" in "\n".join(mn.show(mp.load(file)))
    assert mn.update_efforts(file, get=lambda: EFFORTS, now=later(days=2)) == (True, [])


def test_the_table_shows_each_number_with_where_it_came_from(file):
    mn.keep({"n": ROW, "p": {"value": 3.6, "unit": "times", "how": "published", "by": "a company", "on": "its own use", "source":
                            "example.org", "opened": False, "own_tool": True}}, file, now=DAY)
    text = mp.show(mp.load(file))
    assert "n: 60 (55 to 65) dollars for one point. Measured by us on a week, 146 cases. Source fit.py, kept 2026-01-02." in text
    assert "Published by a company" in text and "Its author has a tool with this number. We did not open the source ourselves." in text


def test_the_command_keeps_a_file_and_names_what_left_its_range(file, tmp_path, capsys, monkeypatch):
    rows = tmp_path / "rows.json"
    rows.write_text(json.dumps({"n": ROW}))
    run = lambda *a: cli.main(["model-prices", "--file", str(file), *a])  # noqa: E731
    assert run("--keep", str(rows)) == 0
    rows.write_text(json.dumps({"n": {**ROW, "value": 70, "high": 80}}))
    assert run("--keep", str(rows)) == 0 and "n is 70 now, outside the 55.0 to 65.0" in capsys.readouterr().err
    rows.write_text(json.dumps({"n": {**ROW, "how": "guessed"}}))
    assert run("--keep", str(rows)) == 1 and "nothing was kept" in capsys.readouterr().err
    monkeypatch.setattr(mp, "fetch", lambda url=mp.PAGE: EFFORTS)
    assert run("--efforts") == 0 and run() == 0 and "Effort levels of Sonnet 8: low, high" in capsys.readouterr().out
    assert cli.main(["model-prices", "--file", str(tmp_path / "none.json"), "--efforts"]) == 2
