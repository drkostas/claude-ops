"""meter_fit: how much of a plan limit each kind of token uses, worked out from your own readings.

A subscription's usage meter publishes no formula, so any fixed ratio between a cache read, a cache write and
an output token is an assumption. The meter's store already holds both sides of the answer: the percentage each
status line reported, and the tokens Claude Code's telemetry counted. This cuts the percentage at every point it
rose, adds up the tokens spent between two rises, and finds the non-negative weight of each kind that explains
those rises best.

Nothing is stored and nothing is tuned by hand: every call fits again from all the readings the store keeps.
Weights are in points (one point is 1% of the limit) per million tokens. A kind with no tokens has no weight
(unknown, not zero), and so does a store with too little to fit.

`weeks` is the check that the weights are worth using. Each week is scored by weights fitted only on what came
before it, beside the client's fixed ratios scaled on the same readings.
"""
from __future__ import annotations

import bisect
import collections
import datetime as dt
import itertools
import json

from . import meter

#: the kinds fitted. A cache write of the main conversation and one of any other request (a subagent, a helper)
#: are apart, because they can be kept for different lengths of time. Fresh input is not fitted: in an agent's
#: traffic it is too small to measure.
KINDS = ("cache_read", "cache_write_main", "cache_write_other", "output")
LIMIT = "seven_day"


def cut(readings, usage) -> list[dict]:
    """Stretches between rises of one account's limit.

    `readings` is (at, percent, resets_at) in time order, with the source that saw it as a fourth value when
    several sources report one limit (the status lines of several sessions). `usage` is (at, {kind: tokens}) in
    any order. A window is one value of resets_at.

    The limit can also be reset before its time, with the same reset time. A source never sees its own number go
    down otherwise, so a fall within one source is such a reset: what was cut before it stays, and a source that
    has not shown the reset yet is not listened to until it does. A reading lower than the highest one, from
    another source, is a status line that has not refreshed. A reading taken after its own reset time, or of a
    window older than the newest one seen, is passed over. A stretch begins at a rise, because only then is the
    percentage known exactly, and ends at the next one."""
    usage = sorted(usage, key=lambda u: u[0])
    times = [u[0] for u in usage]
    out, window, resets, sources, high, start = [], None, 0, {}, None, None
    for at, percent, resets_at, *source in readings:
        if at >= resets_at or (window is not None and resets_at < window):
            continue
        if resets_at != window:
            window, resets, sources, high, start = resets_at, 0, {}, None, None
        key = source[0] if source else None
        shown, last = sources.get(key, (resets, percent))
        if percent < last:
            if shown == resets:                     # the first to show a reset before its time
                resets, high, start = resets + 1, None, None
            shown = resets
        sources[key] = (shown, percent)
        if shown < resets:
            continue
        if high is None:
            high = percent
            continue
        if percent <= high:
            continue
        if start is not None:
            tokens = dict.fromkeys(KINDS + ("input",), 0.0)
            for _, spent in usage[bisect.bisect_right(times, start):bisect.bisect_right(times, at)]:
                for kind, n in spent.items():
                    tokens[kind] += n
            out.append({"start": start, "end": at, "points": percent - high, "tokens": tokens})
        high, start = percent, at
    return out


def _solve(a, b):
    """Gaussian elimination, or None when the columns cannot be told apart."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) <= 1e-12 * max(1.0, abs(a[col][col])):
            return None
        m[col], m[pivot] = m[pivot], m[col]
        for r in range(n):
            if r != col:
                f = m[r][col] / m[col][col]
                m[r] = [x - f * y for x, y in zip(m[r], m[col])]
    return [m[i][n] / m[i][i] for i in range(n)]


def _nnls(rows, y) -> list[float]:
    """Least squares with no weight below zero. There are at most four columns, so every subset is tried."""
    n = len(rows[0])
    a = [[sum(r[i] * r[j] for r in rows) for j in range(n)] for i in range(n)]
    b = [sum(r[i] * v for r, v in zip(rows, y)) for i in range(n)]
    best, weights = 0.0, [0.0] * n      # what no column at all scores, less the constant sum of y squared
    for size in range(1, n + 1):
        for cols in itertools.combinations(range(n), size):
            w = _solve([[a[i][j] for j in cols] for i in cols], [b[i] for i in cols])
            if w is None or min(w) < 0:
                continue
            error = -sum(w[k] * b[i] for k, i in enumerate(cols))   # the residual of a least squares solution
            if error < best:
                best, weights = error, [0.0] * n
                for k, i in enumerate(cols):
                    weights[i] = w[k]
    return weights


def fit(stretches) -> "dict | None":
    """{kind: points per million tokens}, with None for a kind never seen. None when there are fewer stretches
    than kinds to tell apart."""
    seen = [k for k in KINDS if any(s["tokens"][k] for s in stretches)]
    if not seen or len(stretches) <= len(seen):
        return None
    w = _nnls([[s["tokens"][k] / 1e6 for k in seen] for s in stretches], [s["points"] for s in stretches])
    return {k: (w[seen.index(k)] if k in seen else None) for k in KINDS}


def price(weights: dict, tokens: dict) -> "float | None":
    """The points these tokens use, or None when some of them are of a kind that has no weight."""
    if any(tokens.get(k) and weights.get(k) is None for k in KINDS):
        return None
    return sum(tokens.get(k, 0) / 1e6 * weights[k] for k in KINDS if tokens.get(k))


def fixed(tokens: dict) -> float:
    """The client's fixed ratios for the same tokens (`meter.weighted` with no model tier), in its own unit."""
    return meter.weighted("haiku", tokens.get("input", 0), tokens.get("output", 0), tokens.get("cache_read", 0),
                          tokens.get("cache_write_main", 0) + tokens.get("cache_write_other", 0))


