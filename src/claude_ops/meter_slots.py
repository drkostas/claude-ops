"""meter_slots: what every quarter of an hour cost, by chat, account, model, effort level and work item, kept so that a
week or a month is read in a moment.

`meter.assignments` says what each response was for, and Claude Code's telemetry says what each chat's calls cost. Adding
both up over days takes minutes, and a time that has passed no longer changes. So the sums of each quarter of an hour
are kept beside the raw rows, in the same store, and can be made again from them with one call (`keep`). A page or a
report adds up quarters, which also fits any time zone and any hour at which a limit starts again.

  keep     count the quarters of a window and store them, each with the time it was made and this module's VERSION
  totals   add the stored quarters up between any moments, by any of the names above. The youngest time, which is not
           stored yet, is counted fresh. A quarter that nobody counted is named, and never taken for zero
  count    the rows of a window straight from the raw data

Telemetry older than `meter.KEEP_DAYS` is deleted, so an older quarter cannot be counted again with its cost. One that has a
sum keeps it for good, also when the way of counting changes, and `totals` names it under `older`.

A quarter is counted twice. The first time is half an hour after it ended, when its transcripts and its telemetry have
been read. The second is a day later, since a chat can still name the work item of a long turn, and that count is final.

The cost of a call is telemetry's, in dollars at list price. Telemetry reports the sum of a chat's calls about once a
minute, so each report is shared by the responses written since the report before it, by their weighted figure. A
report with no response behind it is a call Claude Code made for itself, such as a title. It has a row of its own with
`own` set and no effort level. A response whose chat sent no telemetry has the cost None, which is unknown and not zero.
"""
from __future__ import annotations

import bisect
import json
import re
import sqlite3
import time
from pathlib import Path

from . import meter

SLOT_S = 900
#: raised when the way of counting changes. `keep` then counts each quarter again whose telemetry still exists
VERSION = 1
FINAL_AFTER_S = 86400.0
FIRST_AFTER_S = 1800.0
#: how much of the youngest time `totals` counts from the raw data. More than this means that `keep` does not run
FRESH_S = 21600.0
#: how long after its last call a chat's telemetry can still arrive, and how far back a late report looks for its response
LATE_S = 900.0
COST = "claude_code.cost.usage"

SCHEMA = """
CREATE TABLE IF NOT EXISTS slots(
  slot INTEGER NOT NULL, session_id TEXT NOT NULL, account TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL,
  items TEXT NOT NULL, own INTEGER NOT NULL, responses INTEGER NOT NULL, cost REAL, input INTEGER NOT NULL,
  output INTEGER NOT NULL, cache_read INTEGER NOT NULL, cache_write INTEGER NOT NULL,
  PRIMARY KEY(slot, session_id, account, model, effort, items, own)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS slots_made(slot INTEGER PRIMARY KEY, at REAL NOT NULL, version INTEGER NOT NULL);
"""
KEY = ("slot", "session_id", "account", "model", "effort", "items", "own")
SUMS = ("responses", "cost", *meter.COUNTS)


