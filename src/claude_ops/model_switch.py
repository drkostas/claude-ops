"""Switch the model or the effort level of a running Claude Code session, by typing Claude Code's own /model or
/effort command into it.

Claude Code takes a new model for a session that runs from its input line alone, so a supervisor that wants
one (a model's own limit is nearly used up, a session's work needs a smaller model) types what a person would
type. Three things make that more than one line sent to tmux.

- **It asks back.** A session with a conversation answers with a box, "Switch model?", whose first choice is
  "Yes, switch to <model>". On a busy machine it can take half a minute to appear. While it is open the
  session takes no message, so a box nobody answers holds the session. `model_box` reads it by its parts and
  their place at the very end of the screen, since a conversation about models can hold the same words.
- **It changes the default.** The model chosen that way is also saved as the default for every new session.
  `kept_defaults` puts the settings file's own values back.
- **It can ask for money.** A model outside the plan is offered against paid credits. That choice is the
  person's, so any question other than the model box is closed with Escape and never answered.

`switch_model` does all of it for one session in tmux and says what the screen showed. An answer that was not
seen is "unanswered", never a guess that it worked. Call it between turns: a command typed while Claude works
waits for the turn to end. Hold the session's own messages back while it runs when others write to it,
because the next one can arrive before the box does.

`switch_effort` does the same with /effort, which is a smaller matter. Claude Code takes that command in the middle
of a turn too, and the level counts from the next turn on. On its newer models (Opus and Sonnet from 5.5, Fable from
5.1, Haiku 5.5) it asks nothing back and the cached conversation stays, so nothing is read again. The level is saved
as the default for new sessions on that model, `max` excepted, and that is put back as well.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Mapping, NamedTuple

from . import accounts as _accounts
from . import chat as _chat
from . import frame as _frame
from . import inject as _inject
from . import update as _update

#: the settings file a typed /model saves the new default in
SETTINGS = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
#: the settings a typed /model changes
DEFAULTS = ("model", "modelSettings")
#: the settings a typed /effort changes: the level of the session's model, and in older versions one level for all of them
EFFORT_DEFAULTS = ("modelSettings", "effortLevel")
#: the levels /effort takes, the least first
EFFORTS = ("low", "medium", "high", "xhigh", "max")
#: how long the answer to /effort is waited for. No box comes before it
EFFORT_ANSWER_S = 20.0
#: the name of the hold one switch has on those settings, so two at once do not each keep the other's value
DEFAULTS_LOCK = "the default model in the settings file"
#: how long the settings are waited for, which is two whole switches
DEFAULTS_WAIT_S = 300.0
#: how long an answer is waited for: the box took up to half a minute on a loaded machine
ANSWER_S = 50.0
#: seconds between two looks at the screen
LOOK_S = 1.0
#: how often putting the default back is tried, and the seconds between two tries: another program that is in the
#: middle of its own write of the settings file is done long before the last one
PUT_TRIES, PUT_EVERY_S = 10, 0.3
#: how long a box may stay after its Enter before the key is pressed again
AGAIN_S = 10.0

#: the first line of Claude Code's box
BOX_HEAD = "switch model?"
#: the choice in it that switches, with or without its number
BOX_YES = re.compile(r"^(?:\d+\.\s*)?Yes, switch to (.+)$")
#: what the answer under a typed /model says, and the model it names
SET = re.compile(r"\bSet model to (.+)")
KEPT = re.compile(r"\bKept model as (.+)")
#: what /effort says when it took the level
EFFORT_SET = re.compile(r"^Set effort level to (\w+)")
#: the hint Claude Code draws at the right for a moment after a change, which joins the answer above it
EFFORT_HINT = re.compile(r"\s+\S \w+ · /effort$")
#: how many lines above the input line's rule the answer can stand in during a turn
BESIDE_THE_TURN = 3
#: words of a question or an answer about paying
CREDITS = re.compile(r"usage credits|extra usage", re.I)

SWITCHED, ALREADY = "switched", "already"
KEPT_OLD, CREDITS_ASKED, REFUSED = "kept", "credits", "refused"
ASKED, OTHER_BOX = "asked", "other_box"
BUSY, UNSENT, UNANSWERED, OWN = "busy", "unsent", "unanswered", "own_session"


class Switch(NamedTuple):
    """What came of one switch, of a model or of an effort level. `outcome` is one of

    - "switched", and "already" for a session that said it was on that model: the session runs on it now,
    - "kept": Claude Code said it stays on another model,
    - "credits": it asked for paid credits, which was refused,
    - "refused": it answered something else, such as a model it does not know,
    - "asked": it asked another question, which was closed,
    - "other_box": it asked about switching to another model, which was closed (or left, when it stood there before),
    - "busy": nothing was typed, because the session was not at an empty input line or somebody else held it,
    - "unsent": the command could not be typed,
    - "unanswered": it was typed and no answer was seen in time, so what model the session is on is not known,
    - "own_session": the session is the one this process runs in, whose turn cannot end while it waits here.

    `words` is the reason or the answer in Claude Code's own words. `default_lost` says why the default model of new
    sessions could not be put back after the switch, and is empty when it was. It changes nothing about `outcome`."""
    outcome: str
    words: str
    default_lost: str = ""

    @property
    def done(self) -> bool:
        return self.outcome in (SWITCHED, ALREADY)


def _lines(screen: str | None) -> list[str]:
    return [ln.replace("\xa0", " ").rstrip() for ln in (screen or "").splitlines() if ln.strip()]


def model_box(screen: str | None) -> dict | None:
    """The box "Switch model?" on a session's screen, or None when it is not open.

    {"to": the model it names, "yes": the index of the choice that switches, "cursor": the index the cursor is on,
    "choices": their text}. Its three parts have to stand in order, and its last line, "enter to
    confirm · esc to cancel", has to be the last line of the screen, because the box takes the input line's
    place. The same words above an input line are part of the conversation."""
    raw = _lines(screen)
    heads = [i for i in range(max(0, len(raw) - 15), len(raw)) if raw[i].strip().lower() == BOX_HEAD]
    if not heads:
        return None
    choices, cursor, end = _update._choices(raw, heads[-1] + 1)
    last = raw[-1].strip().lower()
    if end != len(raw) - 1 or not _update._CONFIRM_HINT.match(last) or "esc to cancel" not in last:
        return None
    named = [(i, BOX_YES.match(c)) for i, c in enumerate(choices)]
    named = [(i, m) for i, m in named if m]
    if not named or cursor is None:
        return None
    return {"to": named[0][1].group(1).strip(), "yes": named[0][0], "cursor": cursor, "choices": choices}


def model_answers(screen: str | None, command: str) -> list[str]:
    """Claude Code's answers to `command` on a session's screen, oldest first: for each place the command was sent, the
    lines under it that begin with "⎿". A command that has no answer yet, or that still stands in the input line,
    adds nothing. An answer that wraps is joined, up to the first blank line, since a tip can stand under it."""
    raw = [ln.replace("\xa0", " ").rstrip() for ln in (screen or "").splitlines()]
    out = []
    for i, ln in enumerate(raw):
        if ln.strip() != f"❯ {command}" or i + 1 >= len(raw) or not raw[i + 1].lstrip().startswith("⎿"):
            continue
        said = [raw[i + 1].lstrip()[1:].strip()]
        for more in raw[i + 2:]:
            if not more.startswith("     ") or more.lstrip().startswith("⎿"):
                break
            said.append(more.strip())
        out.append(" ".join(said))
    return out


def typed_line(screen: str | None, command: str) -> bool:
    """Whether `command` stands in the session's input line, not sent yet: its Enter never arrived."""
    raw = [ln.strip() for ln in _lines(screen)]
    at = _frame.input_line(raw)
    return at is not None and raw[at] == f"❯ {command}"