def _week(at: float) -> str:
    year, week, _ = dt.datetime.fromtimestamp(at, dt.timezone.utc).isocalendar()
    return f"{year}-W{week:02d}"


def _miss(predicted, stretches) -> float:
    """The mean distance between predicted and real points, as a share of the real ones."""
    return sum(abs(p - s["points"]) / s["points"] for p, s in zip(predicted, stretches)) / len(stretches)


def weeks(stretches) -> list[dict]:
    """Each week scored by what was fitted on the weeks before it: the mean miss as a share of the points, for
    the fitted weights and for the fixed ratios with one scale. A week with nothing to fit on is left out."""
    out = []
    for week in sorted({_week(s["end"]) for s in stretches}):
        before = [s for s in stretches if _week(s["end"]) < week]
        these = [s for s in stretches if _week(s["end"]) == week]
        weights = fit(before)
        priced = None if weights is None else [price(weights, s["tokens"]) for s in these]
        units = [fixed(s["tokens"]) for s in before]
        square = sum(u * u for u in units)
        if priced is None or None in priced or not square:
            continue
        scale = sum(u * s["points"] for u, s in zip(units, before)) / square

        out.append({"week": week, "stretches": len(these), "fitted": _miss(priced, these),
                    "fixed": _miss([scale * fixed(s["tokens"]) for s in these], these)})
    return out


def from_store(conn, *, limit: str = LIMIT) -> list[dict]:
    """The stretches of every limit window in the meter's store.

    A window is one reset time. A status line goes on showing the percentage of the account it last heard from,
    so right after a login switch a few readings arrive under the other account. The window therefore belongs to
    the account most of its readings came from, and its tokens are that account's. (Two accounts that reset at
    the very same second cannot be told apart.) A reading from a session that never sent telemetry is not used."""
    usage, sessions = {}, {}
    for minute, session, account, kind, source, value in conn.execute(
            "SELECT minute, session_id, account, kind, query_source, value FROM telemetry "
            "WHERE metric = 'claude_code.token.usage' ORDER BY minute"):
        name = {"cacheRead": "cache_read", "output": "output", "input": "input",
                "cacheCreation": "cache_write_main" if source == "main" else "cache_write_other"}.get(kind)
        if name:
            usage.setdefault(account, []).append((minute * 60.0, {name: value}))
            seen = sessions.setdefault(session, ([], []))
            seen[0].append(minute * 60.0)
            seen[1].append(account)
    windows = {}
    for session, at, limits in conn.execute("SELECT session_id, at, limits FROM statusline "
                                            "WHERE limits IS NOT NULL ORDER BY at"):
        w = json.loads(limits).get(limit)
        times, accounts = sessions.get(session, ([], []))
        i = bisect.bisect_right(times, at) - 1
        if w and w.get("resets_at") is not None and i >= 0:
            readings, votes = windows.setdefault(w["resets_at"], ([], collections.Counter()))
            readings.append((at, w["percent"], w["resets_at"], session))
            votes[accounts[i]] += 1
    out = []
    for readings, votes in windows.values():
        out += cut(readings, usage[votes.most_common(1)[0][0]])
    return sorted(out, key=lambda s: s["end"])


def report(*, db=None, limit: str = LIMIT) -> dict:
    """The weights fitted on everything the store keeps, and how each week held up. `weights` is None while
    there is not yet enough to fit."""
    conn = meter.connect(db)
    try:
        stretches = from_store(conn, limit=limit)
    finally:
        conn.close()
    return {"limit": limit, "stretches": len(stretches), "points": sum(s["points"] for s in stretches),
            "weights": fit(stretches), "weeks": weeks(stretches)}
