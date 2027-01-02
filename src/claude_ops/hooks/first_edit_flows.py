"""Two flows (`claude_ops.hooks.flows`) for the first edit of a file that git tracks.

`history` runs after the edit (PostToolUse), so its words are added to what the session reads and nothing is refused.
It shows the commits that last changed the edited lines, following renames (`git log -L`). When the lines are not in
the last commit, or the whole file was written, it shows the commits of the file (`git log --follow`).

`claim` runs before the edit. In a repository its settings name, it holds the edit once when the conversation holds no
call of the claim tool for that file, with the words to call it. A claim tool is whatever tool records who works on
what; it counts when a text given to it holds `owner/name/path`. The same edit sent again passes.

Each comes once for a file and a conversation. A helper counts as its own, and a claim of the conversation that
started it counts for it too.

    "first-edit-history": {"function": "claude_ops.hooks.first_edit_flows:history", "events": ["PostToolUse"],
                           "tools": "Edit|Write|MultiEdit", "seconds": 3},
    "first-edit-claim": {"function": "claude_ops.hooks.first_edit_flows:claim", "tools": "Edit|Write|MultiEdit",
                         "seconds": 3, "settings": {"claim_tool": "mcp__tracker__claim",
                                                    "repositories": ["example-org/service"]}}
"""
from __future__ import annotations

import glob
import json
import os
import re

from claude_ops import github_remote, transcript

from . import flows, rule_given

TOOLS = ("Edit", "Write", "MultiEdit")
#: the most commits shown, and the most places of one edit they are asked for
COMMITS = 5
PLACES = 5
#: how much of the end of a conversation file is searched for a claim
TRANSCRIPT_BYTES = 64 * 2**20
#: how often git is asked for one file when it does not answer
TRIES = 2
FORMAT = "--format=%h %ad %s"


def _git(folder: str, *args: str) -> str | None:
    """What git printed, or None when it says no. No answer raises, and the flow's time limit ends a git that takes too
    long."""
    p = flows.ended(["git", "--no-optional-locks", "-C", folder, *args], text=True, errors="replace")
    return p.stdout if p.returncode == 0 else None


def target(payload: dict) -> str | None:
    """The existing file in a checkout that this call edits, or None. Starts no process."""
    given = payload.get("tool_input")
    if payload.get("tool_name") not in TOOLS or not isinstance(given, dict):
        return None
    path = given.get("file_path")
    if not isinstance(path, str) or not path:
        return None
    path = os.path.realpath(os.path.join(str(payload.get("cwd") or "."), os.path.expanduser(path)))
    if not os.path.isfile(path):
        return None
    folder = os.path.dirname(path)
    while not os.path.exists(os.path.join(folder, ".git")):
        up = os.path.dirname(folder)
        if up == folder:
            return None
        folder = up
    return path


def tracked(path: str) -> str | None:
    """The path of the file inside its repository, or None when git does not track it."""
    folder, name = os.path.split(path)
    out = _git(folder, "ls-files", "-z", "--full-name", "--error-unmatch", "--", f":(literal){name}")
    return out.split("\0")[0] or None if out else None


def places(text: str, edits: list[dict]) -> list[tuple[int, int]]:
    """The first and last line of each place in `text` that these edits replace."""
    found: set[tuple[int, int]] = set()
    for edit in edits:
        old = edit.get("old_string")
        if not isinstance(old, str) or not old:
            continue
        at = text.find(old)
        while at >= 0 and len(found) < PLACES:
            first = text.count("\n", 0, at) + 1
            found.add((first, first + old.removesuffix("\n").count("\n")))
            at = text.find(old, at + len(old)) if edit.get("replace_all") else -1
    merged: list[tuple[int, int]] = []
    for first, last in sorted(found):
        if merged and first <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    return merged


