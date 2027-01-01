r"""Put a rule in front of a session right before the act that needs it. The hook is a PreToolUse and a
UserPromptSubmit hook, and a SessionStart hook lets the rules come again after a compaction or a clear.

A rule comes once for each conversation, right before the act that needs it. A tool call is refused once, with the
whole text of its rules in the message, and the session sends the call again as it is. A prompt gets the rules as
added context and is not refused. A long rule comes in parts, and each next part comes with the next act. After a
compaction or a clear the rules come again. A helper has its own list of the rules it has been given, and a resumed
conversation keeps the list it had. A rule whose words changed since then comes again. When one message holds two calls that need the same rule, both are refused,
because nobody has read the rule before the second one.

A rule counts as given only when the conversation file shows its heading and its words, because a second hook that
refuses the same call can hide them. A rule that is not shown comes again from its first letter. When the file does not
say either way, the rule comes again when a call needs it, at most twice. After 5 losses, or 20 when the answer held only
another hook's words, it refuses nothing and goes with two messages as added context.
After this nothing proves that the words were seen, and the log names the rules.

Before a tool call, a rule whose whole words already stand in an opened skill that the session has in front of it is
not brought. It is recorded as given, and the log says so. The skill's name does not count, and in any doubt the rule
comes. A prompt always gets its rules, because the transcript may not show yet where the conversation goes on. A rule
stays recorded when a person rewinds the conversation to before it came.

The settings are a JSON file. They name the rules and the moments:

    {"rules": "rules.json", "whole": "all-rules.md", "front": ["greeting"],
     "moments": [{"name": "release", "bare": "\\bmake release\\b", "rules": ["before-a-release"]}]}

`rules` names the rules file, a second JSON file that maps each id to its text, to `{"file": path}`, or to a path
without spaces that holds the text. `whole` names a file with all the rules. `front` lists the ids whose text the
session already has in its start text; they are never brought. `moments` is a list, each with a `name`, its
conditions and its `rules`.

A moment matches a call when all of its conditions hold together, so alternatives are separate moments. Each
condition is a pattern, or a list of patterns of which one is enough:

- `tool` must match the whole name of the tool.
- `bare` is searched in the command without comments, quoted text and here-documents.
- `command` is searched in the whole command as typed.
- `files` is searched in the paths the call changes, never in those it only reads.
- `folder` is searched in the folder of the call and in those its commands run in.
- `input` is searched in what the call gives its tool, one `name: value` line for each option.
- `prompt` is searched in the person's prompt.

When the settings or the rules file cannot be read, the first call of a conversation is refused once and names the
file with all the rules. That is the file of `--whole`, or else the `whole` of the settings when they could still be
read. When the settings themselves are broken, only `--whole` is left, so give it always. Without either, the session
is told to report the broken file to the person. Later calls pass, and each leaves the fault in the log. When the
record cannot be written, nothing is refused, and the rules are only named.

The record and the log are in the folder of `guide_files`, `CLAUDE_OPS_GUIDE_FILES` or
`~/.local/state/claude-ops/guide-files`, in that order. The log is `rule-at-act.jsonl`. It never holds the command.

    python3 -P -m claude_ops.hooks.rule_at_act --config FILE --whole FILE

Put the command on PreToolUse, on UserPromptSubmit, and on SessionStart with the matchers `compact` and `clear`.
Without `--config` the settings are ~/.config/claude-ops/rule-at-act.json, and when that file does not exist the
hook does nothing.

    python3 -P -m claude_ops.hooks.rule_at_act --try JSON
    python3 -P -m claude_ops.hooks.rule_at_act --check --config FILE --whole FILE

`--try JSON` prints the moments a call would belong to and the rules it would bring now. `--check` prints what is
wrong in the rules, including a missing `--whole` and a file with all rules that does not exist, and returns 1 when
there is something. Neither writes a note or a log. The package holds no rule text: the rules are the person's own.
"""
from __future__ import annotations

import argparse
import contextlib
import functools
import json
import os
import sys
from pathlib import Path

