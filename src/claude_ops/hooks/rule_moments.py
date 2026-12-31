r"""Which rules a call gets, read from the settings of the hook `rule_at_act`.

The settings are a JSON file. They name the rules file and, optionally, a file with all rules:

    {"rules": "rules.json", "whole": "all-rules.md", "front": ["greeting"],
     "moments": [{"name": "release", "bare": "\\bmake release\\b", "rules": ["before-a-release"]}]}

The rules file maps each id to its text, or to a file that holds the text:

    {"greeting": "Say hello first.", "before-a-release": {"file": "release.md"}}

A moment matches a call when all of its conditions hold: `tool`, `bare`, `command`, `files`, `folder`, `input`
and `prompt`. Each one is a pattern or a list of patterns, and one of them is enough. A moment with no condition
never matches.
"""
from __future__ import annotations

import json
import os
import re
from typing import NamedTuple

from claude_ops.hooks import commandline, ending

CONDITIONS = ("tool", "bare", "command", "files", "folder", "input", "prompt")
PROMPT_EVENT = "UserPromptSubmit"
# a line, a line a shell on it starts, and one that starts in that; the hook answers in under 50 ms
DEPTH = 3


class Unreadable(Exception):
    """The settings or a rule file that cannot be read. `why` names the kind of error, `path` is the file that
    is broken, and `whole` is the file with all rules when the settings could be read that far."""

    def __init__(self, why: str, path: str, whole: str | None = None):
        super().__init__(why, path)
        self.why = why
        self.path = path
        self.whole = whole


class Rules(NamedTuple):
    moments: list[dict]
    texts: dict
    front: set
    folder: str
    source: str
    whole: str | None


def read(path: str) -> Rules:
    source = os.path.abspath(os.path.expanduser(path))
    settings_folder = os.path.dirname(source)
    try:
        with open(source, encoding="utf-8") as f:
            settings = json.load(f)
    except OSError as e:
        raise Unreadable(type(e).__name__, source) from None
    except ValueError:
        raise Unreadable("not JSON", source) from None
    if not isinstance(settings, dict):
        raise Unreadable("wrong shape: not an object", source)

    whole_name = settings.get("whole")
    if whole_name is not None and not isinstance(whole_name, str):
        raise Unreadable("wrong shape: whole is not a path", source)
    whole = os.path.normpath(os.path.join(settings_folder, os.path.expanduser(whole_name))) if whole_name else None

    rules_name = settings.get("rules")
    if not isinstance(rules_name, str):
        raise Unreadable("wrong shape: rules is missing or not a path", source, whole)
    moments = settings.get("moments")
    if not isinstance(moments, list) or not all(isinstance(m, dict) and isinstance(m.get("name"), str) for m in moments):
        raise Unreadable("wrong shape: moments are not objects with a name", source, whole)
    for m in moments:
        if "rules" in m and not _strings(m["rules"]):
            raise Unreadable("wrong shape: a moment's rules are not a list of texts", source, whole)
    front = settings.get("front", [])
    if not _strings(front):
        raise Unreadable("wrong shape: front is not a list of texts", source, whole)

    # the rules file names its own files from its own folder, so it is read from where the settings say
    rules_path = os.path.normpath(os.path.join(settings_folder, os.path.expanduser(rules_name)))
    try:
        with open(rules_path, encoding="utf-8") as f:
            texts = json.load(f)
    except OSError as e:
        raise Unreadable(type(e).__name__, rules_path, whole) from None
    except ValueError:
        raise Unreadable("not JSON", rules_path, whole) from None
    if not isinstance(texts, dict) or not all(_is_rule(v) for v in texts.values()):
        raise Unreadable("wrong shape: a rule is neither a text nor a file", rules_path, whole)
    return Rules(moments, texts, set(front), os.path.dirname(rules_path), rules_path, whole)


def text(rules: Rules, id: str) -> str:
    if id not in rules.texts:
        raise Unreadable("no such rule", rules.source, rules.whole)
    raw = rules.texts[id]
    if isinstance(raw, dict):
        name = raw["file"]
    elif _names_file(raw):
        name = raw
    else:
        return raw
    path = os.path.normpath(os.path.join(rules.folder, os.path.expanduser(name)))
    try:
        # newline="" keeps every character of the file as it was written
        with open(path, encoding="utf-8", newline="") as f:
            return f.read()
    except OSError as e:
        raise Unreadable(type(e).__name__, path, rules.whole) from None
    except ValueError:
        raise Unreadable("not UTF-8", path, rules.whole) from None


def belongs(rules: Rules, payload: object) -> list[dict]:
    call = _Call(payload)
    return [m for m in rules.moments if _matches(m, call)]


