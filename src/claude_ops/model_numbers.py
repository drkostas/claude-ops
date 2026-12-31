"""model_numbers: numbers about the Claude models that no price page has, each kept with where it came from.

What a dollar of a model takes from a subscription limit, or how much more a model writes at a higher effort level, is measured
or read somewhere, and a number without its origin is soon taken for a fact. This keeps such numbers in the same file as the
prices (`model_prices`), and refuses one that does not say how it is known.

    from claude_ops import model_numbers
    kept = model_numbers.keep({"limit/opus": {
        "value": 61.7, "low": 60.7, "high": 62.6, "unit": "list-price dollars for one point of the weekly limit",
        "how": "measured", "by": "us", "on": "our own use, 21 to 28 December", "cases": 146, "source": "fit.py"}})
    kept.left                                    # the numbers that are outside the range they had before
    model_numbers.value("limit/opus")            # 61.7

    claude-ops model-prices --keep FILE          # the same from a file, "-" reads what is piped in
    claude-ops model-prices --efforts            # read Claude Code's own page about effort levels, and say what changed

- `how` is one of measured, published and calculated. Every number names who found it (`by`), on what (`on`), its `source` and
  its `unit`. A measured one also has its range (`low` and `high`) and the number of `cases`, or a word such as "not said".
- `opened` says whether you read the source yourself, and `own_tool` whether its author sells or shows a tool with that number.
- A row whose `value` is None says that this time nothing could be told. The last good number stays with its own date, and
  `last_try` says why.
- A new value outside the old range is kept all the same and named in `left`, because the old range or the world was wrong.
  A value in another unit is a new number, so nothing is compared.
"""
from __future__ import annotations

import datetime as dt
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from claude_ops import model_prices as prices

HOW = ("measured", "published", "calculated")
WORDS = ("unit", "by", "on", "source")
FIELDS = {"value", "low", "high", "how", "cases", "from", "to", "opened", "own_tool", "note", "why", *WORDS}
#: earlier values kept for each number, a year of daily readings
MOST_BEFORE = 366

EFFORT_PAGE = "https://code.claude.com/docs/en/model-config.md"
_DEFAULTS = re.compile(r"\bmodel'?s default effort\b", re.I)
_DEFAULT = re.compile(r"\s*[*-] `(\w+)`: (.+)")


class NotANumber(ValueError):
    """A row that does not say how its number is known, or says something impossible."""


@dataclass
class Kept:
    """What `keep` did. `left` has {"name", "value", "low", "high", "at"} with the range the number had before and its day."""
    names: list[str] = field(default_factory=list)
    left: list[dict] = field(default_factory=list)
    nothing: list[str] = field(default_factory=list)