def slot_of(at: float) -> int:
    """The start of the quarter of an hour that holds a moment, in unix seconds."""
    return int(at // SLOT_S) * SLOT_S


def model_name(model: "str | None") -> str:
    """A model's name without the size of its context window (`[1m]`), which telemetry gives and transcripts do not."""
    return re.sub(r"\[[^\]]*\]$", "", model or "")


def _connect(db: "Path | str | None") -> sqlite3.Connection:
    conn = meter.connect(db, timeout=30)
    conn.executescript(SCHEMA)
    return conn


def _reports(conn: sqlite3.Connection, since: float, until: float) -> dict[tuple[str, str], list[tuple[int, str, float]]]:
    """Each chat and model's cost reports in a window, oldest first, as (minute, account, dollars)."""
    out: dict = {}
    for sid, model, minute, account, value in conn.execute(
            "SELECT session_id, model, minute, account, sum(value) FROM telemetry WHERE metric = ? AND minute >= ? AND minute < ? "
            "GROUP BY session_id, model, minute, account ORDER BY minute", (COST, int(since // 60), int(-(-until // 60)))):
        out.setdefault((sid, model_name(model)), []).append((minute, account, value))
    return out


def _priced(answers: list[dict], reports: list[tuple[int, str, float]]) -> list[tuple[int, str, float]]:
    """Share each report among the answers written since the one before it, and return the reports no answer stands
    behind. `answers` are one chat's on one model, oldest first, and each gets `cost` and `account`."""
    left = []
    ats = [a["at"] for a in answers]
    done = 0
    for minute, account, value in reports:
        end = bisect.bisect_left(ats, (minute + 1) * 60.0)
        part = answers[done:end]
        if not part and end and minute * 60.0 - ats[end - 1] <= LATE_S:
            part = answers[end - 1:end]    # the rest of a call that was reported in two parts
        if not part:
            left.append((minute, account, value))
            continue
        done = max(done, end)
        weights = [meter.weighted(a["model"], *(a[k] for k in meter.COUNTS)) for a in part]
        whole = sum(weights)
        for a, w in zip(part, weights):
            a["cost"] = (a["cost"] or 0.0) + value * (w / whole if whole else 1 / len(part))
            a["account"] = account or a["account"]
    return left


def count(since: float, until: float, *, db: "Path | str | None" = None, items: bool = True, key=None) -> list[dict]:
    """One row for each quarter of an hour, chat, account, model, effort level and set of work items in a window, from
    the raw data. `items` False leaves the work items out, which is many times faster. `key` is `meter.assignments`'."""
    conn = _connect(db)
    try:
        # a report covers the responses since the one before it, so both are read from a little outside the window
        wide = (since - LATE_S, until + LATE_S)
        reports = _reports(conn, *wide)
        names = ("message_id", "session_id", "at", "model", "effort", *meter.COUNTS)
        found: dict[tuple[str, str], list[dict]] = {}
        for r in conn.execute(f"SELECT {', '.join(names)} FROM responses WHERE at >= ? AND at < ? ORDER BY at", wide):  # noqa: S608 - fixed names
            a = {**dict(zip(names, r)), "cost": None, "account": "", "items": ()}
            found.setdefault((a["session_id"] or "", model_name(a["model"])), []).append(a)
    finally:
        conn.close()
    out: dict[tuple, dict] = {}

    def add(at: float, sid: str, account: str, model: str, effort: str, named, own: int, responses: int, cost, counts) -> None:
        if not since <= at < until:
            return
        k = (slot_of(at), sid, account, model, effort, json.dumps(sorted(named)) if named else "", own)
        row = out.setdefault(k, {**dict(zip(KEY, k)), **dict.fromkeys(SUMS, 0), "cost": None})
        row["responses"] += responses
        if cost is not None:
            row["cost"] = (row["cost"] or 0.0) + cost
        for name, n in zip(meter.COUNTS, counts):
            row[name] += n

    if items:
        named: dict[str, tuple] = {}
        for sid in {sid for (sid, _model), answers in found.items() if sid and any(since <= a["at"] < until for a in answers)}:
            for r in meter.assignments(sid, since=since, until=until, key=key, db=db, tools=False):
                named[r["message_id"]] = tuple(r["items"])
        for answers in found.values():
            for a in answers:
                a["items"] = named.get(a["message_id"], ())
    for (sid, model), given in reports.items():
        for minute, account, value in _priced(found.get((sid, model), []), given):
            add(minute * 60.0, sid, account, model, "", (), 1, 0, value, (0,) * len(meter.COUNTS))
    for (sid, model), answers in found.items():
        for a in answers:
            add(a["at"], sid, a["account"], model, a["effort"] or "", a["items"], 0, 1, a["cost"], [a[k] for k in meter.COUNTS])
    return sorted(out.values(), key=lambda r: tuple(r[k] for k in KEY))


def missing(since: float, until: float, *, db: "Path | str | None" = None, now: "float | None" = None) -> list[int]:
    """The quarters of a window that `keep` has to count now: ended half an hour ago and never counted (or counted by
    another version), or ended a day ago and not counted since. A quarter that has a sum and whose telemetry is deleted
    is never named, because counting it again would lose its cost."""
    now = time.time() if now is None else now
    conn = _connect(db)
    try:
        made = {s: (at, v) for s, at, v in conn.execute(
            "SELECT slot, at, version FROM slots_made WHERE slot >= ? AND slot < ?", (slot_of(since), until))}
    finally:
        conn.close()
    out = []
    for s in range(slot_of(since), int(min(until, now - FIRST_AFTER_S - SLOT_S + 1)), SLOT_S):
        at, version = made.get(s, (0.0, None))
        if version is not None and s < now - meter.KEEP_DAYS * 86400 + LATE_S:
            continue
        final = s + SLOT_S + FINAL_AFTER_S
        if version != VERSION or at < final <= now:
            out.append(s)
    return out


def keep(since: float, until: float, *, db: "Path | str | None" = None, now: "float | None" = None, key=None,
         at_once_s: "float | None" = None, seconds: "float | None" = None) -> dict:
    """Count what `missing` names in a window and store it, newest first, in pieces of at most `at_once_s` (a day, or an hour
    when `seconds` is given), so a reader sees each piece as it is done and an interrupted run goes on where it stopped.
    `seconds` stops after the piece in which that much time has passed. Gives how many quarters were counted and how many are left."""
    now = time.time() if now is None else now
    began = time.monotonic()
    at_once_s = at_once_s or (3600.0 if seconds is not None else 86400.0)
    todo = missing(since, until, db=db, now=now)
    done = 0
    while todo and (seconds is None or not done or time.monotonic() - began < seconds):
        end = todo[-1] + SLOT_S
        first = len(todo) - 1      # one piece is a run of quarters without a gap, so nothing between two runs is counted
        while first and todo[first - 1] == todo[first] - SLOT_S and end - todo[first - 1] <= at_once_s:
            first -= 1
        piece = todo[first:]
        start = piece[0]
        rows = count(start, end, db=db, key=key)
        wanted = set(piece)
        conn = _connect(db)
        try:
            with conn:
                conn.executemany("DELETE FROM slots WHERE slot = ?", [(s,) for s in piece])
                conn.executemany(f"INSERT INTO slots({', '.join(KEY + SUMS)}) VALUES ({', '.join('?' * len(KEY + SUMS))})",  # noqa: S608 - fixed names
                                 [tuple(r[k] for k in KEY + SUMS) for r in rows if r["slot"] in wanted])
                conn.executemany("INSERT OR REPLACE INTO slots_made(slot, at, version) VALUES (?, ?, ?)",
                                 [(s, now, VERSION) for s in piece])
        finally:
            conn.close()
        done += len(piece)
        todo = todo[:-len(piece)]
    return {"counted": done, "left": len(todo)}


def totals(cuts, *, by=("model",), fresh: "bool | None" = None, db: "Path | str | None" = None, now: "float | None" = None) -> dict:
    """What was spent between moments. `cuts` are the moments, oldest first, such as the midnights of a week and the
    hours at which something changed, each taken back to the start of its quarter. Each row of `rows` gives `since`
    (the cut it begins at), the columns of `by` (some of `session_id`, `account`, `model`, `effort`, `items`, `own`)
    and the sums, with `unpriced`, the responses whose cost is unknown.

    The time since the last stored quarter is counted from the raw data, up to FRESH_S back, so the answer holds the
    present hour too. That is left out when `fresh` is False, and by default when `by` names the work items, whose
    count is slow. `until` says how far the answer reaches, `uncounted` names the quarters before it with no sum, and
    `older` those whose sum was made by an earlier way of counting."""
    now = time.time() if now is None else now
    by = tuple(by)
    if not set(by) <= set(KEY[1:]):
        raise ValueError(f"by takes {', '.join(KEY[1:])}")
    fresh = "items" not in by if fresh is None else fresh
    starts = sorted({slot_of(c) for c in cuts})
    if len(starts) < 2:
        return {"rows": [], "until": starts[0] if starts else None, "uncounted": [], "older": []}
    first, end = starts[0], min(starts[-1], int(now) + 1)
    conn = _connect(db)
    try:
        made = dict(conn.execute("SELECT slot, version FROM slots_made WHERE slot >= ? AND slot < ?", (first, end)))
        conn.execute("CREATE TEMP TABLE cuts(since INTEGER PRIMARY KEY, until INTEGER NOT NULL)")
        conn.executemany("INSERT INTO cuts VALUES (?, ?)", list(zip(starts, starts[1:])))
        names = "".join(f"s.{k}, " for k in by)
        got = conn.execute(
            f"SELECT c.since, {names}sum(s.responses), sum(s.cost), {', '.join(f'sum(s.{k})' for k in meter.COUNTS)}, "  # noqa: S608 - fixed names
            "sum(CASE WHEN s.cost IS NULL THEN s.responses ELSE 0 END) FROM cuts c JOIN slots s ON s.slot >= c.since AND s.slot < c.until "
            f"GROUP BY c.since{''.join(f', s.{k}' for k in by)}").fetchall()
    finally:
        conn.close()
    fields = ("since", *by, *SUMS, "unpriced")
    rows = {r[:1 + len(by)]: dict(zip(fields, r)) for r in got}
    until = max(made, default=first - SLOT_S) + SLOT_S
    if fresh and until < end and end - until <= FRESH_S:
        for r in count(until, end, db=db, items=False):
            k = (starts[bisect.bisect_right(starts, r["slot"]) - 1], *(r[name] for name in by))
            row = rows.setdefault(k, {**dict(zip(fields, k)), **dict.fromkeys(SUMS, 0), "cost": None, "unpriced": 0})
            for name in ("responses", *meter.COUNTS):
                row[name] += r[name]
            if r["cost"] is None:
                row["unpriced"] += r["responses"]
            else:
                row["cost"] = (row["cost"] or 0.0) + r["cost"]
        until = end
    return {"rows": sorted(rows.values(), key=lambda r: tuple(r[k] for k in fields[:1 + len(by)])), "until": until,
            "uncounted": [s for s in range(first, slot_of(until), SLOT_S) if s not in made and not (fresh and s >= max(made, default=first))],
            "older": sorted(s for s, version in made.items() if version != VERSION)}
