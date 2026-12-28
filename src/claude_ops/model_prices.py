"""model_prices: what every Claude model costs, read from Anthropic's price page and kept as one table.

Prices written into a script go stale without anybody noticing, and two scripts soon disagree. This reads the public price
page (no key, no account), keeps the numbers in one file with the day they were read, and says when one of them changed.

    claude-ops model-prices --update      # read the page now. Once a day is enough
    claude-ops model-prices               # the table, how old it is and what changed (--json for the file itself)

    from claude_ops import model_prices
    model_prices.cost("claude-opus-5-6", input=1200, read=90_000, write_1h=3000, output=800)   # dollars
    model_prices.rates("claude-opus-5-6").output                                                # dollars per million

- Five prices for each model, in dollars for one million tokens: `input`, `write_5m` and `write_1h` (loading the prompt cache
  for 5 minutes or an hour), `read` (reading it again) and `output`.
- A model whose price depends on the length of the prompt has several steps. `cost` takes the one that fits the request, whose
  length counts everything sent, what was read from the cache included.
- An effort level has no price of its own. It changes how many tokens are written, and those cost the same.
- The table is the page's main one, for the direct API at normal speed. Fast mode, batches and a fixed region cost differently
  and are not in it.
- Nothing is guessed. When the page cannot be read, or any row of the table is not understood, the old table stays as a whole,
  and the answer says why and how old it is. A model the table does not know raises UnknownModel, never the price of a similar one.
- The prices are those of the last reading. What a number was before stands under `changes`, with the day it was seen to change.
- A model that leaves the page keeps its last prices, marked `listed: false`, so that old usage can still be priced.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import sys
import tempfile
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Callable, NamedTuple

from claude_ops.killguard import state_dir

#: the page as markdown, which has the table's own rows where the page for people has thousands of tags
PAGE = "https://platform.claude.com/docs/en/about-claude/pricing.md"
TIMEOUT_S = 20
MOST_BYTES = 4 << 20
USER_AGENT = "claude-ops model_prices"

#: each price and the words over its column. A table is the price table only when each of them names exactly one column
COLUMNS = {"input": re.compile(r"base input", re.I), "write_5m": re.compile(r"\b5m\b.*cache write", re.I),
           "write_1h": re.compile(r"\b1h\b.*cache write", re.I), "read": re.compile(r"cache hit", re.I),
           "output": re.compile(r"\boutput\b", re.I)}
WORDS = {"input": "input", "write_5m": "loading for 5 minutes", "write_1h": "loading for an hour", "read": "reading again",
         "output": "output"}
UNIT = "US dollars for one million tokens"
SCOPE = "the direct API at normal speed. Fast mode, batches and a fixed region cost differently and are not in this table"
EFFORT = "An effort level has no price of its own. It changes how many tokens a model writes, and each of them costs the same."

_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_SUP = re.compile(r"<sup>[^<]*</sup>")
_PRICE = re.compile(r"\$(\d+(?:\.\d+)?)(?: USD)? / MTok")
_NAME = re.compile(r"Claude [A-Za-z]+(?: [A-Za-z0-9.]+)+")
_STEP = re.compile(r"for prompts (up to|over) ([\d,]+) tokens")
#: a model id as usage data writes it: a provider in front, then a release date, a version or a context size behind
_ID = re.compile(r"(?:[\w.-]+[./])?(claude-[a-z]+-\d+(?:-\d{1,2})?(?!\d))(?:[-@]\d{8})?(?:-v\d+(?::\d+)?)?(?:\[\w+\])?")


class PageChanged(ValueError):
    """The page does not look as this module knows it, so none of it is used."""


class NoTable(LookupError):
    """There is no table yet, or its file cannot be read."""


class UnknownModel(LookupError):
    """The table has no price for this model."""


class Rates(NamedTuple):
    """One model's prices in dollars for one million tokens."""
    input: float
    write_5m: float
    write_1h: float
    read: float
    output: float


@dataclass
class Update:
    """What one reading of the page brought. `ok` False means that the old table stays, and `why` says what went wrong."""
    ok: bool
    why: str = ""
    changes: list[dict] = field(default_factory=list)
    table: "dict | None" = None
    first: bool = False


