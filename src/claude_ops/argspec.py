"""argspec: one statement of the one-line argument a command takes, and one reader that checks it.

A command that takes a short text argument (`pr_live:159@claude-ops`, `after:2026-12-01T10:00:00+02:00`)
usually parses it with its own regular expression and writes its own refusal. Each refusal then names
one mistake, says nothing about the values that would have been accepted, and the person who wrote the
argument needs one attempt per mistake. This module states the format once, as a `Spec` of `Field`s,
and one reader checks the whole argument against it:

    spec = Spec("pr_live", (Field("pr", "a pull request number such as 159 or #159", pattern=r"#?\\d+"),
                            Field("checkout", "the name of a checkout", lead="@", optional=True,
                                  values=lambda: ["claude-ops", "app"])),
                examples=("pr_live:159", "pr_live:159@claude-ops"))
    read(spec, "159@missing")    # raises ArgumentError naming the check, every mistake and the accepted values
    usage(spec)                  # "pr_live:<pr>[@<checkout>]", for help text that cannot disagree with the refusals
    describe(spec)               # the usage, what each field accepts, and the examples

The text is matched as a whole against one expression built from the fields. A field with a `lead` starts at that text and is absent (or a
mistake, when it is not optional) when the text does not hold it. A field without a lead starts where
the field before it ended, and a field ends where the next field that is present starts, so the last
field takes the rest. Every field is then checked by itself (its `pattern`, its list of `values`, its
`check` function), and all the mistakes are listed in one `ArgumentError`.

It reads text and runs nothing, and it never touches the files, processes or network that a command's
argument names. Whether a pull request exists is the command's own question, once the argument is
known to be one.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Field:
    """One part of an argument.

    name      what the argument calls it, as it shows in the usage line (`<name>`)
    accepts   what it takes, in words for a person ("a number of seconds"), shown after a mistake
    pattern   a regular expression the whole text must match, or None for any text
    values    a function that lists the accepted values now (a list that changes, such as the names of
              the checkouts that exist), or None; the text must then be one of them
    check     a function that gives the problem with a text, or None when it is fine
    lead      the text that starts this field ("@", "::", " "), or "" to start where the field before ended
    optional  the field may be absent (its value is then None)
    last      with a lead, find it from the end of the text (the last "::"), not from the start
    """
    name: str
    accepts: str
    pattern: str | None = None
    values: Callable[[], Iterable[str]] | None = None
    check: Callable[[str], str | None] | None = None
    lead: str = ""
    optional: bool = False
    last: bool = False


@dataclass(frozen=True)
class Spec:
    """The format of one command's argument: its name, its fields in order, and examples that are valid."""
    name: str
    fields: tuple[Field, ...]
    examples: tuple[str, ...] = ()
    #: what the argument is for, one short phrase, shown by describe()
    about: str = ""
    #: the text before the first field that every argument holds (rare)
    prefix: str = ""
    #: the usage text when the generated one cannot say it (a form with a part written by a tool, not a person)
    shape: str = ""
    #: a function over the finished values that gives a problem that no one field has (two fields that
    #: must agree), or None
    whole: Callable[[dict], str | None] | None = field(default=None, compare=False)

    def __post_init__(self):
        # a part that is both optional and found from the end cannot be told apart from the end of the part before
        # it, so "a::b::c" would read as one part with the tag absent, with no refusal. Refused when the format is built.
        for f in self.fields:
            if f.last and f.optional:
                raise ValueError(f"{self.name}: the field {f.name!r} is optional and found from the end (last), "
                                 "which would read a text with the lead in it as no field at all")


class ArgumentError(ValueError):
    """The argument does not fit the format. `problems` lists every mistake found, `spec` is the format."""

    def __init__(self, spec: Spec, problems: list[str]):
        self.spec, self.problems = spec, list(problems)
        super().__init__(_refusal(spec, self.problems))


def usage(spec: Spec) -> str:
    """The format on one line: `name:<field>[<lead><field>]`, optional fields in brackets."""
    if spec.shape:
        return spec.shape
    out = spec.prefix
    first = True
    for f in spec.fields:
        part = f"{f.lead or ('' if first else ' ')}<{f.name}>"
        out += f"[{part}]" if f.optional else part
        first = False
    return f"{spec.name}:{out}" if out else spec.name


def describe(spec: Spec) -> str:
    """The usage, what each field takes, and the examples: the text a help screen shows."""
    lines = [usage(spec) + (f"  {spec.about}" if spec.about else "")]
    for f in spec.fields:
        lines.append(f"  <{f.name}>{' (optional)' if f.optional else ''} takes {_accepts(f)}")
    if spec.examples:
        lines.append("  for example " + ", ".join(spec.examples))
    return "\n".join(lines)


