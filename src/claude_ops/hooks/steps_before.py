"""Checks of what has to stand before an act, as flows of `claude_ops.hooks.flows`.

- `runs`: a program with certain first words, `gh repo create` for example, that needs somebody's word first.
- `read_first`: an act that answers somebody (a mail, a reply) in a conversation this session never read.
- `asked_well`: a question whose recommended choice has no words under it, and one more question that decides nothing.
- `layer_named`: a pull request that adds a file of code, and whose text does not say where general code went.

`runs` holds the programs in `programs`, each a list of first words, and only when the shell really starts one. The same
words in a text, a search or a script that is being written start nothing.

`read_first` takes the acts from its settings. The value of each field in `keys` is looked for in the calls of the tools
in `reads` and in their answers, in the session's own transcript:

    "read-first": {"function": "claude_ops.hooks.steps_before:read_first", "tools": "send", "mode": "counts",
                   "settings": {"only": {"action": "mail"}, "keys": ["thread_id", "to"], "reads": "read_mail|search_mail",
                                "say": "Read the conversation with this person first."}}

With `only`, a call counts when its fields have these values. Of a long transcript the last `most_bytes` are read. When the
value is not in them, the read may stand before them, and nothing is said. With `"older": "holds"` such a call is held
too, for a session that no longer remembers what it read so long ago.

`asked_well` reads the field `questions`, a list of objects with `text` and `choices`, and a choice is a string or an object
with `title` and `text`. `mark` is the sign of a recommended choice, and a question that matches one of `empty` asks for nothing.

`layer_named` looks at `gh pr create` in a repository whose origin matches `repositories`. `files` are patterns for the new
files that count, `but` for those that do not, and the text has to match `names`.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re

from claude_ops.hooks import commandline, flows

MOST_BYTES = 20_000_000
MARK = "(Recommended)"


def _said_in(block) -> str:
    return block if isinstance(block, str) else json.dumps(block, ensure_ascii=False)


def was_read(path: str, values: list[str], tools: str, most: int = MOST_BYTES) -> bool | None:
    """Whether a call of one of `tools` in this transcript, or its answer, holds one of `values`. None when it is not in
    the part that was read and more stands before it, or when there is no transcript to read."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - most))
            lines = f.read(most).split(b"\n")
    except OSError:
        return None
    calls: set[str] = set()
    wanted = [v.casefold() for v in values]
    for line in lines[1:] if size > most else lines:
        if b'"tool_use"' not in line and b'"tool_result"' not in line:
            continue
        try:
            content = (json.loads(line).get("message") or {}).get("content")
        except (ValueError, AttributeError):
            continue
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and re.fullmatch(tools, str(b.get("name") or "")):
                calls.add(str(b.get("id")))
                said = _said_in(b.get("input"))
            elif b.get("type") == "tool_result" and str(b.get("tool_use_id")) in calls and not b.get("is_error"):
                said = _said_in(b.get("content"))
            else:
                continue
            if any(v in said.casefold() for v in wanted):
                return True
    return None if size > most else False


def read_first(call: flows.Call):
    s = call.settings
    if any(call.input.get(k) != v for k, v in s.get("only", {}).items()):
        return None
    values = [v.strip() for k in s["keys"] for v in _each(call.input.get(k)) if len(v.strip()) > 3]
    if not values:
        return None
    read = was_read(str(call.payload.get("transcript_path") or ""), values, s["reads"], int(s.get("most_bytes", MOST_BYTES)))
    if read is None and not (s.get("older") == "holds" and os.path.isfile(str(call.payload.get("transcript_path") or ""))):
        return None
    return flows.Pass() if read else flows.Hold(s["say"])


def _each(value) -> list[str]:
    return [value] if isinstance(value, str) else [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def asked_well(call: flows.Call):
    questions = call.input.get("questions")
    if isinstance(questions, str):
        try:
            questions = json.loads(questions)
        except ValueError:
            return None
    questions = [q for q in questions if isinstance(q, dict)] if isinstance(questions, list) else []
    if not questions:
        return None
    mark, faults = call.settings.get("mark", MARK), []
    for n, q in enumerate(questions, 1):
        choices = q.get("choices") if isinstance(q.get("choices"), list) else []
        for c in choices:
            title, text = (c, "") if isinstance(c, str) else (str(c.get("title") or ""), str(c.get("text") or "")) if isinstance(c, dict) else ("", "")
            if mark in title and not text.strip():
                faults.append(f'Question {n} recommends "{title.replace(mark, "").strip()[:60]}" and says nothing under it. Write there what '
                              "happens with this choice, and give the reason for it.")
        if n > 1 and len(choices) < 2 and any(re.search(p, str(q.get("text") or q.get("opens") or "")) for p in call.settings.get("empty", [])):
            faults.append(f"Question {n} only asks what to add or change. Each choice has a field for that already, so leave this question out.")
    return flows.Hold(" ".join(faults)) if faults else flows.Pass()


def _first_words(step: dict) -> list[str]:
    words = commandline.unwrap(step["words"])
    return [os.path.basename(words[0]), *words[1:]] if words else []


def runs(call: flows.Call):
    for step, _folder in call.steps():
        words = [w for w in _first_words(step) if not w.startswith("-")]
        if any(words[:len(p)] == p for p in call.settings["programs"]):
            return flows.Hold(call.settings["say"])
    return None


def _named_repository(words: list[str]) -> str:
    """What `-R` or `--repo` names, which is where gh opens the pull request whatever folder it runs in."""
    for n, w in enumerate(words):
        if w in ("-R", "--repo"):
            return words[n + 1] if n + 1 < len(words) else ""
        if w.startswith("--repo="):
            return w[7:]
    return ""


def _git(folder: str, *args: str) -> str | None:
    """What git prints, which can be empty, or None when git says no (any exit code but 0). When git gives no answer (it
    takes over 5 seconds, is killed or does not start), flows.ended raises, and the flow is logged as broken."""
    p = flows.ended(["git", "-C", folder, *args], text=True, timeout=5)
    return p.stdout if p.returncode == 0 else None


def layer_named(call: flows.Call):
    for step, folder in call.steps():
        words = _first_words(step)
        if words[:3] != ["gh", "pr", "create"]:
            continue
        s = call.settings
        origin, named = _git(folder, "remote", "get-url", "origin"), _named_repository(words)
        if origin is None:
            return None
        origin = origin.strip()
        if not re.search(s.get("repositories", ""), origin) or (named and named.lower() not in origin.lower()):
            return None
        added = _git(folder, "diff", "--name-only", "--diff-filter=A", f"{s.get('base', 'origin/HEAD')}...HEAD")
        if added is None:
            return None
        new = [f for f in added.split("\n") if any(fnmatch.fnmatch(f, p) for p in s["files"]) and not any(fnmatch.fnmatch(f, p) for p in s.get("but", []))]
        if not new:
            return None
        text = "\n".join(t[-1] for t in commandline.published(call.command, call.cwd))
        if re.search(s["names"], text):
            return flows.Pass()
        return flows.Hold(f"This pull request adds {', '.join(new[:4])}. {s['say']}")
    return None