# ------------------------------------------------------------------------------ the page
def fetch(url: str = PAGE) -> str:
    """The page's text. Raises OSError when it cannot be had."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:        # noqa: S310 - https, checked below
        if not r.geturl().startswith("https://"):
            raise OSError(f"the page moved to an address that is not https, {r.geturl()}")
        body = r.read(MOST_BYTES + 1)
    if len(body) > MOST_BYTES:
        raise OSError(f"the page is larger than {MOST_BYTES} bytes")
    return body.decode("utf-8")


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _tables(text: str):
    """Each markdown table as (its heading cells, its rows)."""
    lines = text.splitlines()
    for i in range(len(lines) - 1):
        if lines[i].lstrip().startswith("|") and re.fullmatch(r"[\s|:-]*-[\s|:-]*", lines[i + 1]) and "|" in lines[i + 1]:
            rows = []
            for line in lines[i + 2:]:
                if not line.lstrip().startswith("|"):
                    break
                rows.append(_cells(line))
            yield _cells(lines[i]), rows


def _places(heads: list[str]) -> "dict[str, int] | None":
    """Which column holds which price, or None when this is another table."""
    out = {}
    for name, words in COLUMNS.items():
        at = [i for i, h in enumerate(heads) if words.search(h)]
        if len(at) != 1:
            return None
        out[name] = at[0]
    return out if len(set(out.values())) == len(out) and heads[0].lower() == "model" else None


def _row(cells: list[str], places: dict[str, int], width: int) -> tuple[str, str, "tuple[str, int] | None", dict]:
    """(name, note, step, prices) of one row. `step` is ("up to" or "over", tokens)."""
    if len(cells) != width:
        raise PageChanged(f"a row has {len(cells)} cells and not {width}: {' | '.join(cells)[:80]}")
    words = _SUP.sub("", _LINK.sub(r"\1", cells[0])).strip()
    name, _, note = words.partition(" (")
    if not _NAME.fullmatch(name) or (note and not note.endswith(")")):
        raise PageChanged(f"cannot read the model's name in {words[:80]!r}")
    note, step = note[:-1], None
    if "prompt" in note:
        found = _STEP.fullmatch(note)
        if not found:
            raise PageChanged(f"cannot read for which prompts {name} has this price: {note[:80]!r}")
        step, note = (found[1], int(found[2].replace(",", ""))), ""
    prices = {}
    for key, at in places.items():
        found = _PRICE.fullmatch(_SUP.sub("", cells[at]).strip())
        if not found:
            raise PageChanged(f"cannot read the price of {name} for {WORDS[key]}: {cells[at][:40]!r}")
        prices[key] = found[1]
    p = {k: Decimal(v) for k, v in prices.items()}
    if not (0 < p["read"] < p["input"] <= p["write_5m"] <= p["write_1h"] and p["input"] < p["output"]):
        raise PageChanged(f"the prices of {name} do not fit together, so a column may have moved: {prices}")
    return name, note, step, prices


def model_id(name: str) -> str:
    """"Claude Opus 5.6" as the id usage data gives, "claude-opus-5-6"."""
    return re.sub(r"[ .]+", "-", name.lower())


def parse(text: str) -> dict[str, dict]:
    """The page's price table as {model id: {"name", "note", "steps"}}, in the page's order. A step holds from `over` tokens
    on, and the first one has 0. Raises PageChanged when anything in the table is not understood."""
    found = [(places, heads, rows) for heads, rows in _tables(text) if (places := _places(heads))]
    if len(found) != 1:
        raise PageChanged(f"wanted one table with a column for each of the five prices and found {len(found)}")
    places, heads, rows = found[0]
    if not rows:
        raise PageChanged("the price table is empty")
    models: dict[str, dict] = {}
    for cells in rows:
        name, note, step, prices = _row(cells, places, len(heads))
        entry = models.setdefault(model_id(name), {"name": name, "note": note, "parts": []})
        entry["parts"].append((step, prices))
    for entry in models.values():
        entry["steps"] = _steps(entry["name"], entry.pop("parts"))
    return models


def _steps(name: str, parts: list) -> list[dict]:
    if len(parts) == 1 and parts[0][0] is None:
        return [{"over": 0, **parts[0][1]}]
    kinds = [step and step[0] for step, _ in parts]
    if len(parts) != 2 or sorted(map(str, kinds)) != ["over", "up to"] or parts[0][0][1] != parts[1][0][1]:
        raise PageChanged(f"the price steps of {name} do not fit together: {[step for step, _ in parts]}")
    by = {step[0]: (step[1], prices) for step, prices in parts}
    return [{"over": 0, **by["up to"][1]}, {"over": by["over"][0], **by["over"][1]}]


# ------------------------------------------------------------------------------ the table
def path() -> Path:
    """Where the table is kept: CLAUDE_OPS_MODEL_PRICES, else `model-prices.json` in the state folder."""
    return Path(os.environ.get("CLAUDE_OPS_MODEL_PRICES") or os.path.join(state_dir(), "model-prices.json"))


_kept: dict[str, tuple[tuple, dict]] = {}


def load(file: "Path | str | None" = None) -> dict:
    """The table as it was last read. Raises NoTable when there is none. Read it and do not change it: the same object is
    given again until the file changes."""
    at = str(file or path())
    try:
        st = os.stat(at)
        seen = (st.st_mtime_ns, st.st_size, st.st_ino)
        if at not in _kept or _kept[at][0] != seen:
            table = json.loads(Path(at).read_text())
            if not isinstance(table.get("models"), dict) or not table.get("read_at"):
                raise ValueError("it holds no table")
            _kept[at] = (seen, table)
    except FileNotFoundError:
        raise NoTable(f"there is no price table at {at}. `claude-ops model-prices --update` makes it") from None
    except (OSError, ValueError, AttributeError) as e:
        raise NoTable(f"the price table at {at} cannot be read ({e})") from None
    return _kept[at][1]


def _flat(entry: "dict | None") -> dict[tuple[int, str], str]:
    return {(s["over"], k): s[k] for s in (entry or {}).get("steps", []) for k in COLUMNS}


def compare(old: dict[str, dict], new: dict[str, dict]) -> list[dict]:
    """What differs between two sets of models, each {"model", "name", "what", ...}. `what` is "new", "gone", "back" or
    "price", and a price names `kind`, `over`, `before` and `after` (None when that step began or ended)."""
    out = []
    for mid, entry in new.items():
        was = old.get(mid)
        head = {"model": mid, "name": entry["name"]}
        if was is None:
            out.append({**head, "what": "new"})
            continue
        if not was.get("listed", True):
            out.append({**head, "what": "back"})
        before, after = _flat(was), _flat(entry)
        for key in sorted(before.keys() | after.keys(), key=lambda k: (k[0], list(COLUMNS).index(k[1]))):
            a, b = before.get(key), after.get(key)
            if a is None or b is None or Decimal(a) != Decimal(b):
                out.append({**head, "what": "price", "over": key[0], "kind": key[1], "before": a, "after": b})
    out += [{"model": mid, "name": was["name"], "what": "gone"} for mid, was in old.items()
            if mid not in new and was.get("listed", True)]
    return out


@contextlib.contextmanager
def changing(file: Path):
    """Hold the table for one read and write, so that two programs that change different parts of it lose nothing."""
    file.parent.mkdir(parents=True, exist_ok=True)
    with open(file.with_name(file.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


#: parts of the file that other readings keep (`model_numbers`)
OTHERS = ("numbers", "efforts")


def _write(file: Path, table: dict) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=file.parent, prefix=file.name + ".")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(table, indent=1) + "\n")
        os.replace(tmp, file)
    except BaseException:
        os.unlink(tmp)
        raise


def update(file: "Path | str | None" = None, *, get: Callable[[], str] = fetch, now: "dt.datetime | None" = None) -> Update:
    """Read the page and keep its table. A page that cannot be read or understood changes nothing but `last_try`."""
    file = Path(file or path())
    stamp = (now or dt.datetime.now().astimezone()).isoformat(timespec="seconds")
    new, why = None, ""
    try:
        load(file)
    except NoTable as e:
        if file.exists():           # a damaged file is a person's to look at: its history would be lost by writing over it
            return Update(False, str(e))
    try:
        new = parse(get())
    except PageChanged as e:
        why = f"the price page looks different: {e}"
    except Exception as e:          # noqa: BLE001 - whatever stops the reading, the old table stays and says so
        why = f"the price page could not be read ({type(e).__name__}: {e})"
    # the fetch took a while, so the table is read again here: another reading may have brought newer prices meanwhile
    with changing(file):
        return _take(file, new, why, stamp)


def _take(file: Path, new: "dict | None", why: str, stamp: str) -> Update:
    try:
        old = load(file)
    except NoTable as e:
        if file.exists():
            return Update(False, str(e))
        old = None
    known = (old or {}).get("models", {})
    if new is not None:
        gone = [m for m, e in known.items() if e.get("listed", True) and m not in new]
        if len(gone) * 2 > sum(e.get("listed", True) for e in known.values()):
            new, why = None, f"the price page looks different: {len(gone)} models of the last table are not on the page"
    if new is None:
        if old:
            old = {**old, "last_try": {"at": stamp, "ok": False, "why": why}}
            _write(file, old)
        return Update(False, why, [], old)
    changes = compare(known, new) if old else []
    models = {m: {**e, "listed": True, "since": stamp if _flat(known.get(m)) != _flat(e) else known[m]["since"]}
              for m, e in new.items()}
    models |= {m: {**e, "listed": False} for m, e in known.items() if m not in new}
    table = {**{k: old[k] for k in OTHERS if old and k in old}, "source": PAGE, "read_at": stamp, "unit": UNIT, "scope": SCOPE,
             "effort": EFFORT, "models": models, "changes": (old or {}).get("changes", []) + [{"at": stamp, **c} for c in changes],
             "last_try": {"at": stamp, "ok": True}}
    _write(file, table)
    return Update(True, "", changes, table, first=old is None)


# ------------------------------------------------------------------------------ asking it
def find(model: str, table: "dict | None" = None) -> dict:
    """The table's entry of a model id as usage data writes it, with or without a date, a provider or a context size."""
    models = (table or load())["models"]
    found = _ID.fullmatch((model or "").strip())
    if not found or found[1] not in models:
        raise UnknownModel(f"the price table has no {model!r}")
    return models[found[1]]


