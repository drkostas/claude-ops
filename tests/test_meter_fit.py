"""The weights are recovered from readings made with known weights, and each kind of broken reading is handled."""
import json
import random

from claude_ops import meter, meter_fit

DAY = 86400.0
T0 = 1_800_000_000.0                                    # an invented start
TRUE = {"cache_read": 0.004, "cache_write_main": 0.2, "cache_write_other": 0.15, "output": 1.5}


def stretches(weights=TRUE, n=200, seed=1, days=28, kinds=meter_fit.KINDS):
    rnd = random.Random(seed)
    scale = {"cache_read": 300e6, "cache_write_main": 4e6, "cache_write_other": 1e6, "output": 0.6e6}
    out = []
    for i in range(n):
        tokens = dict.fromkeys(meter_fit.KINDS + ("input",), 0.0)
        for k in kinds:
            tokens[k] = rnd.random() * scale[k]
        end = T0 + days * DAY * i / n
        out.append({"start": end - 60, "end": end, "points": meter_fit.price(weights, tokens), "tokens": tokens})
    return out


def test_known_weights_are_recovered():
    got = meter_fit.fit(stretches())
    for kind, weight in TRUE.items():
        assert abs(got[kind] - weight) < 1e-6 * max(1, weight), kind


def test_a_kind_never_seen_has_no_weight_and_cannot_be_priced():
    got = meter_fit.fit(stretches(kinds=("cache_read", "output")))
    assert got["cache_write_main"] is None and got["output"] > 0
    assert meter_fit.price(got, {"cache_write_main": 10}) is None
    assert meter_fit.price(got, {"output": 1e6}) == got["output"]


def test_too_little_to_fit_is_unknown():
    assert meter_fit.fit([]) is None
    assert meter_fit.fit(stretches(n=4)) is None


def test_no_weight_goes_below_zero():
    rows = stretches()
    for s in rows:                                      # points that fall as cache writes rise
        s["points"] = max(0.1, s["tokens"]["output"] / 1e6 * 5 - s["tokens"]["cache_write_main"] / 1e6 * 0.3)
    assert min(w for w in meter_fit.fit(rows).values() if w is not None) >= 0


def test_each_week_is_scored_by_the_weeks_before_it():
    got = meter_fit.weeks(stretches())
    assert len(got) >= 3 and all(w["fitted"] < 1e-6 < w["fixed"] for w in got)


def test_the_comparison_can_go_the_other_way():
    # points made by the fixed ratios themselves, which the fit's four kinds cannot follow once fresh input matters
    rows = stretches()
    rnd = random.Random(7)
    for s in rows:
        s["tokens"]["input"] = rnd.random() * 20e6
        s["points"] = meter_fit.fixed(s["tokens"]) / 1e8
    assert all(w["fixed"] < w["fitted"] for w in meter_fit.weeks(rows))


def usage(*minutes):
    return [(T0 + m * 60, {"output": 1000.0}) for m in minutes]


def points(cut):
    return [(round((s["start"] - T0) / 60), round((s["end"] - T0) / 60), s["points"]) for s in cut]


def readings(rows, resets_at=T0 + 7 * DAY):
    return [(T0 + m * 60, p, resets_at) + tuple(source) for m, p, *source in rows]


def test_a_stretch_runs_from_one_rise_to_the_next():
    got = meter_fit.cut(readings([(0, 10), (5, 11), (9, 11), (20, 13)]), usage(3, 5, 6, 20, 21))
    assert points(got) == [(5, 20, 2)]
    assert got[0]["tokens"]["output"] == 2000.0          # minutes 6 and 20, not 5


def test_a_stale_source_does_not_make_a_rise():
    got = meter_fit.cut(readings([(0, 10, "a"), (0, 4, "idle"), (5, 11, "a"), (6, 4, "idle"), (7, 12, "a")]), usage())
    assert points(got) == [(5, 7, 1)]


def test_a_reset_before_its_time_starts_again_and_ignores_who_has_not_seen_it():
    rows = [(0, 89, "a"), (1, 89, "b"), (2, 90, "a"), (3, 91, "a"),
            (10, 0, "a"), (11, 91, "b"), (12, 1, "a"), (13, 91, "b"), (14, 2, "a"), (15, 1, "b"), (16, 3, "b")]
    assert points(meter_fit.cut(readings(rows), usage())) == [(2, 3, 1), (12, 14, 1), (14, 16, 1)]


def test_one_source_that_falls_is_a_reset():
    got = meter_fit.cut(readings([(0, 50), (1, 51), (2, 52), (3, 0), (4, 1), (5, 2)]), usage())
    assert points(got) == [(1, 2, 1), (4, 5, 1)]


def test_a_reading_after_its_own_reset_time_is_passed_over():
    got = meter_fit.cut(readings([(0, 1), (1, 2), (2, 3), (200, 4)], resets_at=T0 + 100 * 60), usage())
    assert points(got) == [(1, 2, 1)]


def store(tmp_path, statusline, telemetry):
    db = tmp_path / "meter.sqlite3"
    conn = meter.connect(db)
    for session, minute, percent, resets_at in statusline:
        conn.execute("INSERT INTO statusline(session_id, at, limits) VALUES (?, ?, ?)",
                     (session, T0 + minute * 60 + 1, json.dumps({"seven_day": {"percent": percent, "resets_at": resets_at}})))
    for session, minute, account, kind, source, value in telemetry:
        conn.execute("INSERT INTO telemetry(minute, session_id, account, metric, kind, query_source, value) "
                     "VALUES (?, ?, ?, 'claude_code.token.usage', ?, ?, ?)",
                     (int(T0 // 60) + minute, session, account, kind, source, value))
    conn.commit()
    return db, conn


def test_the_store_gives_a_window_to_the_account_most_of_it_came_from(tmp_path):
    first, second = T0 + 7 * DAY, T0 + 5 * DAY
    telemetry = [("s", 0, "one", "output", "main", 5), ("s", 2, "one", "cacheCreation", "main", 7),
                 ("s", 3, "one", "cacheCreation", "subagent", 9), ("t", 0, "two", "output", "main", 1000)]
    status = [("s", 0, 10, first), ("s", 1, 11, first), ("s", 4, 12, first), ("t", 5, 12, first),
              ("t", 0, 40, second), ("never-sent-telemetry", 1, 99, second)]
    _, conn = store(tmp_path, status, telemetry)
    got = meter_fit.from_store(conn)
    conn.close()
    assert len(got) == 1 and got[0]["points"] == 1
    assert got[0]["tokens"]["cache_write_main"] == 7 and got[0]["tokens"]["cache_write_other"] == 9
    assert got[0]["tokens"]["output"] == 0               # the other account's 1000 are not in it


def test_an_empty_store_says_unknown(tmp_path):
    db, conn = store(tmp_path, [], [])
    conn.close()
    assert meter_fit.report(db=db) == {"limit": "seven_day", "stretches": 0, "points": 0, "weights": None, "weeks": []}
