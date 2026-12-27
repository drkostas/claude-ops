"""The sums of each quarter of an hour (claude_ops.meter_slots)."""
import json
import re

import pytest

from claude_ops import meter, meter_slots as ms

Q = ms.SLOT_S
T0 = 1_800_000_000 // Q * Q     # the start of a quarter
DAY = 86400


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "m.sqlite3"
    meter.connect(path).close()
    return path


def answer(db, mid, at, *, sid="s-1", model="claude-opus-9", output=100, effort="high"):
    with meter.connect(db) as c:
        c.execute("INSERT INTO responses(message_id, session_id, at, model, input, output, cache_read, cache_write, effort) "
                  "VALUES (?, ?, ?, ?, 0, ?, 0, 0, ?)", (mid, sid, at, model, output, effort))
    c.close()


def cost(db, at, dollars, *, sid="s-1", model="claude-opus-9[1m]", account="acc-a", source="main"):
    with meter.connect(db) as c:
        c.execute("INSERT INTO telemetry(minute, session_id, account, metric, model, query_source, value) VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (int(at // 60), sid, account, ms.COST, model, source, dollars))
    c.close()


def total(rows, name="cost"):
    return sum(r[name] or 0 for r in rows)


def test_a_report_is_shared_by_the_answers_since_the_one_before_it(db):
    answer(db, "m1", T0 + 10, output=300)
    answer(db, "m2", T0 + 40, output=100, effort="low")
    answer(db, "m3", T0 + 200, output=100)
    cost(db, T0 + 60, 4.0)
    cost(db, T0 + 240, 7.0)
    rows = ms.count(T0, T0 + Q, db=db)
    by = {r["effort"]: r for r in rows}
    assert by["high"]["cost"] == pytest.approx(3.0 + 7.0) and by["high"]["responses"] == 2
    assert by["low"]["cost"] == pytest.approx(1.0) and by["low"]["account"] == "acc-a"
    assert {r["model"] for r in rows} == {"claude-opus-9"}


def test_a_cost_reported_after_the_quarter_ended_counts_in_the_quarter_of_its_answer(db):
    answer(db, "m1", T0 + Q - 5)
    cost(db, T0 + Q + 30, 2.0)
    assert total(ms.count(T0, T0 + Q, db=db)) == pytest.approx(2.0)
    assert ms.count(T0 + Q, T0 + 2 * Q, db=db) == []


def test_the_rest_of_a_call_reported_later_joins_its_answer_and_a_call_with_no_answer_has_its_own_row(db):
    answer(db, "m1", T0 + 10)
    cost(db, T0 + 60, 2.0)
    cost(db, T0 + 180, 1.0)
    cost(db, T0 + 60, 0.5, model="claude-haiku-9", source="auxiliary")
    rows = ms.count(T0, T0 + Q, db=db)
    mine = [r for r in rows if not r["own"]]
    own = [r for r in rows if r["own"]]
    assert total(mine) == pytest.approx(3.0)
    assert [(r["model"], r["cost"], r["responses"], r["effort"]) for r in own] == [("claude-haiku-9", 0.5, 0, "")]


def test_an_answer_whose_chat_sent_no_telemetry_has_an_unknown_cost_and_still_its_tokens(db):
    answer(db, "m1", T0 + 10, output=50)
    (row,) = ms.count(T0, T0 + Q, db=db)
    assert row["cost"] is None and row["output"] == 50 and row["account"] == ""


def test_an_answer_carries_the_work_items_of_its_turn(db):
    answer(db, "m1", T0 + 10)
    answer(db, "m2", T0 + 20, sid="s-2")
    cost(db, T0 + 60, 1.0)
    with meter.connect(db) as c:
        c.execute("INSERT INTO prompts(session_id, at) VALUES ('s-1', ?)", (T0 + 1,))
        for tag in ("item-b", "item-a"):
            c.execute("INSERT INTO marks(session_id, at, place, tag) VALUES ('s-1', ?, 'prompt', ?)", (T0 + 1, tag))
    c.close()
    got = {r["session_id"]: r["items"] for r in ms.count(T0, T0 + Q, db=db)}
    assert json.loads(got["s-1"]) == ["item-a", "item-b"] and got["s-2"] == ""
    assert {r["items"] for r in ms.count(T0, T0 + Q, db=db, items=False)} == {""}


def test_the_work_items_are_the_same_with_and_without_the_tools(db):
    answer(db, "m1", T0 + 10)
    with meter.connect(db) as c:
        c.execute("INSERT INTO prompts(session_id, at) VALUES ('s-1', ?)", (T0 + 1,))
        # a call is written a little after the first line of the response that made it, and belongs to that response
        c.execute("INSERT INTO marks(session_id, at, place, tag, message_id) VALUES ('s-1', ?, 'call', 'item-a', 'm1')", (T0 + 12,))
        c.execute("INSERT INTO tools(tool_use_id, message_id, session_id, name, label) VALUES ('t1', 'm1', 's-1', 'Bash', 'ls')")
    c.close()
    (full,), (less,) = (meter.assignments("s-1", since=T0, until=T0 + Q, db=db, tools=t) for t in (True, False))
    assert full.pop("tools") == [["Bash", "ls"]] and less.pop("tools") == [] and full == less and full["items"] == ["item-a"]


def test_a_quarter_nobody_counted_is_named_and_never_reads_as_zero(db):
    answer(db, "m1", T0 + 10)
    answer(db, "m2", T0 + 2 * Q + 10)
    late = T0 + 30 * DAY
    got = ms.totals([T0, T0 + 3 * Q], db=db, now=late, fresh=False)
    assert got["rows"] == [] and got["until"] == T0      # nothing was counted at all
    ms.keep(T0 + Q, T0 + 3 * Q, db=db, now=late)
    got = ms.totals([T0, T0 + 3 * Q], db=db, now=late)
    assert got["uncounted"] == [T0] and total(got["rows"], "responses") == 1 and got["until"] == T0 + 3 * Q


def fill(db, n=40):
    for i in range(n):
        answer(db, f"m{i}", T0 + i * 200, output=10 + i, effort="high" if i % 3 else "low", sid=f"s-{i % 2}")
        cost(db, T0 + i * 200 + 60, 1.0 + i, sid=f"s-{i % 2}")


def test_the_kept_sums_are_the_ones_the_raw_data_gives_between_any_moments(db):
    fill(db)
    end = T0 + 9 * Q
    ms.keep(T0, end, db=db, now=T0 + 3 * DAY, at_once_s=2 * Q)
    raw = ms.count(T0, end, db=db)
    whole = ms.totals([T0, end], by=("session_id", "effort"), db=db, now=T0 + 3 * DAY)["rows"]
    assert total(whole) == pytest.approx(total(raw)) == pytest.approx(sum(1.0 + i for i in range(40)))
    for r in whole:
        mine = [x for x in raw if x["session_id"] == r["session_id"] and x["effort"] == r["effort"]]
        assert r["cost"] == pytest.approx(total(mine)) and r["output"] == total(mine, "output")
    parts = ms.totals([T0, T0 + 4 * Q + 7, end], db=db, now=T0 + 3 * DAY)["rows"]
    assert [r["since"] for r in parts] == [T0, T0 + 4 * Q]
    assert parts[0]["cost"] == pytest.approx(total([x for x in raw if x["slot"] < T0 + 4 * Q]))


def test_the_present_hour_is_counted_fresh_and_joins_the_kept_sums(db):
    fill(db)
    now = T0 + 40 * 200
    ms.keep(T0, T0 + 4 * Q, db=db, now=T0 + 6 * Q)
    got = ms.totals([T0, T0 + DAY], db=db, now=now)
    assert total(got["rows"], "responses") == 40 and got["uncounted"] == [] and got["until"] >= now
    kept = ms.totals([T0, T0 + DAY], db=db, now=now, fresh=False)
    assert kept["until"] == T0 + 4 * Q and total(kept["rows"], "responses") == 18
    assert ms.totals([T0, T0 + DAY], by=("items",), db=db, now=now)["until"] == T0 + 4 * Q


def test_when_the_counting_stopped_long_ago_the_answer_says_how_far_it_reaches(db):
    fill(db)
    ms.keep(T0, T0 + 4 * Q, db=db, now=T0 + 6 * Q)
    got = ms.totals([T0, T0 + DAY], db=db, now=T0 + 4 * Q + ms.FRESH_S + 60)
    assert got["until"] == T0 + 4 * Q and total(got["rows"], "responses") == 18


def test_an_unknown_cost_is_counted_apart_and_an_unknown_name_is_refused(db):
    answer(db, "m1", T0 + 10)
    answer(db, "m2", T0 + 20, sid="s-2")
    cost(db, T0 + 60, 2.0)
    (row,) = ms.totals([T0, T0 + Q], db=db, now=T0 + Q)["rows"]
    assert row["cost"] == pytest.approx(2.0) and row["unpriced"] == 1 and row["responses"] == 2
    with pytest.raises(ValueError):
        ms.totals([T0, T0 + Q], by=("slot; DROP TABLE slots",), db=db)


def test_a_quarter_is_counted_half_an_hour_after_it_ended_and_once_more_a_day_later(db):
    answer(db, "m1", T0 + 10)
    end = T0 + Q
    assert ms.missing(T0, end, db=db, now=end + ms.FIRST_AFTER_S - 1) == []
    assert ms.keep(T0, end, db=db, now=end + ms.FIRST_AFTER_S) == {"counted": 1, "left": 0}
    answer(db, "m2", T0 + 20)      # a transcript read late
    assert ms.missing(T0, end, db=db, now=end + DAY - 1) == []
    assert total(ms.totals([T0, end], db=db, now=end + DAY)["rows"], "responses") == 1
    assert ms.keep(T0, end, db=db, now=end + DAY) == {"counted": 1, "left": 0}
    assert total(ms.totals([T0, end], db=db, now=end + DAY)["rows"], "responses") == 2
    assert ms.missing(T0, end, db=db, now=T0 + 9 * DAY) == []


def test_only_the_quarters_that_are_due_are_counted(db):
    now = T0 + 2 * Q + ms.FIRST_AFTER_S
    assert ms.missing(T0, T0 + 9 * Q, db=db, now=now) == [T0, T0 + Q]
    ms.keep(T0, T0 + 9 * Q, db=db, now=now)
    assert ms.missing(T0, T0 + 9 * Q, db=db, now=now + Q) == [T0 + 2 * Q]


def test_a_new_way_of_counting_counts_again_and_the_old_sum_stands_until_then(db, monkeypatch):
    answer(db, "m1", T0 + 10)
    cost(db, T0 + 60, 2.0)
    now = T0 + 3 * DAY
    ms.keep(T0, T0 + Q, db=db, now=now)
    monkeypatch.setattr(ms, "VERSION", ms.VERSION + 1)
    got = ms.totals([T0, T0 + Q], db=db, now=now)
    assert got["older"] == [T0] and total(got["rows"]) == pytest.approx(2.0) and got["uncounted"] == []
    assert ms.keep(T0, T0 + Q, db=db, now=now) == {"counted": 1, "left": 0}
    assert ms.totals([T0, T0 + Q], db=db, now=now)["older"] == []


def test_a_new_way_of_counting_never_erases_a_cost_whose_telemetry_is_deleted(db, monkeypatch):
    answer(db, "m1", T0 + 10)
    cost(db, T0 + 60, 2.0)
    ms.keep(T0, T0 + Q, db=db, now=T0 + 3 * DAY)
    late = T0 + (meter.KEEP_DAYS + 1) * DAY
    meter.prune(db=db, now=late)
    monkeypatch.setattr(ms, "VERSION", ms.VERSION + 1)
    assert ms.keep(T0, T0 + Q, db=db, now=late) == {"counted": 0, "left": 0}
    got = ms.totals([T0, T0 + Q], db=db, now=late)
    assert total(got["rows"]) == pytest.approx(2.0) and got["older"] == [T0]
    assert ms.missing(T0 + Q, T0 + 2 * Q, db=db, now=late) == [T0 + Q]      # one that never had a sum is still counted


def test_a_run_that_is_out_of_time_keeps_the_newest_and_the_next_one_goes_on(db):
    for i in range(6):
        answer(db, f"m{i}", T0 + i * Q + 5)
    now = T0 + 5 * DAY
    assert ms.keep(T0, T0 + 6 * Q, db=db, now=now, at_once_s=2 * Q, seconds=0) == {"counted": 2, "left": 4}
    assert ms.totals([T0, T0 + 6 * Q], db=db, now=now)["uncounted"] == [T0, T0 + Q, T0 + 2 * Q, T0 + 3 * Q]
    assert ms.keep(T0, T0 + 6 * Q, db=db, now=now) == {"counted": 4, "left": 0}


def test_two_runs_of_quarters_that_are_due_never_count_what_lies_between(db, monkeypatch):
    now = T0 + 2 * DAY
    ms.keep(T0, now, db=db, now=now - DAY)
    asked = []
    monkeypatch.setattr(ms, "count", lambda since, until, **_kw: asked.append((since, until)) or [])
    ms.keep(now - DAY - 6 * Q, now - DAY + 2 * Q, db=db, now=now - DAY + 2 * Q + ms.FIRST_AFTER_S + Q)
    assert all(until - since <= 6 * Q for since, until in asked) and len(asked) >= 1


def test_the_command_counts_and_reads(db, monkeypatch, capsys):
    from claude_ops import cli
    monkeypatch.setattr(meter, "DB", db)
    at = ms.slot_of(ms.time.time()) - 8 * Q
    answer(db, "m1", at + 5)
    cost(db, at + 60, 2.0)
    assert cli.main(["meter", "keep", "--days", "0.2"]) in (0, None)
    assert json.loads(capsys.readouterr().out)["left"] == 0
    assert cli.main(["meter", "spent", "--days", "0.2", "--by", "model,effort"]) in (0, None)
    (row,) = json.loads(capsys.readouterr().out)["rows"]
    assert row["model"] == "claude-opus-9" and row["effort"] == "high" and row["cost"] == 2.0


def test_the_sums_hold_no_text_of_a_message(db):
    ms.keep(T0, T0 + Q, db=db, now=T0 + 3 * DAY)
    assert not re.search("text|prompt|content", ms.SCHEMA)


def test_a_run_with_a_time_limit_works_in_hours_so_a_long_gap_closes_bit_by_bit(db):
    answer(db, "m1", T0 + 10)
    now = T0 + 5 * 3600 + ms.FIRST_AFTER_S
    first = ms.keep(T0, T0 + 5 * 3600, db=db, now=now, seconds=0.0)
    assert first == {"counted": 4, "left": 16}
    assert ms.keep(T0, T0 + 5 * 3600, db=db, now=now) == {"counted": 16, "left": 0}
