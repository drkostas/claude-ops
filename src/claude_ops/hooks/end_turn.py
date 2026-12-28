"""PostToolBatch hook. Ends the turn with a tool call, after running the checks that a normal end runs.

A turn ends with one more answer of the model. When the last thing a session does is a call that records its work, that
answer only says "done", and it costs a whole reading of the conversation. Claude Code lets a hook end the turn right
after a call (`"continue": false`), but then NO Stop hook runs. Tried on 2.1.358: a check that holds a report, or a
program that is told when a session rests, is skipped without a word.

So this hook runs the Stop hooks itself, on the text the session wrote in the same message before the call, and ends
the turn only when none of them has anything to say. In every other case the turn goes on as if this hook were not
there, and the normal end runs them.

    "PostToolBatch": [{"hooks": [{"type": "command", "timeout": 60, "command":
      "python3 -P -m claude_ops.hooks.end_turn --tool mcp__service__close --when end_turn --accepted '\\"ok\\": true'"}]}]

It runs after ALL calls of a message and not after one call (PostToolUse). Claude Code can start a tool while the message
that asked for it is still being written, and then neither the call nor the text before it is in the transcript while a
PostToolUse hook runs, however long it waits.

There is no matcher for that moment, so the hook starts after every step of a session. A filter that the shell runs
itself lets Python start only for a call that asks:

    e=$(cat); case "$e" in *'"end_turn":true'*|*'"end_turn": true'*) printf %s "$e" | python3 -P -m ... ;; esac

THE TURN ENDS ONLY WHEN ALL OF THIS HOLDS
- the call asked for it (`--when FIELD`, a field of the tool's input that is true) and its answer says that it was
  accepted (`--accepted REGEX`). Without the option the point counts as given
- every other call in its message is one that may stand there (`--beside REGEX`, the tool's whole name) and was accepted
  too, so a session can write its proof, a note and a reminder in one step. Without the option the call stands alone
- no answer of the step holds something the session has to read first (`--read REGEX`)
- the same message holds a text, so the user has a last word
- the Stop hooks found in the settings and the plugins are as many as Claude Code itself ran at this session's newest
  normal end (`hookCount` in the transcript's `stop_hook_summary`). A hook can also come from a place this module does
  not read, and one that is not found would be skipped in silence. Another number, or no normal end yet, and the turn
  goes on. The next normal end writes the new number, so this repairs itself
- each of them is a plain command, ran to its end in its own time, and gave an answer this module understands

What a Stop hook says to the session is handed to it after the call, and the turn goes on. A hook that is told
`stop_hook_active` does not hold a session twice for one thing, so a second call in the same turn says so."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..transcript import is_tool_result, last_turn

#: how the text of a Stop hook that held the end begins, which is also how a later call in the turn knows of it
HELD = "The turn did not end with this call. A check of the end of a turn says:"
ENDED = "The call was accepted and every check of the end of a turn passed."
#: the parts of a hook's entry this module knows how to honour. Any other part changes how the hook runs
KNOWN = {"type", "command", "timeout", "statusMessage"}
#: the parts of a Stop hook's answer this module can carry out. A line for the user (`systemMessage`) is not one of them
ANSWERED = {"decision", "reason", "hookSpecificOutput", "suppressOutput"}
#: the longest a Stop hook gets here, whatever its own limit, because a call waits for it
LONGEST_S = 45
#: how long to wait until the message that made the call stands in the transcript
WRITTEN_S = 5.0
MANAGED = Path("/Library/Application Support/ClaudeCode/managed-settings.json")


class Unknown(Exception):
    """Why this module cannot say that every check ran."""


def _read(path: Path) -> dict:
    """The settings file at `path`, {} when there is none. One that cannot be read may name a hook, so it is Unknown."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise Unknown(f"a settings file cannot be read ({type(e).__name__})") from None
    if not isinstance(data, dict):
        raise Unknown("a settings file holds no object")
    return data


def settings_files(cwd: str, home: Path) -> list[Path]:
    project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or cwd) / ".claude"
    return [home / "settings.json", project / "settings.json", project / "settings.local.json", MANAGED]


def plugin_folders(settings: list[dict], home: Path) -> list[Path]:
    """The folder of every plugin that is switched on. A later settings file has the last word on a plugin."""
    on: dict = {}
    for s in settings:
        on.update(s.get("enabledPlugins") or {})
    installed = _read(home / "plugins" / "installed_plugins.json").get("plugins") or {}
    return [Path(rows[-1]["installPath"]) for name, rows in installed.items() if on.get(name) and rows]