from . import ending, rule_given, rule_moments

#: the settings file when no --config is given
DEFAULT = "~/.config/claude-ops/rule-at-act.json"
#: the most letters of rule text that one refusal carries
LIMIT = 30_000
#: the most letters of rule text that one prompt carries
PROMPT_LIMIT = 9_000


def _config(a: argparse.Namespace) -> Path:
    return Path(os.path.expanduser(a.config or DEFAULT))


def _ids(rules, moments: list[dict]) -> list[str]:
    """The ids of the rules of these moments, each once. Those the session has from the start (`front`) are left out."""
    front = set(rules.front)
    ids: list[str] = []
    for m in moments:
        # A moment without a rules key has no rules to give.
        for rule_id in m.get("rules", []):
            if rule_id not in front and rule_id not in ids:
                ids.append(rule_id)
    return ids


def _slices(slices) -> str:
    out = []
    for s in slices:
        if s.start == 0 and len(s.text) == s.size:
            head = f"=== rule {s.id} ==="
        else:
            head = f"=== rule {s.id}, letters {s.start + 1} to {s.start + len(s.text)} of {s.size} ==="
        out.append(f"{head}\n{s.text}\n")
    return "".join(out)


def _part(got) -> str:
    return f" This is part {got.part} of {got.of}." if got.of > 1 else ""


def _body(got, moments: list[dict]) -> str:
    if not moments:
        return _slices(got.slices)
    names = ", ".join(m["name"] for m in moments)[:300]
    return f"Moments: {names}\n\n{_slices(got.slices)}"


def _later(got) -> str:
    if got.part < got.of:
        return "The call may be sent again as it is; the next part comes then.\n"
    return "The call may be sent again as it is; this check then lets the call pass.\n"


def _unrecorded(event: str, payload: dict, ids: list[str], whole: str) -> int:
    """The record of what this conversation has had cannot be written. Nothing is refused then, because the next try
    would be refused the same way, for ever. The rules are only named."""
    if not ids:
        return 0
    rule_given.log(payload, fault="the record of the rules cannot be written")
    shown = ", ".join(ids)[:500]
    text = (f"The rules {shown} belong to what you are about to do, but the record of what this conversation has had "
            f"could not be written, so they cannot be held back. Read them in {whole}.")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))
    return 0


def _given_up(note: Path, ids: list[str], body, payload: dict, event: str, whole: str) -> int:
    """Rules that were lost too often go out as added context, so that they refuse nothing any more."""
    try:
        slices, first = rule_given.give_up(note, ids, body, payload)
    except OSError:
        return 0
    if not slices:
        return 0
    for times in sorted(set(first.values())):
        rule_given.log(payload, fault=f"a rule was lost {times} times", rules=[i for i in first if first[i] == times])
    why = "their text did not show up in this conversation again and again"
    text = (f"These rules belong to what you are about to do. Because {why}, no call is refused for them again.\n"
            f"{_slices(slices)}")
    if len(text) > PROMPT_LIMIT:
        # a longer added context does not reach the session whole
        shown = ", ".join(s.id for s in slices)[:500]
        text = (f"The rules {shown} belong to what you are about to do, but {why}, so they are not held back any more. "
                f"Read them in {whole}.")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))
    return 0


