"""Write each pull request's or issue's real state beside its number in a piece of text.

A note written while a pull request was open still says the work is owed after it merges, and a
reader who acts on the note does finished work again. `annotate` finds each `#N` and `owner/name#N`
in a text and writes its state after the first mention, for example `#12 (merged on 3 Nov 2026)` or
`#40 (open)`. It asks GitHub once for all of them (`states`, GraphQL through the gh CLI, at most
`PER_REQUEST` references a request), so a text that names twenty pull requests costs one request,
not twenty. A reference GitHub did not answer for reads `(state unknown)`, never a guess.

    from claude_ops.pr_refs import annotate
    print(annotate("After #12 merges, rebase #14", repo="owner/project"))
    # After #12 (merged on 3 Nov 2026) merges, rebase #14 (open)

`mentions` finds more spellings and where each one stands: a pull request's web address, `name #N` for a
short name the caller knows, and `pull request N`. `claimed_live` says whether the sentence around a
mention states that the change is live, so a caller can compare that claim with what it can see.

A bare `#N` needs the repository it belongs to (`repo=`), because the same number names a different
pull request in every repository. Without one, bare references are left as written and only the
`owner/name#N` ones are read. Running it twice changes nothing the second time.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
from collections.abc import Callable, Iterable
from typing import NamedTuple

#: a reference standing alone: `#N` or `owner/name#N`, not inside a word, a path or an anchor, and not
#: the start of a longer word such as a hexadecimal id (`#3d6a` is not issue 3)
REF = re.compile(r"(?<![\w#&/.-])(?:(?P<repo>[A-Za-z0-9][\w.-]*/[\w.-]+))?#(?P<n>\d{1,7})(?!\w)")
#: what `annotate` writes, so a text it already annotated is left alone
WRITTEN = re.compile(r"\s\((?:open|merged on |closed on |closed without merging on |state unknown)")
#: how many references one GraphQL request asks about
PER_REQUEST = 50
#: how long one request may take, in seconds
TIMEOUT_S = 20.0

Ref = tuple[str, int]


def refs(text: str, repo: str | None = None) -> list[Ref]:
    """Every distinct reference in `text` as (owner/name, number), in the order of first mention. A bare
    `#N` belongs to `repo`, and is skipped when `repo` is None."""
    seen: list[Ref] = []
    for m in REF.finditer(text or ""):
        r = m.group("repo") or repo
        if r and (r.lower(), int(m.group("n"))) not in [(a.lower(), b) for a, b in seen]:
            seen.append((r, int(m.group("n"))))
    return seen


def _query(chunk: list[Ref]) -> str:
    """One GraphQL query asking about every reference in `chunk`, aliased r<i> per repository and
    i<j> per number. Owner and name are written as JSON strings, which GraphQL reads the same way."""
    by_repo: dict[str, list[int]] = {}
    for r, n in chunk:
        by_repo.setdefault(r, []).append(n)
    parts = []
    for i, (r, numbers) in enumerate(by_repo.items()):
        owner, name = r.split("/", 1)
        items = " ".join(
            f"i{n}: issueOrPullRequest(number: {n}) {{ __typename "
            "... on PullRequest { state mergedAt closedAt } ... on Issue { state closedAt } }"
            for n in numbers)
        parts.append(f"r{i}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {items} }}")
    return "query { " + " ".join(parts) + " }"


def _day(stamp: str | None) -> dt.date | None:
    try:
        return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).date() if stamp else None
    except ValueError:
        return None


def states(wanted: Iterable[Ref], *, run: Callable = subprocess.run, env: dict | None = None,
           timeout: float = TIMEOUT_S) -> dict[Ref, dict]:
    """{(owner/name, number): {"kind": "pr" or "issue", "state": "open", "merged" or "closed", "on": date
    or None}} for each reference GitHub answered. A reference it did not answer for (no such number, a
    repository the account cannot read, gh failing or timing out) is absent, never guessed. GitHub
    answers the numbers it knows even when another in the same request does not exist, so those are kept."""
    wanted = list(dict.fromkeys(wanted))
    out: dict[Ref, dict] = {}
    for start in range(0, len(wanted), PER_REQUEST):
        chunk = wanted[start:start + PER_REQUEST]
        try:
            done = run(["gh", "api", "graphql", "--input", "-"], input=json.dumps({"query": _query(chunk)}),
                       capture_output=True, text=True, timeout=timeout, env=env)
            data = (json.loads(done.stdout or "{}") or {}).get("data") or {}
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        repos = list(dict.fromkeys(r for r, _ in chunk))
        for r, n in chunk:
            node = (data.get(f"r{repos.index(r)}") or {}).get(f"i{n}")
            if not node or not node.get("state"):
                continue
            kind = "pr" if node.get("__typename") == "PullRequest" else "issue"
            state = node["state"].lower()
            out[(r, n)] = {"kind": kind, "state": state,
                           "on": _day(node.get("mergedAt") if state == "merged" else node.get("closedAt"))}
    return out


def describe(found: dict | None) -> str:
    """The words written after a reference: `open`, `merged on 3 Nov 2026`, `closed without merging on
    ...` for a pull request closed unmerged, `closed on ...` for an issue, `state unknown` when unread."""
    if not found:
        return "state unknown"
    on = found.get("on")
    when = f" on {on.day} {on:%b %Y}" if on else ""
    if found["state"] == "closed" and found["kind"] == "pr":
        return f"closed without merging{when}"
    return found["state"] if found["state"] == "open" else f"{found['state']}{when}"


def annotate(text: str, repo: str | None = None, *, lookup: Callable[[list[Ref]], dict] | None = None,
             env: dict | None = None) -> str:
    """`text` with each reference's state in brackets after its first mention. `lookup` takes the list of
    references and returns `states`' answer (the default asks GitHub, with `env` for the gh process). When it
    raises, every reference reads `(state unknown)`. A mention already followed by such a bracket is left as it is."""
    wanted = refs(text, repo)
    if not wanted:
        return text
    try:
        found = (lookup or (lambda w: states(w, env=env)))(wanted)
    except Exception:  # noqa: BLE001 - an unread state is written as unknown, never a failed text
        found = {}
    keyed = {(r.lower(), n): v for (r, n), v in found.items()}
    done: set[Ref] = set()
    pieces, last = [], 0
    for m in REF.finditer(text):
        r = m.group("repo") or repo
        if not r:
            continue
        key = (r.lower(), int(m.group("n")))
        if key in done:
            continue
        done.add(key)
        if WRITTEN.match(text, m.end()):
            continue
        pieces += [text[last:m.end()], f" ({describe(keyed.get(key))})"]
        last = m.end()
    return "".join(pieces) + text[last:]


def annotate_many(texts: list[str], repo: str | None = None, *,
                  lookup: Callable[[list[Ref]], dict] | None = None, env: dict | None = None) -> list[str]:
    """`annotate` over several texts with one lookup for all of them, so a page that quotes twenty notes
    costs one request. A text with no reference comes back as it was, and none at all asks nothing."""
    wanted = list(dict.fromkeys(r for t in texts for r in refs(t, repo)))
    if not wanted:
        return list(texts)
    try:
        found = (lookup or (lambda w: states(w, env=env)))(wanted)
    except Exception:  # noqa: BLE001 - as in annotate, unread states are written as unknown
        found = {}
    return [annotate(t, repo, lookup=lambda _w: found) for t in texts]


def clip(text: str, limit: int) -> str:
    """`text` cut to at most `limit` characters, moved back before any reference the cut would split, so
    `#3002` is never quoted as `#30`, which names another pull request. A text that fits is returned whole."""
    if len(text) <= limit:
        return text
    cut = limit
    for m in REF.finditer(text):
        if m.start() < limit < m.end():
            cut = m.start()
            break
    return text[:cut].rstrip()


#: a pull request's web address
_URL = re.compile(r"https?://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/pull/(?P<n>\d{1,7})(?!\w)")
#: the words that spell a pull request out: `pull request 12`, `PR 12`, `PR #12`
_SPELLED = r"(?:pull[ \t]+request|PR)[ \t]*#?[ \t]*"
#: a sentence ends at one of these followed by a space or the end
_SENTENCE_END = re.compile(r"[.!?;](?=\s|$)|\n")
#: right after a mention: it is live, deployed or shipped
_AFTER = re.compile(r"^(?:\s*\([^)]{0,40}\))?(?:'s \w+)?\s*(?:(?:is|are|went|has gone|now)\s+(?:now\s+)?"
                    r"(?:live|deployed|in production)|(?:has\s+|was\s+)?shipped)\b", re.I)
#: right before a mention: live in, as, with or through it
_BEFORE = re.compile(r"\b(?:live|deployed)(?:\s+since\s+[^,.;]{1,30}?)?\s+(?:in|as|with|through)\s+$", re.I)
#: a word before the claim that turns it into a plan, a question or a denial
_NOT_YET = re.compile(r"\b(?:not|when|once|until|after|before|will|would|if|unless|whether|waits?|waiting)\b", re.I)
#: a word right after the claim that turns it into a plan: `#12 is live once the deploy ends`
_LATER = re.compile(r"^\s*,?\s*(?:once|when|until)\b", re.I)
#: what follows a number that is a count or a date rather than a pull request, when no `#` marks it
_NOT_A_NUMBER = re.compile(r"-\d|[ \t]+(?:second|minute|hour|day|week|month|year|line|file|commit|time)s?\b", re.I)


class Mention(NamedTuple):
    repo: str
    number: int
    start: int
    end: int


def mentions(text: str, repo: str | None = None, names: dict[str, str] | None = None) -> list[Mention]:
    """Every mention of a pull request in `text`, in order: its repository (owner/name), its number and where it
    stands. Read are web addresses, `owner/name#N`, `name #N` or `name pull request N` for a short name in `names`
    ({"name": "owner/name"}), and `pull request N`, `PR N` or a bare `#N`, which belong to `repo` and are skipped
    when `repo` is None. The same pull request mentioned twice is listed twice."""
    text = text or ""
    found: list[Mention] = []
    taken: list[tuple[int, int]] = []

    def add(r: str, n: str, start: int, end: int) -> None:
        if not any(start < b and a < end for a, b in taken):
            taken.append((start, end))
            found.append(Mention(r, int(n), start, end))

    for m in _URL.finditer(text):
        add(m.group("repo"), m.group("n"), m.start(), m.end())
    def a_count(m: re.Match) -> bool:
        return "#" not in m.group(0) and bool(_NOT_A_NUMBER.match(text, m.end()))

    for short, full in sorted((names or {}).items(), key=lambda kv: -len(kv[0])):
        pat = rf"(?<![\w/.-]){re.escape(short)}(?:[ \t]*#|[ \t]+{_SPELLED})(\d{{1,7}})(?!\w)"
        for m in re.finditer(pat, text, re.I):
            if not a_count(m):
                add(full, m.group(1), m.start(), m.end())
    for m in REF.finditer(text):
        if m.group("repo"):
            add(m.group("repo"), m.group("n"), m.start(), m.end())
    if repo:
        for m in re.finditer(rf"(?<![\w/.-]){_SPELLED}(\d{{1,7}})(?!\w)", text, re.I):
            if not a_count(m):
                add(repo, m.group(1), m.start(), m.end())
        for m in REF.finditer(text):
            if not m.group("repo"):
                add(repo, m.group("n"), m.start(), m.end())
    return sorted(found, key=lambda x: x.start)


def claimed_live(text: str, mention: Mention) -> bool:
    """Whether the sentence around `mention` states that it is live: `#12 is live`, `#12 shipped`, or `live in
    #12`. A plan, a question or a denial (`when #12 is live`, `is #12 live?`, `#12 is not live`) is not a claim."""
    starts = [m.end() for m in _SENTENCE_END.finditer(text, 0, mention.start)]
    start = starts[-1] if starts else 0
    stop = _SENTENCE_END.search(text, mention.end)
    end = stop.start() if stop else len(text)
    before, after = text[start:mention.start], text[mention.end:end]
    if _NOT_YET.search(before) or (stop and stop.group(0) == "?"):
        return False
    said = _AFTER.match(after)
    if not said and not _BEFORE.search(before):
        return False
    return not _LATER.match(after[said.end():] if said else after)