def faults(rules: Rules) -> list[str]:
    out: list[str] = []
    named: set[str] = set()
    for m in rules.moments:
        name = m.get("name")
        ids = m.get("rules") or []
        named.update(ids)
        if not ids:
            out.append(f"the moment {name} names no rule")
        for id in ids:
            if id not in rules.texts:
                out.append(f"the moment {name} names {id}, which the rules file does not have")
        keys = [k for k in CONDITIONS if k in m]
        if not keys:
            out.append(f"the moment {name} has no condition, so it never matches")
        for k in m:
            # an unknown key is ignored when matching, so a misspelled condition makes the moment match more
            if k not in CONDITIONS and k not in ("name", "rules"):
                out.append(f"the moment {name} has a key {k!r} that is not known")
        for k in keys:
            for p in _patterns(m[k]):
                try:
                    re.compile(p)
                except re.error:
                    out.append(f"the moment {name} has a pattern for {k} that does not compile")
    for id in rules.front:
        if id not in rules.texts:
            out.append(f"front names {id}, which the rules file does not have")
    for id in rules.texts:
        if id not in named and id not in rules.front:
            out.append(f"the rule {id} is in no moment and not in front")
        try:
            text(rules, id)
        except Unreadable as e:
            out.append(f"the file of rule {id} cannot be read: {e.why}")
    return out


class _Call:
    """One call, read only as far as its moments ask. Each reading is worked out once."""

    def __init__(self, payload: object):
        payload = payload if isinstance(payload, dict) else {}
        ti = payload.get("tool_input")
        ti = ti if isinstance(ti, dict) else {}
        self.input = ti
        self._given: str | None = None
        self.tool = _text(payload.get("tool_name"))
        self.cwd = _text(payload.get("cwd")) or os.getcwd()
        self.prompting = payload.get("hook_event_name") == PROMPT_EVENT
        self.prompt = _text(payload.get("prompt"))
        self.command = _text(ti.get("command"))
        self.path = _text(ti.get("file_path")) or _text(ti.get("notebook_path"))
        self._lines: list | None = None
        self._paths: list[str] | None = None

    def lines(self) -> list:
        """The command and each command line it starts, as (line, folder, steps)."""
        if self._lines is None:
            self._lines = _readings(self.command, self.cwd) if self.tool == "Bash" else []
        return self._lines

    def given(self) -> str:
        """What the call hands to its tool, as `name: value` lines, so that a pattern can ask for a filled option."""
        if self._given is None:
            self._given = "\n".join(f"{k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}"
                                    for k, v in self.input.items())
        return self._given

    def folders(self) -> list[str]:
        out = [self.cwd]
        for _, _, steps in self.lines():
            out += [here for _, here in steps]
        return out

    def written(self) -> list[str]:
        if self._paths is None:
            self._paths = self._written()
        return self._paths

    def _written(self) -> list[str]:
        # The hook runs before every call and most calls need neither module, so each is imported only where it is used.
        out: list[str] = []
        if self.tool == "Bash":
            from claude_ops.hooks import helper_acts

            for line, folder, steps in self.lines():
                for cmd, here in steps:
                    for target in helper_acts.written(cmd, cmd["words"]):
                        if target not in commandline.NOT_FILES:
                            out.append(os.path.normpath(os.path.join(here, commandline.expand(target, cmd["names"]))))
                out += commandline.script_write_paths(line, folder)
        elif self.path:
            from claude_ops.hooks import protected_checkouts

            if self.tool in protected_checkouts.EDITS:
                out.append(os.path.normpath(os.path.join(self.cwd, os.path.expanduser(self.path))))
        return out


def _matches(moment: dict, call: _Call) -> bool:
    conditions = [k for k in CONDITIONS if k in moment]
    if not conditions:
        return False
    # a prompt condition only ever matches a prompt, and a prompt only ever matches a moment with one
    if ("prompt" in moment) != call.prompting:
        return False
    return all(_holds(k, moment[k], call) for k in conditions)


def _holds(key: str, value: object, call: _Call) -> bool:
    patterns = _patterns(value)
    if key == "tool":
        return _found(patterns, call.tool, whole=True)
    if key == "prompt":
        return _found(patterns, call.prompt)
    if key == "folder":
        return any(_found(patterns, f) for f in call.folders())
    if key == "files":
        return any(_found(patterns, p) for p in call.written())
    if key == "input":
        return _found(patterns, call.given())
    if call.tool != "Bash":
        return False
    if key == "command":
        return _found(patterns, call.command)
    # bare: a shell that a line starts really runs its text, so the text of each reading counts
    return any(_found(patterns, commandline.without_quoted(line)) for line, _, _ in call.lines())


def _readings(command: str, cwd: str) -> list:
    out: list = []
    todo = [(command, cwd, 0)]
    while todo:
        line, folder, depth = todo.pop(0)
        steps = list(commandline.steps(line, folder))
        out.append((line, folder, steps))
        if depth < DEPTH - 1:
            for cmd, here in steps:
                inner = commandline.inner_line(cmd)
                if inner:
                    todo.append((inner, here, depth + 1))
    return out


def _found(patterns: list[str], text: str, whole: bool = False) -> bool:
    for p in patterns:
        try:
            hit = re.fullmatch(p, text) if whole else re.search(p, text)
        except re.error:
            # a pattern that does not compile counts as not found, and the others still count
            ending.fault("a pattern in the moments does not compile")
            continue
        if hit:
            return True
    return False


def _patterns(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _is_rule(value: object) -> bool:
    return isinstance(value, str) or (isinstance(value, dict) and isinstance(value.get("file"), str))


def _names_file(value: str) -> bool:
    # a bare word that looks like a path is taken as the name of a file, so a rule text with spaces is never one
    return not any(c.isspace() for c in value) and ("/" in value or value.endswith((".md", ".txt")))


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""