def read_answer(said: str, model: str) -> Switch:
    """What one answer means for a session that was to go to `model`."""
    now = SET.search(said)
    if now and _accounts.same_model(now.group(1), model):
        return Switch(SWITCHED, said)
    kept = KEPT.search(said)
    if kept:
        return Switch(ALREADY if _accounts.same_model(kept.group(1), model) else KEPT_OLD, said)
    return Switch(CREDITS_ASKED if CREDITS.search(said) else REFUSED, said)


def _read_settings(settings: Path) -> dict:
    try:
        found = json.loads(settings.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(found, dict):
        raise ValueError("it holds no JSON object")
    return found


class DefaultLost(Exception):
    """The settings could not be put back after a switch. `before` holds the settings file's values from before it, for
    `put_defaults` to try again with."""

    def __init__(self, words: str, before: dict):
        super().__init__(words)
        self.before = before


def put_defaults(before: dict, settings: Path = SETTINGS, *, only: str | None = None,
                 keys: tuple[str, ...] = DEFAULTS) -> bool:
    """Write the settings a typed /model changes (DEFAULTS) back as they are in `before`, and say whether anything had to
    be written. `only` and `keys` are as in `kept_defaults`, which calls this. Raises ValueError or OSError when the file
    cannot be read or written."""
    settings = Path(settings)
    now = _read_settings(settings)
    changed = [k for k in keys if now.get(k) != before.get(k) or (k in now) != (k in before)]
    theirs = (only and now.get("model") != before.get("model")
              and not _accounts.same_model(str(now.get("model") or ""), only))
    if not changed or theirs:
        return False
    for k in changed:
        if k in before:
            now[k] = before[k]
        else:
            now.pop(k, None)
    _write_settings(settings, now)
    return True


@contextmanager
def kept_defaults(settings: Path = SETTINGS, *, only: str | None = None, keys: tuple[str, ...] = DEFAULTS,
                  wait: float = DEFAULTS_WAIT_S, sleep: Callable[[float], None] = time.sleep) -> Iterator[bool]:
    """Keep the default model of new sessions as it is while sessions are switched: on the way out the settings a typed
    /model changes (DEFAULTS) are written back as they were on the way in. Yields True, or False when another
    process still held them after `wait` seconds, and then nothing is kept.

    `only` names the model being switched to. A default that became another model than that was chosen by somebody
    else in the meantime, and it is left alone. `keys` are the settings kept, EFFORT_DEFAULTS around `switch_effort`, so a
    model somebody chose for new sessions while an effort level was typed stays. Every other setting is left as it is found at the end, so a change made while
    this ran is never undone. The file is replaced in one step and keeps its mode, and a link to it stays a link.

    Raises ValueError or OSError on the way in when the file cannot be read, because what cannot be read
    cannot be put back, and then nothing was switched. Raises DefaultLost on the way out, when the file could not
    be read or written in PUT_TRIES tries, and then what was switched stays switched. To switch several sessions at once, hold this around all of them and give each
    `switch_model` settings=None."""
    with _inject.input_lock(DEFAULTS_LOCK, wait=wait) as held:
        if not held:
            yield False
            return
        settings = Path(settings)
        before = _read_settings(settings)
        try:
            yield True
        finally:
            for left in reversed(range(PUT_TRIES)):
                try:
                    put_defaults(before, settings, only=only, keys=keys)
                    break
                except (ValueError, OSError) as e:
                    if not left:
                        raise DefaultLost(f"the defaults of new sessions could not be put back ({e})", before) from e
                    sleep(PUT_EVERY_S)


def _write_settings(settings: Path, values: dict) -> None:
    real = settings.resolve()
    fd, tmp = tempfile.mkstemp(prefix=".settings-", dir=real.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(values, indent=2, ensure_ascii=False) + "\n")
        os.chmod(tmp, real.stat().st_mode & 0o777)
        os.replace(tmp, real)
    except BaseException:
        os.unlink(tmp)
        raise


def switch_model(session: str, model: str, *, settings: Path | None = SETTINGS,
                 ready: Callable[[], tuple[bool, str]] | None = None, close_other: bool = False,
                 answer_s: float = ANSWER_S, env: Mapping[str, str] | None = None,
                 screen: Callable[[], str | None] | None = None,
                 press: Callable[[str], tuple[bool, str]] | None = None,
                 send: Callable[[str], tuple[bool, str]] | None = None,
                 own: Callable[[], str | None] | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> Switch:
    """Put the Claude Code session in tmux session `session` on `model` (an id such as "claude-sonnet-5-6"), and say what
    the session answered (`Switch`).

    It types `/model <model>` onto an empty input line, waits up to `answer_s` seconds for the box or the
    answer, and confirms only a box that names `model`. A box for another model, a question about paid credits
    and any other question are closed with Escape. A command whose Enter never arrived is sent again. The session's
    input line is held throughout, so no other sender types into the box.

    What an earlier run left behind is finished first: the command standing in the input line, or a box that
    names `model`. A box for another model that stood there before is somebody's open question. It is left, unless
    `close_other` says to close it.

    A settings file that cannot be read before the switch stops it, as "busy". What fails afterwards leaves the outcome
    as it is and is said in `default_lost`, and `put_defaults` can try that part again.

    `ready` is asked just before the command is typed, under the same hold, for what the screen cannot say, such as
    whether the turn has ended (`update.ready` with `background_ok=True`). `settings` is the file whose
    default model is kept (`kept_defaults`), or None when the caller keeps it. The other arguments stand in for tmux
    and the clock in a test."""
    screen = screen or (lambda: _update.screen_of("tmux", session, env=env))
    press = press or (lambda key: _inject.press(session, key, env=env))
    send = send or (lambda text: _inject.send_tmux(session, text, True, env=env))
    own = own or (lambda: _chat.pane_owner(os.getpid(), env=env))
    if own() == session:
        return Switch(OWN, "this process runs inside that session, whose turn cannot end while it waits here")
    go = lambda: _guarded(lambda press, send: _type_and_read(  # noqa: E731
        session, model, ready, close_other, answer_s, screen, press, send, sleep, clock), press, send)
    return _with_defaults(go, settings, model, DEFAULTS, sleep)


def _with_defaults(go: Callable[[], Switch], settings: Path | None, only: str | None, keys: tuple[str, ...], sleep) -> Switch:
    """`go`, one switch, with the defaults of new sessions kept around it (`kept_defaults`), or as it is without a file."""
    if settings is None:
        return go()
    read, got = False, None
    try:
        with kept_defaults(settings, only=only, keys=keys, sleep=sleep) as kept:
            read = True
            got = go() if kept else Switch(BUSY, "another switch still holds the defaults in the settings file")
    except DefaultLost as e:
        if got is None:
            raise
        return got._replace(default_lost=str(e))
    except (ValueError, OSError) as e:
        if read:
            raise
        return Switch(BUSY, f"the settings file could not be read, so its defaults could not be kept ({e})")
    return got


def _guarded(work: Callable[..., Switch], press, send) -> Switch:
    """`work(press, send)`, with an error of tmux said as what it leaves unknown: nothing was typed when no key and no
    command had gone out, and from the first one on what the session runs on is not known."""
    gone: list[str] = []

    def out(act):
        def run(what):
            gone.append(what)
            return act(what)
        return run

    try:
        return work(out(press), out(send))
    except (OSError, subprocess.SubprocessError) as e:
        if not gone:
            return Switch(UNSENT, f"it failed before anything was typed ({e})")
        return Switch(UNANSWERED, f"it failed after {gone[0]} was sent, so the answer was not read ({e})")


def _type_and_read(session, model, ready, close_other, answer_s, screen, press, send, sleep, clock) -> Switch:
    command = f"/model {model}"
    with _inject.input_lock(session, wait=5) as held:
        if not held:
            return Switch(BUSY, _inject.HELD)
        seen = screen()
        box = model_box(seen)
        before = 0
        if box is not None and not _accounts.same_model(box["to"], model):
            if close_other:
                press("Escape")
                return Switch(OTHER_BOX, f"it asked whether to switch to {box['to']}, and that was closed")
            return Switch(OTHER_BOX, f"it already asks whether to switch to {box['to']}, and that was left open")
        if box is None and not typed_line(seen, command):
            ok, why = _update.empty_prompt(seen)
            if ok and ready is not None:
                ok, why = ready()
            if not ok:
                return Switch(BUSY, why)
            before = len(model_answers(seen, command))
            ok, why = send(command)
            if not ok:
                return Switch(UNSENT, why)
        elif box is None:
            before = len(model_answers(seen, command))
            press("Enter")
        found = _wait_for(screen, command, before, answer_s, sleep, clock)
        if found is None and typed_line(screen(), command):
            press("Enter")
            found = _wait_for(screen, command, before, answer_s, sleep, clock)
        if found is None:
            return Switch(UNANSWERED, f"no answer to {command} was seen in {answer_s:.0f} s")
        kind, what = found
        if kind == "answer":
            return read_answer(what, model)
        if kind == "asks":
            press("Escape")
            return Switch(CREDITS_ASKED if CREDITS.search(what) else ASKED, f"it asked something else, and that was closed: {what}")
        return _confirm(model, command, before, answer_s, screen, press, sleep, clock)


def _wait_for(screen, command, before, seconds, sleep, clock) -> tuple[str, str] | None:
    """The first of these the screen shows: ("box", the model it names), ("answer", its words) for an answer more than
    the `before` that were there, or ("asks", its last lines) for another question, seen on two looks in a row so
    that a box drawn half way is not taken for one."""
    end, asked = clock() + seconds, 0
    while True:
        seen = screen()
        box = model_box(seen)
        if box is not None:
            return "box", box["to"]
        answers = model_answers(seen, command)
        if len(answers) > before:
            return "answer", answers[-1]
        asked = asked + 1 if _update.empty_prompt(seen)[1] == _update.ASKING else 0
        if asked >= 2:
            return "asks", " / ".join(ln.strip() for ln in _lines(seen)[-6:])[:300]
        if clock() >= end:
            return None
        sleep(LOOK_S)


def _confirm(model, command, before, seconds, screen, press, sleep, clock) -> Switch:
    """Choose "Yes" in the open box and read the answer. Enter is pressed only on a screen whose cursor was just seen
    on that choice, in a box that names `model`, and once more when the box is still open after AGAIN_S."""
    end, pressed_at, presses = clock() + seconds, None, 0
    while True:
        seen = screen()
        box = model_box(seen)
        if box is None:
            answers = model_answers(seen, command)
            if len(answers) > before:
                return read_answer(answers[-1], model)
        elif not _accounts.same_model(box["to"], model):
            press("Escape")
            return Switch(OTHER_BOX, f"it asked whether to switch to {box['to']}, and that was closed")
        elif box["cursor"] != box["yes"]:
            press("Down" if box["cursor"] < box["yes"] else "Up")
        elif pressed_at is None or (presses < 2 and clock() - pressed_at >= AGAIN_S):
            press("Enter")
            pressed_at, presses = clock(), presses + 1
        if clock() >= end:
            return Switch(UNANSWERED, "the box was answered, and what the session said after it was not seen"
                          if box is None else "the box did not close after its Enter" if presses else
                          "the cursor in the box did not reach the choice that switches, so nothing was chosen")
        sleep(LOOK_S)


def effort_answers(screen: str | None, command: str) -> list[str]:
    """Claude Code's answers to an /effort `command` on a session's screen, oldest first. Between turns an answer stands
    under the command, as /model's does. During a turn the command leaves no trace in the conversation, and the
    answer stands for some seconds on a line of its own right above the input line (`_beside_the_turn`)."""
    return [EFFORT_HINT.sub("", a) for a in model_answers(screen, command)] + _beside_the_turn(screen)


def _beside_the_turn(screen: str | None) -> list[str]:
    raw = _lines(screen)
    at = _frame.input_line([ln.strip() for ln in raw])
    return [ln.strip() for ln in raw[max(0, at - 1 - BESIDE_THE_TURN):at - 1] if EFFORT_SET.match(ln.strip())] if at else []


def read_effort(said: str, level: str) -> Switch:
    """What one answer means for a session that was to run at `level`."""
    now = EFFORT_SET.match(said)
    return Switch(SWITCHED if now and now.group(1).lower() == level else REFUSED, said)


def switch_effort(session: str, level: str, *, settings: Path | None = SETTINGS,
                  ready: Callable[[], tuple[bool, str]] | None = None, answer_s: float = EFFORT_ANSWER_S,
                  env: Mapping[str, str] | None = None, screen: Callable[[], str | None] | None = None,
                  press: Callable[[str], tuple[bool, str]] | None = None,
                  send: Callable[[str], tuple[bool, str]] | None = None,
                  sleep: Callable[[float], None] = time.sleep,
                  clock: Callable[[], float] = time.monotonic) -> Switch:
    """Put the Claude Code session in tmux session `session` on the effort level `level` (one of EFFORTS), and say what the
    session answered (`Switch`, whose outcomes are "switched", "already", "refused", "asked", "busy", "unsent" and
    "unanswered" here).

    It types `/effort <level>` onto an empty input line and reads the answer. The session may be in the middle of a
    turn, its own turn included. Then "switched" means that the next turn runs at `level`, and the answers left in this
    one stay on the old level. A question is closed with Escape and never answered: Claude Code asks one before a change
    that would make a model read the whole conversation again. A command whose Enter never arrived is sent again.

    `settings` is the file whose level for new sessions is kept (`kept_defaults` with EFFORT_DEFAULTS), or None when the
    caller keeps it. `ready` and the other arguments are as in `switch_model`."""
    if level not in EFFORTS:
        raise ValueError(f"an effort level is one of {', '.join(EFFORTS)}, not {level!r}")
    screen = screen or (lambda: _update.screen_of("tmux", session, env=env))
    press = press or (lambda key: _inject.press(session, key, env=env))
    send = send or (lambda text: _inject.send_tmux(session, text, True, env=env))
    go = lambda: _guarded(lambda press, send: _type_effort(  # noqa: E731
        session, level, ready, answer_s, screen, press, send, sleep, clock), press, send)
    return _with_defaults(go, settings, None, EFFORT_DEFAULTS, sleep)


def _type_effort(session, level, ready, answer_s, screen, press, send, sleep, clock) -> Switch:
    command = f"/effort {level}"
    with _inject.input_lock(session, wait=5) as held:
        if not held:
            return Switch(BUSY, _inject.HELD)
        seen = screen()
        before = len(effort_answers(seen, command))
        just = [a for a in _beside_the_turn(seen) if read_effort(a, level).done]
        if just:
            return Switch(ALREADY, just[-1])            # said a moment ago, and the same answer again could not be told from it
        if typed_line(seen, command):
            press("Enter")
        else:
            ok, why = _update.empty_prompt(seen)
            if ok and ready is not None:
                ok, why = ready()
            if not ok:
                return Switch(BUSY, why)
            ok, why = send(command)
            if not ok:
                return Switch(UNSENT, why)
        for again in (True, False):
            end, asked = clock() + answer_s, 0
            while clock() < end:
                seen = screen()
                answers = effort_answers(seen, command)
                if len(answers) > before:
                    return read_effort(answers[-1], level)
                before = len(answers)               # an older answer beside the turn has gone, so the next one is new
                asked = asked + 1 if _update.empty_prompt(seen)[1] == _update.ASKING else 0
                if asked >= 2:
                    press("Escape")
                    words = " / ".join(ln.strip() for ln in _lines(seen)[-6:])[:300]
                    return Switch(ASKED, f"it asked something, and that was closed: {words}")
                sleep(LOOK_S)
            if not (again and typed_line(screen(), command)):
                break
            press("Enter")
        return Switch(UNANSWERED, f"no answer to {command} was seen in {answer_s:.0f} s")