def _stop_entries(hooks: object) -> list[dict]:
    groups = (hooks or {}).get("Stop") or [] if isinstance(hooks, dict) else []
    return [h for g in groups for h in g.get("hooks") or []]


def stop_hooks(files: list[Path], plugins: list[Path] | None, home: Path) -> list[tuple[dict, dict]]:
    """Every Stop hook as (its entry, the environment it needs besides), the same command only once."""
    settings = [_read(f) for f in files]
    found = [(h, {}) for s in settings for h in _stop_entries(s.get("hooks"))]
    for folder in plugin_folders(settings, home) if plugins is None else plugins:
        named = _read(folder / ".claude-plugin" / "plugin.json").get("hooks")
        own = [_read(folder / "hooks" / "hooks.json").get("hooks")]
        own += [_read(folder / n).get("hooks") if isinstance(n, str) else n.get("hooks", n)
                for n in (named if isinstance(named, list) else [named]) if n]
        found += [(h, {"CLAUDE_PLUGIN_ROOT": str(folder)}) for hooks in own for h in _stop_entries(hooks)]
    once = {(json.dumps(h, sort_keys=True), env.get("CLAUDE_PLUGIN_ROOT")): (h, env) for h, env in found}
    return list(once.values())


def ran_last(path: str) -> int | None:
    """How many Stop hooks Claude Code ran at the newest normal end in this transcript, None when it holds none."""
    from ..transcript import lines_from_end
    for line in lines_from_end(path):
        if '"stop_hook_summary"' in line:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if record.get("subtype") == "stop_hook_summary" and isinstance(record.get("hookCount"), int):
                return record["hookCount"]
    return None