def _judge(a: argparse.Namespace, payload: dict, config: Path, rules, event: str) -> int:
    tool = event == "PreToolUse"
    moments = rule_moments.belongs(rules, payload)
    ids = _ids(rules, moments)
    whole = a.whole or rules.whole or rules.source

    # kept, so that a rule that cannot be read leaves one fault in the log for each call
    @functools.cache
    def body(rule_id: str) -> str:
        try:
            return rule_moments.text(rules, rule_id)
        except rule_moments.Unreadable as e:
            rule_given.log(payload, fault=e.why, rule=rule_id)
            return (f"The rule {rule_id} cannot be read ({e.why}), so its text is not given here. "
                    f"Read {a.whole or e.whole or whole} instead.")

    note = rule_given.note(payload)
    if note is None:
        return _unrecorded(event, payload, ids, whole)
    try:
        # before anything else, so that a rule which turns out not to have been shown comes with this very call
        lost = rule_given.check_shown(note, payload, ids) if tool else []
    except OSError:
        lost = []
    if lost:
        with contextlib.suppress(OSError):
            rule_given.log(payload, lost=lost)
    try:
        # not for a prompt: after a rewind it may not be in the transcript yet, whose end is then the branch that was left
        read = rule_given.seen(note, ids, body, payload) if tool else []
    except OSError:
        read = []         # the rules then come, and `take` says what is wrong with the record
    if read:
        rule_given.log(payload, moments=[m["name"] for m in moments], seen=read)
    try:
        call = str(payload.get("tool_use_id") or "") if tool else ""
        got = rule_given.take(note, ids, body, LIMIT if tool else PROMPT_LIMIT, call, prompt=not tool)
    except OSError:
        return _unrecorded(event, payload, ids, whole)
    if got is None:
        waiting = rule_given.unread(note, ids, payload) if tool else []
        if waiting:
            rule_given.log(payload, moments=[m["name"] for m in moments], unread=waiting)
            print(f"Blocked: the rules for this call ({', '.join(waiting)[:500]}) came with the refusal of another call in "
                  "the same message, so they have not been read yet. Read them first. The call may be sent again as it "
                  "is.", file=sys.stderr)
            return 2
        return _given_up(note, ids, body, payload, event, whole)

    if not tool:
        rest = "The rest comes with the next act.\n" if got.part < got.of else ""
        text = (f"{rule_given.OPENING.capitalize()}, and this conversation has not had them yet."
                f"{_part(got)}\n{_body(got, moments)}{rest}")
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))
        return 0

    rule_given.log(payload, moments=[m["name"] for m in moments], rules=[s.id for s in got.slices])
    print(f"Blocked: {rule_given.OPENING}, and this conversation has not had them yet."
          f"{_part(got)}\n{_body(got, moments)}{_later(got)}", file=sys.stderr)
    return 2


def _broken(a: argparse.Namespace, payload: dict, config: Path, e: Exception, event: str) -> int:
    """The settings or the rules file cannot be read. A call is refused once, with the file to read in its place. After
    that the hook lets the calls go on and says so as a fault."""
    why = getattr(e, "why", None) or type(e).__name__
    broken = getattr(e, "path", None) or str(config)
    rule_given.log(payload, fault=f"settings cannot be read - {why}")
    if event == "PreToolUse":
        note = rule_given.note(payload)
        try:
            first = note is not None and rule_given.once(note)
        except OSError:
            first = False
        if first:
            whole = a.whole or getattr(e, "whole", None)
            if whole:
                print(f"Blocked: the rules file {broken} cannot be read ({why}), so the rules for this call cannot be "
                      f"checked. Read {whole} with the Read tool now, whole, and follow it.\n"
                      "The call may be sent again as it is.", file=sys.stderr)
            else:
                print(f"Blocked: the rules file {broken} cannot be read ({why}), so the rules for this call cannot be "
                      "checked. No file with all rules is named. The session has to tell the person it works for that "
                      "this file needs repair, because its rules are missing until then.\n"
                      "The call may be sent again as it is.", file=sys.stderr)
            return 2
    ending.fault("its settings cannot be read")
    return 0