def _real(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _checked(name: str, row: dict) -> dict:
    def no(why: str):
        raise NotANumber(f"{name}: {why}")
    strange = sorted(set(row) - FIELDS)
    if strange:
        no(f"unknown field {', '.join(strange)}")
    if "value" not in row:
        no("it has no value. Write None, with `why`, when nothing could be told")
    if row["value"] is None:
        return row if str(row.get("why") or "").strip() else no("a value of None needs `why`")
    if not _real(row["value"]):
        no("the value is not a number")
    if row.get("how") not in HOW:
        no(f"`how` is one of {', '.join(HOW)}")
    missing = [w for w in WORDS if not str(row.get(w) or "").strip()]
    if missing:
        no(f"it does not say its {', '.join(missing)}")
    low, high = row.get("low"), row.get("high")
    if (low is None) != (high is None):
        no("a range has `low` and `high`")
    if low is not None and not (_real(low) and _real(high) and low <= row["value"] <= high):
        no("the value is not between `low` and `high`")
    if row["how"] == "measured" and (low is None or not row.get("cases")):
        no("a measured number has a range and the number of cases")
    return row


def keep(rows: dict[str, dict], file: "Path | str | None" = None, *, now: "dt.datetime | None" = None) -> Kept:
    """Put these numbers into the table, all of them or none. Raises NotANumber, or model_prices.NoTable without a table."""
    for name, row in rows.items():
        _checked(name, row)
    file = Path(file or prices.path())
    stamp = (now or dt.datetime.now().astimezone()).isoformat(timespec="seconds")
    prices.load(file)               # no table, nothing to lock
    with prices.changing(file):
        return _keep(rows, file, prices.load(file), stamp)


def _keep(rows: dict[str, dict], file: Path, table: dict, stamp: str) -> Kept:
    numbers, out = dict(table.get("numbers", {})), Kept()
    for name, row in rows.items():
        was = numbers.get(name)
        if row["value"] is None:
            out.nothing.append(name)
            numbers[name] = {**(was or {"value": None}), "last_try": {"at": stamp, "why": row["why"]}}
            continue
        before = list((was or {}).get("before", []))
        if was and was["value"] is not None:
            same = was["unit"] == row["unit"]
            before.append({k: was[k] for k in ("at", "value", "low", "high", *(() if same else ("unit",))) if k in was})
            if same and was.get("low") is not None and not was["low"] <= row["value"] <= was["high"]:
                out.left.append({"name": name, "value": row["value"], "low": was["low"], "high": was["high"], "at": was["at"]})
        numbers[name] = {**row, "at": stamp, "before": before[-MOST_BEFORE:]}
        out.names.append(name)
    prices._write(file, {**table, "numbers": numbers})
    return out


def get(name: str, table: "dict | None" = None) -> dict:
    """The whole row of a number. LookupError when the table has none, or never had a good one."""
    row = (table or prices.load()).get("numbers", {}).get(name)
    if not row or row["value"] is None:
        raise LookupError(f"the table has no number {name!r}")
    return row


def value(name: str, table: "dict | None" = None) -> float:
    return get(name, table)["value"]


# ------------------------------------------------------------------------------ the effort levels Claude Code offers
def parse_efforts(text: str) -> dict:
    """{"levels": {models as the page words them: [levels]}, "defaults": {level: models}} of Claude Code's page."""
    levels = {}
    for heads, rows in prices._tables(text):
        if [h.lower() for h in heads] == ["model", "levels"]:
            for row in rows:
                found = re.findall(r"`(\w+)`", row[1]) if len(row) == 2 else []
                if not found or not row[0]:
                    raise prices.PageChanged(f"a row of the effort table is not understood: {row}")
                levels[row[0]] = found
    defaults, inside = {}, False
    for line in text.splitlines():
        if inside and line.strip():
            hit = _DEFAULT.fullmatch(line.rstrip())
            if not hit:
                break
            defaults[hit[1]] = prices._LINK.sub(r"\1", hit[2])
        inside = inside or bool(_DEFAULTS.search(line) and line.rstrip().endswith(":"))
    if not levels or not defaults:
        raise prices.PageChanged("it has no " + " and no ".join(
            w for w, got in (("table of effort levels", levels), ("list of default levels", defaults)) if not got))
    return {"levels": levels, "defaults": defaults}


def update_efforts(file: "Path | str | None" = None, *, get: Callable[[], str] = lambda: prices.fetch(EFFORT_PAGE),
                   now: "dt.datetime | None" = None) -> tuple[bool, list[str]]:
    """Read the page and keep what it says about effort. (whether that worked, sentences on what changed or what went wrong)."""
    file = Path(file or prices.path())
    stamp = (now or dt.datetime.now().astimezone()).isoformat(timespec="seconds")
    prices.load(file)
    new, why = None, ""
    try:
        new = parse_efforts(get())
    except Exception as e:          # noqa: BLE001 - whatever stops the reading, what was known stays and says so
        why = f"the page about effort levels {'looks different' if isinstance(e, prices.PageChanged) else 'could not be read'}: {e}"
    with prices.changing(file):
        table = prices.load(file)
        old = table.get("efforts") or {}
        if new is None:
            prices._write(file, {**table, "efforts": {**old, "last_try": {"at": stamp, "ok": False, "why": why}}})
            return False, [why[0].upper() + why[1:]]
        words = _differ(old, new) if "levels" in old else []
        changes = old.get("changes", []) + [{"at": stamp, "words": w} for w in words]
        prices._write(file, {**table, "efforts": {**new, "source": EFFORT_PAGE, "read_at": stamp, "changes": changes,
                                                  "last_try": {"at": stamp, "ok": True}}})
    return True, words


def _differ(old: dict, new: dict) -> list[str]:
    out = []
    for part, head in (("levels", "Effort levels in Claude Code for {}"), ("defaults", "Models that start at effort {}")):
        for key in dict.fromkeys([*old[part], *new[part]]):
            a, b = (", ".join(x) if isinstance(x, list) else x for x in (old[part].get(key), new[part].get(key)))
            if a != b:
                out.append(f"{head.format(key)}: {a or 'not on the page'} before, {b or 'not on the page'} now.")
    return out


# ------------------------------------------------------------------------------ in words
def _num(x: float) -> str:
    return f"{x:,.4g}" if abs(x) < 1000 else f"{x:,.0f}"


def show(table: dict) -> list[str]:
    """The numbers and the effort levels as lines for a terminal, nothing when the table has none."""
    out = []
    for name, r in sorted(table.get("numbers", {}).items()):
        if r["value"] is None:
            out.append(f"{name}: not known. {r['last_try']['why']}")
            continue
        span = f" ({_num(r['low'])} to {_num(r['high'])})" if r.get("low") is not None else ""
        cases = f", {r['cases']} cases" if r.get("cases") else ""
        out.append(f"{name}: {_num(r['value'])}{span} {r['unit']}. {r['how'].capitalize()} by {r['by']} on {r['on']}{cases}. "
                   f"Source {r['source']}, kept {r['at'][:10]}." + (" Its author has a tool with this number." if r.get("own_tool") else "")
                   + ("" if r.get("opened", True) else " We did not open the source ourselves."))
        if r.get("last_try"):
            out.append(f"    {r['last_try']['at'][:10]} brought no new number. {r['last_try']['why']}")
    e = table.get("efforts") or {}
    if "levels" in e:
        out += [f"Effort levels of {m}: {', '.join(v)}" for m, v in e["levels"].items()]
        out += [f"Effort {level} is where these start in Claude Code: {models}" for level, models in e["defaults"].items()]
        out.append(f"Effort levels are published, read {e['read_at'][:10]} from {e['source']}")
    if (e.get("last_try") or {}).get("ok") is False:
        out.append(f"The last try to read the effort levels, {e['last_try']['at'][:10]}, brought nothing. {e['last_try']['why']}")
    return out
