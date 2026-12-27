"""page_recipes: turn the text of a few pages of a signed-in website into one structured answer.

A site that holds a person's own figures (what they owe, what is due, what will be refunded) shows
them on pages meant for eyes. A recipe says which pages to read and, for each page, how to take its
text apart. This module is the part that has no browser and no site in it: the amount and date
parsers for the European way of writing them, the helpers an extract step is built from, and the
runner that applies a recipe to whatever reads pages for it.

The rule it keeps is that a figure which could not be read is unknown, never zero. A page that did not
load, a page that no longer holds the text the extract step looks for, and a page that says nothing
where it should say 0,00 all give an unknown section with the reason, and a total is a number only
when every section it adds up was read. An answer of "you owe nothing" is then only ever one a page
actually said.

    from claude_ops.page_recipes import Page, Recipe, run, parse_amount, after

    def debts(text):
        body = after(text, "More")
        return {"amount": labelled_amount(body, "Overdue")}

    recipe = Recipe("example.org", [Page("debts", "/account/debts")], {"debts": debts})
    answer = run(recipe, read_page)     # read_page(page) -> {"ok": True, "text": "..."}

Nothing here pays, clicks or types: a recipe only reads text it is handed.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Callable

#: a European amount: dots between thousands, a comma before exactly two decimals, an optional euro
#: sign. The look-arounds refuse a piece of a longer number, so "1,234.56" (the other way round) is no
#: amount here rather than a wrong one.
AMOUNT = re.compile(r"(?<![\d.,])(-?\d{1,3}(?:\.\d{3})+|-?\d+),(\d{2})(?!\d)")
DATE = re.compile(r"(?<!\d)(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})(?!\d)")


class Unreadable(Exception):
    """An extract step raises this when its page does not hold what it looks for. The section is
    unknown and the message is its reason."""


def to_amount(whole: str, cents: str) -> Decimal | None:
    try:
        return Decimal(whole.replace(".", "") + "." + cents)
    except InvalidOperation:
        return None


def amounts(text: str) -> list[Decimal]:
    """Every amount in the text, in order, in the European writing (1.234,56)."""
    out = []
    for m in AMOUNT.finditer(text or ""):
        got = to_amount(m.group(1), m.group(2))
        if got is not None:
            out.append(got)
    return out


def parse_amount(text: str) -> Decimal | None:
    """The first amount in the text, or None when it holds none: never zero for nothing."""
    found = amounts(text)
    return found[0] if found else None


def parse_date(text: str) -> str | None:
    """The first day-month-year date in the text as YYYY-MM-DD, or None when there is none or it is
    not a real day."""
    m = DATE.search(text or "")
    if not m:
        return None
    try:
        return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
    except ValueError:
        return None


def after(text: str, marker: str) -> str | None:
    """The text after the LAST occurrence of marker, or None when the marker is not there (a page
    that changed its layout must not read as an empty one)."""
    i = (text or "").rfind(marker)
    return None if i < 0 else text[i + len(marker):]


def line_of(text: str, label: str) -> str | None:
    """The first line that holds label, or None."""
    for line in (text or "").splitlines():
        if label in line:
            return line
    return None


def labelled_amount(text: str, label: str) -> Decimal | None:
    """The amount on the line that holds label (or on the line after it, for a label and a figure
    printed on two lines), or None when the label is missing or no amount follows it."""
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        if label in line:
            tail = line.split(label, 1)[1]
            got = parse_amount(tail)
            if got is None and i + 1 < len(lines):
                got = parse_amount(lines[i + 1])
            return got
    return None


@dataclass(frozen=True)
class Page:
    """One page of a recipe: a name for its section of the answer, and its path on the site."""
    name: str
    path: str


@dataclass(frozen=True)
class Recipe:
    """The pages to read on a site and, for each page name, the function that takes its text apart
    into a dict (raising Unreadable when the text is not what it expects)."""
    site: str
    pages: list[Page]
    extract: dict[str, Callable[[str], dict]]
    #: the section keys that hold an amount owed, added into the answer's total
    owed_keys: tuple[str, ...] = field(default=("amount",))


def jsonable(value):
    """Decimals as strings (exact, and JSON can carry them), the rest as it is."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


def run(recipe: Recipe, read: Callable[[Page], dict]) -> dict:
    """Apply a recipe. `read(page)` returns {"ok": True, "text": ...} or {"ok": False, "why": ...}.

    The answer is {"site", "sections": {name: {"status": "read" | "unknown", "why"?, ...fields}},
    "unknown": [names], "total_owed": str | None}. total_owed is a number only when every page was
    read, and it adds the recipe's owed keys; a section without one counts as unknown, not as zero."""
    sections: dict[str, dict] = {}
    for page in recipe.pages:
        try:
            got = read(page)
        except Exception as e:  # noqa: BLE001 - one page failing must not hide the others
            got = {"ok": False, "why": f"{type(e).__name__}: {e}"}
        if not got.get("ok"):
            sections[page.name] = {"status": "unknown", "why": got.get("why") or "the page was not read"}
            continue
        text = got.get("text") or ""
        fn = recipe.extract.get(page.name)
        try:
            if fn is None:
                raise Unreadable("the recipe has no extract step for this page")
            fields = fn(text)
        except Unreadable as e:
            sections[page.name] = {"status": "unknown", "why": str(e)}
            continue
        except Exception as e:  # noqa: BLE001 - a broken extract step is an unknown, never a zero
            sections[page.name] = {"status": "unknown", "why": f"the extract step failed: {type(e).__name__}: {e}"}
            continue
        missing = [k for k in recipe.owed_keys if k in fields and fields[k] is None]
        if missing:
            sections[page.name] = {"status": "unknown",
                                   "why": f"the page was read but holds no amount for {', '.join(missing)}"}
            continue
        sections[page.name] = {"status": "read", **fields}
    unknown = [n for n, s in sections.items() if s["status"] != "read"]
    total: Decimal | None = Decimal("0")
    for s in sections.values():
        if s["status"] != "read":
            total = None
            break
        for key in recipe.owed_keys:
            if key in s:
                total += s[key]
    return jsonable({"site": recipe.site, "sections": sections, "unknown": unknown,
                     "total_owed": total})