def rates(model: str, prompt: int = 0, table: "dict | None" = None) -> Rates:
    """The five prices of a model for a request whose prompt has this many tokens, everything sent counted."""
    step = [s for s in find(model, table)["steps"] if s["over"] == 0 or prompt > s["over"]][-1]
    return Rates(*(float(step[k]) for k in Rates._fields))


def cost(model: str, *, input: int = 0, write_5m: int = 0, write_1h: int = 0, read: int = 0, output: int = 0,  # noqa: A002
         table: "dict | None" = None) -> float:
    """What ONE request cost, in dollars. The length of its prompt chooses the step, so never pass the sum of several."""
    r = rates(model, input + write_5m + write_1h + read, table)
    return (input * r.input + write_5m * r.write_5m + write_1h * r.write_1h + read * r.read + output * r.output) / 1e6


# ------------------------------------------------------------------------------ in words
def age(table: dict, now: "dt.datetime | None" = None) -> str:
    """How long ago the table was read, "3 hours" or "2 days"."""
    hours = ((now or dt.datetime.now().astimezone()) - dt.datetime.fromisoformat(table["read_at"])).total_seconds() / 3600
    n, word = (int(hours // 24), "day") if hours >= 48 else (int(hours), "hour") if hours >= 1 else (max(0, int(hours * 60)), "minute")
    return f"{n} {word}{'' if n == 1 else 's'}"


def in_words(change: dict) -> str:
    """One change as a sentence."""
    if change["what"] != "price":
        return {"new": "{name} is new on the page.", "gone": "{name} is no longer on the page. Its last prices are kept.",
                "back": "{name} is on the page again."}[change["what"]].format(**change)
    of = f"{change['name']}, {WORDS[change['kind']]}" + (f", prompts over {change['over']:,} tokens" if change["over"] else "")
    if change["before"] is None:
        return f"{of}: ${change['after']}, a new price step."
    if change["after"] is None:
        return f"{of}: the price step ended, it was ${change['before']}."
    return f"{of}: ${change['before']} before, ${change['after']} now."


def said(result: Update, now: "dt.datetime | None" = None) -> list[str]:
    """What an update brought, as sentences."""
    if not result.ok:
        t = result.table
        return [result.why[0].upper() + result.why[1:] + ("" if result.why.endswith(".") else "."),
                f"The table of {t['read_at']} stays. It is {age(t, now)} old." if t else "There is no older table to use."]
    n = sum(e["listed"] for e in result.table["models"].values())
    return [f"Read the prices of {n} models." + ("" if result.changes or result.first else " Nothing changed.")] + [in_words(c) for c in result.changes]


def show(table: dict, now: "dt.datetime | None" = None) -> str:
    """The table as text for a terminal."""
    rows = [["model", "input", "load 5m", "load 1h", "read again", "output"]]
    for e in table["models"].values():
        for i, s in enumerate(e["steps"]):
            name = e["name"] + ("" if len(e["steps"]) == 1 else f", up to {e['steps'][1]['over']:,}" if not i else f", over {s['over']:,}")
            rows.append([name + ("" if e["listed"] else " (no longer on the page)")] + ["$" + s[k] for k in Rates._fields])
    wide = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    out = ["  ".join(c.ljust(w) if not i else c.rjust(w) for i, (c, w) in enumerate(zip(r, wide))) for r in rows]
    last = table.get("last_try") or {}
    out += ["", f"{table['unit']}, read {table['read_at']}, {age(table, now)} ago, from {table['source']}",
            f"For {table['scope']}.", table["effort"]]
    if last.get("ok") is False:
        out.append(f"The last try, {last['at']}, brought nothing: {last['why']}")
    from claude_ops import model_numbers            # noqa: PLC0415 - it reads this module
    out += [f"{c['at'][:10]}  {in_words(c)}" for c in table["changes"][-10:]]
    more = model_numbers.show(table)
    return "\n".join(out + ([""] + more if more else []))


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops model-prices", description=__doc__.split("\n")[0])
    ap.add_argument("--update", action="store_true", help="read the page now, and exit 1 when the old table had to stay")
    ap.add_argument("--efforts", action="store_true", help="read Claude Code's page about effort levels, and say what changed")
    ap.add_argument("--keep", metavar="FILE", help="put the numbers of a JSON file into the table, each with its origin (- for a pipe)")
    ap.add_argument("--json", action="store_true", help="print the table's file")
    ap.add_argument("--file", help="another file than the usual one")
    a = ap.parse_args(argv)
    file, code = Path(a.file) if a.file else path(), 0
    if a.update:
        result = update(file)
        code = 0 if result.ok else 1
        print("\n".join(said(result)), file=sys.stderr)
    from claude_ops import model_numbers            # noqa: PLC0415 - it reads this module
    try:
        if a.efforts:
            ok, words = model_numbers.update_efforts(file)
            code = code if ok else 1
            print("\n".join(words or ["Read the effort levels. Nothing changed."]), file=sys.stderr)
        if a.keep:
            kept = model_numbers.keep(json.loads(sys.stdin.read() if a.keep == "-" else Path(a.keep).read_text()), file)
            print(f"Kept {len(kept.names)} numbers.", file=sys.stderr)
            for n in kept.left:
                print(f"{n['name']} is {n['value']} now, outside the {n['low']} to {n['high']} of {n['at'][:10]}.", file=sys.stderr)
        table = load(file)
    except NoTable as e:
        print(e, file=sys.stderr)
        return 2
    except (OSError, ValueError, AttributeError) as e:
        print(f"nothing was kept: {e}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(table, indent=1))
    elif not (a.update or a.efforts or a.keep):
        print(show(table))
    return code


if __name__ == "__main__":
    sys.exit(main())