def _history(call: flows.Call, path: str) -> str | bool | None:
    """The words about who last changed what this call changed, None when there is nothing to tell, or False when git
    did not give the file of the last commit or its history."""
    folder, name = os.path.split(path)
    edits = call.input.get("edits") if call.tool == "MultiEdit" else [call.input]
    # the file of the last commit: it proves that git has one, and it still holds the old text
    before = _git(folder, "show", f"HEAD:./{name}")
    if before is None:
        return False
    lines: list[tuple[int, int]] = []
    if call.tool != "Write":
        edits = [e for e in edits or [] if isinstance(e, dict)]
        # a text that stands there more than once, and was replaced once, does not say which place was meant
        if not any(isinstance(old := e.get("old_string"), str) and old and not e.get("replace_all")
                   and before.count(old) > 1 for e in edits):
            lines = places(before, edits)
    out = None
    if lines:
        ranges = [f"-L{first},{last}:{name}" for first, last in lines]
        out = _git(folder, "log", "--no-patch", f"-n{COMMITS}", "--date=short", FORMAT, *ranges)
    what = "the lines this edit changed"
    if not out:
        out = _git(folder, "log", "--follow", f"-n{COMMITS}", "--date=short", FORMAT, "--", f":(literal){name}")
        what = "this file"
    if not out:
        return None if out == "" else False
    commits = "\n".join(f"  {line[:200]}" for line in out.splitlines() if line)
    return (f"The commits that last changed {what} ({name}), newest first:\n{commits}\n"
            "What was there can have a reason that the code does not say. Read the commits that matter with "
            "git show <hash>, and keep their reason or say why it no longer holds.")


def _texts(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for v in value.values() if isinstance(value, dict) else value:
            yield from _texts(v)


def claimed(lines, tool: str, names: list[str]) -> bool:
    """Whether one of these transcript lines is a call of `tool` that was given one of the `names`."""
    rx = re.compile("(?:%s)(?![\\w/-]|\\.\\w)" % "|".join(re.escape(n) for n in names), re.I)
    for line in lines:
        if tool not in line:
            continue
        try:
            content = json.loads(line)["message"]["content"]
        except (ValueError, KeyError, TypeError):
            continue
        for block in content if isinstance(content, list) else []:
            if (isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == tool
                    and any(rx.search(t) for t in _texts(block.get("input")))):
                return True
    return False


def _conversation(payload: dict):
    """The newest lines of the conversation, and of the helper's own file when a helper calls."""
    main = str(payload.get("transcript_path") or "")
    agent = str(payload.get("agent_id") or "")
    own = []
    if agent:
        folder = glob.escape(os.path.join(main.removesuffix(".jsonl"), "subagents"))
        name = f"agent-{glob.escape(agent)}.jsonl"
        # a helper of a workflow has its file one run folder deeper
        own = glob.glob(os.path.join(folder, name)) + glob.glob(os.path.join(folder, "workflows", "*", name))
    for file in [*own, main]:
        yield from transcript.lines_from_end(file, limit=TRANSCRIPT_BYTES)


def _marks(note) -> list[str]:
    try:
        return note.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []


def _mark(note, mark: str) -> None:
    note.parent.mkdir(parents=True, exist_ok=True)
    with open(note, "a", encoding="utf-8") as f:
        f.write(mark + "\n")


def _note(payload: dict):
    """(the file, the record of this conversation's marks), or None when the call is not one to remember."""
    path = target(payload)
    note = rule_given.note(payload) if path else None
    return None if note is None else (path, note.with_suffix(".first-edit"))


def history(call: flows.Call):
    got = _note(call.payload)
    if got is None:
        return None
    path, note = got
    had = _marks(note)
    done, tried = f"history\t{path}", f"history-try\t{path}"
    if done in had or had.count(tried) >= TRIES:
        return None
    # written before git is asked, so that a git which takes too long is asked again only so often
    _mark(note, tried)
    words = _history(call, path)
    if words is False:
        return None
    _mark(note, done)
    return flows.Hold(words) if words else None


def claim(call: flows.Call):
    tool, named = call.settings.get("claim_tool"), call.settings.get("repositories")
    if not tool or not named or not call.payload.get("transcript_path"):
        return None
    got = _note(call.payload)
    if got is None:
        return None
    path, note = got
    had, tried = _marks(note), f"claim-try\t{path}"
    if f"claim\t{path}" in had or had.count(tried) >= TRIES:
        return None
    try:
        rel = tracked(path)
        if rel is None:
            return None
        repo = github_remote.slug(_git(os.path.dirname(path), "remote", "get-url", "origin"))
    except BaseException:                            # also the end of the flow's time, which is no `Exception`
        _mark(note, tried)
        raise
    # marked before the answer, so that a record that cannot be written ends the flow as broken and never holds for ever
    _mark(note, f"claim\t{path}")
    if repo is None or repo.lower() not in {str(r).lower() for r in named}:
        return None
    there = f"{repo}/{rel}"
    if claimed(_conversation(call.payload), str(tool), [there, path]):
        return flows.Pass()
    return flows.Hold(f"nothing in this conversation claims {rel} of {repo}, so another session may be changing it. "
                      f"Call {tool} with file://{there} (or function://{there}#name for one function), read its answer, "
                      "and send this edit again. If no claim is needed here, send the same edit again as it is: this "
                      "check refuses once for each file.")