def _accepts(f: Field) -> str:
    vals = _values(f)
    return f.accepts + (f", one of {', '.join(vals)}" if vals else "")


def _values(f: Field) -> list[str]:
    if f.values is None:
        return []
    return sorted({str(v) for v in f.values()})


def _refusal(spec: Spec, problems: list[str]) -> str:
    head = (f"{spec.name} cannot read this argument, {len(problems)} things are wrong with it. "
            + " ".join(f"({i}) {p}." for i, p in enumerate(problems, 1))
            if len(problems) > 1 else f"{spec.name} cannot read this argument. {problems[0]}.")
    tail = f" It wants {usage(spec)}"
    if spec.examples:
        tail += ", for example " + " or ".join(spec.examples)
    return head + tail + "."


def _problem(f: Field, text: str) -> str | None:
    """What is wrong with one field's text, or None."""
    if f.pattern is not None and re.fullmatch(f.pattern, text) is None:
        return f"{f.name} {text!r} is not {f.accepts}"
    vals = _values(f) if f.values is not None else None
    if vals is not None and text not in vals:
        listed = ", ".join(vals) if vals else "none exist"
        return f"{f.name} {text!r} is not one of {listed}"
    if f.check is not None and (why := f.check(text)):
        return f"{f.name} {text!r} {why}"
    return None


def _regex(spec: Spec) -> re.Pattern:
    """One regular expression for the whole format, so that where one part ends and the next begins is decided by
    the text as a whole and not by the first place a lead is found (a "@" inside the last field is not a lead)."""
    fields = spec.fields
    free = [f for f in fields if not f.lead]
    out = ""
    for i, f in enumerate(fields):
        final = i == len(fields) - 1
        nxt = fields[i + 1] if not final else None
        greedy = final or (nxt is not None and nxt.last)
        if f.lead:
            # an optional part that has a pattern counts as present only when its text fits the pattern, so a
            # lead character inside the field before it ("report@2.log") is not taken for the start of this part
            core = f"(?:{f.pattern})" if (f.optional and f.pattern is not None) else ('.*' if greedy else '.*?')
            body = f"{re.escape(f.lead)}(?P<g{i}>{core})"
        else:
            first_free = f is free[0]
            word = len(free) > 1 and f is not free[-1]
            core = r"\S+?" if word else (".*" if greedy else ".*?")
            body = (f"(?P<g{i}>{core})" if first_free else f"\\s+(?P<g{i}>{core})")
        out += f"(?:{body})?" if f.optional else body
    return re.compile(out, re.S)


def parse(spec: Spec, text: str) -> tuple[dict, list[str]]:
    """(values, problems): the field values by name (None when absent) and every mistake found."""
    text = (text or "").strip()
    problems: list[str] = []
    values: dict[str, str | None] = {f.name: None for f in spec.fields}
    if not spec.fields:
        return {}, ([f"it takes no argument, and this one is {text!r}"] if text else [])
    if spec.prefix:
        if not text.startswith(spec.prefix):
            problems.append(f"the argument starts with {spec.prefix!r}")
        else:
            text = text[len(spec.prefix):]
    m = _regex(spec).fullmatch(text)
    if m is None:
        for f in spec.fields:
            if f.lead and not f.optional and f.lead not in text:
                problems.append(f"{f.name} is missing, there is no {f.lead!r} before it, and it takes {_accepts(f)}")
        if not problems:
            free = [f for f in spec.fields if not f.lead]
            leads = [text.find(f.lead) for f in spec.fields if f.lead and f.lead in text]
            head = text[:min(leads)] if leads else text
            for f in free[len(head.split()):]:
                if not f.optional:
                    problems.append(f"{f.name} is missing, and it takes {_accepts(f)}")
        if not problems:
            problems.append("the parts are not in the order of the usage")
        return values, problems
    for i, f in enumerate(spec.fields):
        piece = m.group(f"g{i}")
        if piece is None or (piece.strip() == "" and not f.lead):
            if not f.optional:
                problems.append(f"{f.name} is missing, and it takes {_accepts(f)}")
            continue
        piece = piece.strip() if not f.lead else piece
        if piece == "":
            problems.append(f"{f.name} is empty after {f.lead!r}, and it takes {_accepts(f)}")
            continue
        values[f.name] = piece
    for f in spec.fields:
        v = values[f.name]
        if v is not None and (why := _problem(f, v)):
            problems.append(why)
    if not problems and spec.whole is not None and (why := spec.whole(values)):
        problems.append(why)
    return values, problems


def read(spec: Spec, text: str) -> dict:
    """The field values by name (None for an absent optional field), or ArgumentError listing every mistake."""
    values, problems = parse(spec, text)
    if problems:
        raise ArgumentError(spec, problems)
    return values