def _by_hand(a: argparse.Namespace) -> int:
    config = _config(a)
    payload = None
    if a.trial is not None:
        try:
            payload = json.loads(a.trial)
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            print("--try needs the JSON of a call, as an object.", file=sys.stderr)
            return 1
    try:
        rules = rule_moments.read(str(config))
    except Exception as e:  # noqa: BLE001 - whatever is wrong with the file, it cannot be used
        why = getattr(e, "why", None) or type(e).__name__
        print(f"Its settings cannot be read: {why}.", file=sys.stderr)
        return 1
    if payload is None:
        problems = rule_moments.faults(rules)
        # The whole of the settings does not replace --whole here, because it is lost together with them.
        if a.whole is None:
            problems.append("--whole is not given, so a session whose settings cannot be read is not told which file holds all rules")
        elif not os.path.exists(os.path.expanduser(a.whole)):
            problems.append(f"the file {a.whole} given by --whole does not exist")
        if rules.whole and not os.path.exists(rules.whole):
            problems.append(f"the file {rules.whole} set as whole in the rules does not exist")
        for line in problems:
            print(line)
        if problems:
            return 1
        print("All rules are in order.")
        return 0
    moments = rule_moments.belongs(rules, payload)
    for m in moments:
        names = m.get("rules") or []
        print(f"{m['name']}: {', '.join(names)}" if names else f"{m['name']}: no rule")
    ids = _ids(rules, moments)
    note = rule_given.note(payload)
    
    def body(rule_id: str) -> str:
        try:
            return rule_moments.text(rules, rule_id)
        except rule_moments.Unreadable:
            return ""

    brought = ids
    if note is not None:
        tool = (payload.get("hook_event_name") or "PreToolUse") == "PreToolUse"
        read = rule_given.due_in_front(note, ids, body, payload) if tool else []
        brought = [i for i in rule_given.due(note, ids, body, payload if tool else None) if i not in read]
    print(f"Would bring now: {', '.join(brought)}" if brought else "Would bring nothing now.")
    return 0


def _plain(words: list[str]) -> argparse.Namespace | None:
    """The namespace of the words when they are only `--config` and `--whole`, each with a value; None otherwise."""
    got: dict[str, str | None] = {"config": None, "whole": None}
    i = 0
    while i < len(words):
        name, eq, value = words[i].partition("=")
        if name not in ("--config", "--whole"):
            return None
        if not eq:
            if i + 1 == len(words):
                return None
            value = words[i + 1]
            i += 1
        if value.startswith("-"):
            return None
        got[name[2:]] = value
        i += 1
    return argparse.Namespace(config=got["config"], whole=got["whole"], trial=None, check=False)


def _options(argv: list[str] | None) -> argparse.Namespace:
    # The usual arguments are read without a parser, because building one costs milliseconds before every tool call.
    # Anything else goes to the parser, which also reports a misspelled option as an error.
    a = _plain(sys.argv[1:] if argv is None else argv)
    if a is not None:
        return a
    ap = argparse.ArgumentParser(prog="rule_at_act", description="Put a rule in front of a session right before the act that needs it.")
    ap.add_argument("--config", help="the settings file (default: ~/.config/claude-ops/rule-at-act.json)")
    ap.add_argument("--whole", help="the file with all rules, which a session reads whole when a rule cannot be read")
    ap.add_argument("--try", dest="trial", metavar="JSON", help="the JSON of a call: show its moments and the rules it would bring now")
    ap.add_argument("--check", action="store_true", help="show what is wrong in the rules, and return 1 when there is something")
    return ap.parse_args(argv)


@ending.ends(by_hand=("--try", "--check"))
def main(argv: list[str] | None = None) -> int:
    a = _options(argv)
    if a.trial is not None or a.check:
        return _by_hand(a)

    payload = json.load(sys.stdin)
    if payload.get("hook_event_name") == "SessionStart":
        # before the settings are read, so that this also works when they are broken
        if payload.get("source") in ("compact", "clear"):
            note = rule_given.note(payload)
            if note is not None:
                rule_given.forget(note)
        return 0

    event = payload.get("hook_event_name") or "PreToolUse"
    if event not in ("PreToolUse", "UserPromptSubmit"):
        return 0
    config = _config(a)
    if not a.config and not config.exists():
        return 0
    try:
        rules = rule_moments.read(str(config))
    except Exception as e:  # noqa: BLE001 - whatever is wrong with the file, it cannot be used
        return _broken(a, payload, config, e, event)
    return _judge(a, payload, config, rules, event)


if __name__ == "__main__":
    sys.exit(main())