def _blocks(record: dict) -> list[dict]:
    content = (record.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def own_message(turn: list[dict], call: str) -> tuple[str, int]:
    """(the text of the message that made the tool call `call`, how many calls that message made)."""
    said = [r for r in turn if r.get("type") == "assistant"]
    mine = next((r["message"].get("id") for r in said if any(b.get("id") == call for b in _blocks(r))), None)
    if mine is None:
        raise Unknown("the call is not in the transcript yet")
    parts = [b for r in said if r["message"].get("id") == mine for b in _blocks(r)]
    return ("\n\n".join(b.get("text", "") for b in parts if b.get("type") == "text").strip(),
            len({b.get("id") for b in parts if b.get("type") == "tool_use"}))


def when_written(path: str, call: str, wait_s: float = WRITTEN_S) -> tuple[list[dict], str, int]:
    """(the turn so far, the text of the call's own message, how many calls that message made).

    The transcript is written beside the session's work, so the newest message can come a moment late. The text of a
    message is written before its calls, so once the call is there the text is too."""
    until = time.monotonic() + wait_s
    while True:
        turn = last_turn(path)
        try:
            return turn, *own_message(turn, call)
        except Unknown:
            if time.monotonic() > until:
                raise
        time.sleep(0.05)


def held_before(turn: list[dict]) -> bool:
    """Whether a check already held this turn, at a call like this one or at a normal end."""
    first = turn[0] if turn else {}
    text = json.dumps((first.get("message") or {}).get("content") or "")
    if first.get("isMeta") and "Stop hook feedback:" in text:
        return True
    return any((r.get("attachment") or {}).get("type") == "hook_additional_context"
               and (HELD in json.dumps(r["attachment"]) or r["attachment"].get("hookEvent") == "Stop")
               for r in turn if not is_tool_result(r))


def said_by(out: str, err: str, code: int) -> str:
    """What a Stop hook that ran to its end says to the session, "" for nothing, Unknown for an answer of another form."""
    if code == 2:
        return err.strip() or "a check refused the end and gave no reason"
    if code:
        raise Unknown(f"a check ended with exit code {code}")
    if not out.strip():
        return ""
    try:
        answer = json.loads(out)
        own = answer.get("hookSpecificOutput") or {}
    except (ValueError, AttributeError):
        raise Unknown("a check gave an answer that is no JSON object") from None
    if set(answer) - ANSWERED:
        raise Unknown("a check gave an answer that only Claude Code can carry out")
    parts = [answer.get("reason") if answer.get("decision") == "block" else None, own.get("additionalContext")]
    return "\n\n".join(p for p in parts if p)


def run(hooks: list[tuple[dict, dict]], event: dict) -> tuple[list[str], str]:
    """(what the hooks say to the session, why one of them could not be used or ""). All run at the same time, as at a
    normal end, and the words of one are kept when another breaks, since it may have recorded that it said them."""
    def one(entry: dict, env: dict) -> tuple[str, str]:
        try:
            r = subprocess.run(entry["command"], shell=True, input=json.dumps(event), capture_output=True, text=True,
                               cwd=event.get("cwd") or None, timeout=min(float(entry.get("timeout") or LONGEST_S), LONGEST_S),
                               env={**os.environ, **env})
            return said_by(r.stdout, r.stderr, r.returncode), ""
        except Unknown as e:
            return "", str(e)
        except (OSError, subprocess.SubprocessError) as e:
            return "", f"a check did not run to its end ({type(e).__name__})"
    if not hooks:
        return [], ""
    with ThreadPoolExecutor(len(hooks)) as pool:
        got = list(pool.map(lambda h: one(*h), hooks))
    return [t for t, _ in got if t], next((w for _, w in got if w), "")


def answer_of(call: dict) -> str:
    said = call.get("tool_response")
    return said if isinstance(said, str) else json.dumps(said, ensure_ascii=False)


def asked(event: dict, tool: str, when: str | None, accepted: str | None, beside: str | None = None,
          read: str | None = None) -> dict | None:
    """The call that asked for the end of the turn, None when none did or its tool did not accept it."""
    calls = event.get("tool_calls") or []
    call = next((c for c in calls if re.fullmatch(tool, str(c.get("tool_name")))
                 and (not when or (c.get("tool_input") or {}).get(when) in (True, "true"))), None)
    if call is None:
        return None
    if accepted and not re.search(accepted, answer_of(call)):
        return None
    for other in calls:
        if other is not call and not (beside and re.fullmatch(beside, str(other.get("tool_name")))):
            raise Unknown("another call stands in the same message")
        if other is not call and accepted and not re.search(accepted, answer_of(other)):
            raise Unknown("another call of the same message was not accepted")
        if read and re.search(read, answer_of(other)):
            raise Unknown("an answer holds something to read first")
    return call


def judge(event: dict, call: str, files: list[Path], plugins: list[Path] | None, home: Path) -> tuple[list[str], str]:
    """(what the checks say, why the turn must go on without them or ""). Both empty, and the turn may end."""
    path = event["transcript_path"]
    turn, text, calls = when_written(path, call)
    if calls != len(event["tool_calls"]):
        raise Unknown("the message made another call as well")
    if not text:
        raise Unknown("the message holds no text for the user")
    hooks = stop_hooks(files, plugins, home)
    if any(h.get("type") != "command" or not h.get("command") or set(h) - KNOWN for h, _ in hooks):
        raise Unknown("a check is of a kind that only Claude Code can run")
    ran = ran_last(path)
    if ran != len(hooks):
        raise Unknown(f"{len(hooks)} checks are known here and Claude Code ran {'none yet' if ran is None else ran}")
    stop = {k: v for k, v in event.items() if k != "tool_calls"}
    return run(hooks, {**stop, "hook_event_name": "Stop", "last_assistant_message": text,
                       "stop_hook_active": held_before(turn)})


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="end_turn", description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--tool", metavar="REGEX", required=True, help="the whole name of the tool whose call may end the turn")
    p.add_argument("--when", metavar="FIELD", help="a field of the tool's input that is true when the turn may end")
    p.add_argument("--accepted", metavar="REGEX", help="what the tool's answer holds when it did all it was asked")
    p.add_argument("--beside", metavar="REGEX", help="the tools whose calls may stand in the same message")
    p.add_argument("--read", metavar="REGEX", help="what an answer holds when the session has to read it first")
    p.add_argument("--settings", metavar="FILE", action="append", type=Path,
                   help="read the Stop hooks from this file instead of the usual ones (may be repeated)")
    p.add_argument("--plugin", metavar="FOLDER", action="append", type=Path,
                   help="with --settings, a plugin folder of the session (may be repeated)")
    a = p.parse_args(argv)
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    try:
        event = json.load(sys.stdin)
        call = asked(event, a.tool, a.when, a.accepted, a.beside, a.read)
        if call is None:
            return 0
        files = a.settings or settings_files(event.get("cwd") or ".", home)
        words, why = judge(event, call["tool_use_id"], files, (a.plugin or []) if a.settings else None, home)
    except Unknown as e:
        words, why = [], str(e)
    except Exception as e:  # noqa: BLE001 - whatever breaks here, the turn goes on and ends the normal way
        words, why = [], type(e).__name__
    if words:
        said = "\n\n".join([HELD, *words])
    elif why:
        said = f"The turn did not end with this call ({why}). End it as usual."
    else:
        print(json.dumps({"continue": False, "stopReason": ENDED}))
        return 0
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolBatch", "additionalContext": said}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
