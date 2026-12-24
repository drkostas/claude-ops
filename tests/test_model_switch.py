"""A session's model or effort level switched by typing into it: the box, the answers, and what must never be pressed.

The screens are the shapes Claude Code 2.1.355 draws.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import time

import pytest

from claude_ops import model_switch as ms
from claude_ops import update as cu

RULE = "─" * 120
STATUS = "  ⏵⏵ bypass permissions on (shift+tab to cycle)"
WANT = "claude-sonnet-5-6"
CMD = f"/model {WANT}"
SET = "Set model to Sonnet 5.6 and saved as your default for new sessions"


def prompt(*above: str, line: str = "❯ ") -> str:
    return "\n".join(["⏺ ok", "✻ Cogitated for 3s", *above, RULE, line, RULE, STATUS]) + "\n"


def said(answer: str, command: str = CMD) -> list[str]:
    """A sent command and its answer, with the no-break space Claude Code puts after the mark."""
    return [f"❯ {command}", f"  ⎿ \xa0{answer}"]


def box(to: str = "Sonnet 5.6", *, on: int = 0) -> str:
    mark = lambda i: "❯ " if on == i else "  "
    return "\n".join(["⏺ ok", "▔" * 120, "  Switch model?", "  Your next response will be slower and use more tokens", "",
                      f"  This conversation is cached for the current model. Switching to {to} means the full history gets re-read.",
                      "", f"  {mark(0)}1. Yes, switch to {to}", f"  {mark(1)}2. No, go back", "",
                      "  enter to confirm · esc to cancel"])


CREDIT = "\n".join(["▔" * 120, "  Fable 5.2 is not in your plan", "  Turn on usage credits to use it",
                    "  ❯ 1. Turn on usage credits", "    2. Not now", "  enter to confirm · esc to cancel"])


class Session:
    """A pretend session. `after` maps what reaches it (the typed command, a key) to the screens it then shows, one a
    look, the last one staying. A list of such lists is used up one use at a time."""

    def __init__(self, first: str, **after):
        self.now, self.after, self.pressed, self.typed, self.t = [first], after, [], [], 0.0

    def screen(self):
        return self.now.pop(0) if len(self.now) > 1 else self.now[0]

    def _then(self, what):
        got = self.after.get(what)
        if got:
            self.now = list(got.pop(0) if isinstance(got[0], list) else got)

    def press(self, key):
        self.pressed.append(key)
        self._then(key)
        return True, ""

    def send(self, text):
        self.typed.append(text)
        self._then("typed")
        return True, ""

    def sleep(self, s):
        self.t += s

    def switch(self, model=WANT, **kw):
        kw.setdefault("settings", None)
        kw.setdefault("own", lambda: "another")
        return ms.switch_model("work", model, screen=self.screen, press=self.press, send=self.send,
                               sleep=self.sleep, clock=lambda: self.t, **kw)


# ------------------------------------------------------------------ reading

def test_the_box_is_read():
    assert ms.model_box(box()) == {"to": "Sonnet 5.6", "yes": 0, "cursor": 0,
                                   "choices": ["1. Yes, switch to Sonnet 5.6", "2. No, go back"]}
    assert ms.model_box(box(on=1))["cursor"] == 1


def test_the_box_s_words_in_a_conversation_are_no_box():
    """A session that printed the box, or a box half drawn, asks nothing."""
    assert ms.model_box(box() + "\n" + prompt()) is None
    assert ms.model_box(box().rsplit("\n", 1)[0]) is None
    assert ms.model_box(prompt("  Switch model?", "  1. Yes, switch to Sonnet 5.6")) is None
    assert ms.model_box(CREDIT) is None
    assert ms.model_box(box().replace("❯", " ")) is None
    assert ms.model_box(None) is None and ms.model_box("") is None


def test_the_answers_are_read_in_order():
    screen = prompt(*said("Kept model as Haiku 5.5"), *said(SET))
    assert ms.model_answers(screen, CMD) == ["Kept model as Haiku 5.5", SET]
    assert ms.model_answers(prompt(f"❯ {CMD}"), CMD) == []
    assert ms.model_answers(prompt(*said(SET, "/model claude-opus-5-6")), CMD) == []
    tip = prompt(*said(SET), "", " " * 40 + "a tip about the terminal, set at the right")
    assert ms.model_answers(tip, CMD) == [SET]
    long = prompt(f"❯ {CMD}", "  ⎿ \xa0Set model to Sonnet 5.6 for this session only · couldn't confirm it",
                  "     was saved as your default")
    assert ms.model_answers(long, CMD) == ["Set model to Sonnet 5.6 for this session only · couldn't confirm it "
                                           "was saved as your default"]


@pytest.mark.parametrize("words, outcome", [
    (SET, "switched"),
    ("Set model to `Sonnet 5.6` for this session only · couldn't confirm it was saved", "switched"),
    ("Kept model as Sonnet 5.6", "already"),
    ("Kept model as Haiku 5.5", "kept"),
    ("Set model to Opus 5.6 and saved as your default for new sessions", "refused"),
    ("Sonnet 5.6 needs extra usage", "credits"),
    ("Model 'claude-sonnet-5-6' not found", "refused"),
])
def test_what_an_answer_means(words, outcome):
    got = ms.read_answer(words, WANT)
    assert got == (outcome, words, "") and got.done == (outcome in ("switched", "already"))


# ------------------------------------------------------------------ switching

def test_a_switch_through_the_box():
    s = Session(prompt(), typed=[prompt(f"❯ {CMD}"), prompt(f"❯ {CMD}"), box()], Enter=[box(), prompt(*said(SET))])
    assert s.switch() == ("switched", SET, "")
    assert s.typed == [CMD] and s.pressed == ["Enter"]


def test_a_switch_with_no_box():
    s = Session(prompt(), typed=[prompt(*said(SET))])
    assert s.switch().done and s.pressed == []


def test_an_older_answer_is_not_this_one():
    """The answer to an earlier try stands on the screen while the box is still coming."""
    old = said(SET)
    s = Session(prompt(*old), typed=[prompt(*old, f"❯ {CMD}")] * 3 + [box()],
                Enter=[prompt(*old, *said("Kept model as Haiku 5.5"))])
    assert s.switch() == ("kept", "Kept model as Haiku 5.5", "")


def test_a_box_for_another_model_is_closed_and_never_confirmed():
    s = Session(prompt(), typed=[box("Opus 5.6")], Escape=[prompt(*said("Kept model as Haiku 5.5"))])
    assert s.switch().outcome == "other_box" and s.pressed == ["Escape"]


def test_somebody_s_open_box_is_left_unless_asked():
    s = Session(box("Opus 5.6"))
    assert s.switch().outcome == "other_box" and s.pressed == [] and s.typed == []
    assert s.switch(close_other=True).outcome == "other_box" and s.pressed == ["Escape"] and s.typed == []


def test_paid_credits_are_refused():
    s = Session(prompt(), typed=[CREDIT])
    got = s.switch("claude-fable-5-2")
    assert got.outcome == "credits" and s.pressed == ["Escape"] and not got.done


def test_another_question_is_closed():
    asks = "\n".join(["⏺ ok", "  Something new", "  ❯ 1. Yes", "    2. No", "  enter to confirm · esc to cancel"])
    s = Session(prompt(), typed=[asks])
    assert s.switch().outcome == "asked" and s.pressed == ["Escape"]


def test_a_box_drawn_half_way_is_waited_for():
    """One look at a dialog that is not the box yet presses nothing."""
    half = "\n".join(box().splitlines()[:3] + ["  ❯ 1. Yes, swi", "  enter to confirm · esc to cancel"])
    assert cu.empty_prompt(half)[1] == cu.ASKING and ms.model_box(half) is None
    s = Session(prompt(), typed=[half, box()], Enter=[prompt(*said(SET))])
    assert s.switch().done and s.pressed == ["Enter"]


def test_the_cursor_is_moved_before_enter():
    s = Session(prompt(), typed=[box(on=1)], Up=[box(on=0)], Enter=[prompt(*said(SET))])
    assert s.switch().done and s.pressed == ["Up", "Enter"]


def test_a_box_with_no_cursor_gets_no_enter():
    s = Session(prompt(), typed=[box().replace("❯", " ")])
    assert s.switch().outcome == "asked" and s.pressed == ["Escape"]
    s = Session(prompt(), typed=[box(on=1)])
    got = s.switch()
    assert got.outcome == "unanswered" and "nothing was chosen" in got.words and set(s.pressed) == {"Up"}


def test_a_lost_enter_is_sent_again():
    held = prompt(line=f"❯ {CMD}")
    s = Session(prompt(), typed=[held], Enter=[[box()], [prompt(*said(SET))]])
    assert s.switch().done and s.typed == [CMD] and s.pressed == ["Enter", "Enter"]


def test_a_box_that_missed_its_enter_gets_one_more_and_no_third():
    s = Session(prompt(), typed=[box()], Enter=[[box()], [prompt(*said(SET))]])
    assert s.switch().done and s.pressed == ["Enter", "Enter"]
    s = Session(prompt(), typed=[box()])
    assert s.switch() == ("unanswered", "the box did not close after its Enter", "") and s.pressed == ["Enter", "Enter"]


def test_what_an_earlier_run_left_is_finished():
    s = Session(box(), Enter=[prompt(*said(SET))])
    assert s.switch().done and s.typed == [] and s.pressed == ["Enter"]
    s = Session(prompt(line=f"❯ {CMD}"), Enter=[prompt(*said(SET))])
    assert s.switch().done and s.typed == [] and s.pressed == ["Enter"]


def test_no_answer_is_said_as_no_answer():
    s = Session(prompt(), typed=[prompt(f"❯ {CMD}")])
    got = s.switch(answer_s=20)
    assert got.outcome == "unanswered" and not got.done and s.pressed == [] and 20 <= s.t < 25


def test_nothing_is_typed_into_a_session_that_is_not_free():
    for screen in (prompt(line="❯ a message half typed"), CREDIT, "", None):
        s = Session(screen)
        assert s.switch().outcome == "busy" and s.typed == [] and s.pressed == []
    s = Session(prompt())
    assert s.switch(ready=lambda: (False, "it is working")) == ("busy", "it is working", "") and s.typed == []


def test_a_session_never_switches_itself():
    s = Session(prompt())
    assert s.switch(own=lambda: "work").outcome == "own_session" and s.typed == []


def test_a_line_another_sender_holds_gets_nothing(monkeypatch):
    import threading
    monkeypatch.setattr(ms._inject, "LOCK_WAIT", 0.1)
    held, free = threading.Event(), threading.Event()

    def hold():
        with ms._inject.input_lock("work"):
            held.set()
            free.wait(20)

    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    try:
        s = Session(prompt())
        assert s.switch() == ("busy", ms._inject.HELD, "") and s.typed == []
    finally:
        free.set()
        t.join()


# ------------------------------------------------------------------ the default model

def _file(tmp_path, values):
    f = tmp_path / "settings.json"
    f.write_text(json.dumps(values), encoding="utf-8")
    f.chmod(0o600)
    return f


def test_the_default_is_put_back_and_nothing_else(tmp_path):
    f = _file(tmp_path, {"model": "sonnet", "env": {"A": "1"}, "name": "Ελλάδα"})

    class Saves(Session):
        def press(self, key):
            now = json.loads(f.read_text(encoding="utf-8"))
            now.update({"model": WANT, "modelSettings": {WANT: {"effortLevel": "high"}}, "hooks": {"added": "meanwhile"}})
            f.write_text(json.dumps(now), encoding="utf-8")
            return super().press(key)

    s = Saves(prompt(), typed=[box()], Enter=[prompt(*said(SET))])
    assert s.switch(settings=f).done
    assert json.loads(f.read_text(encoding="utf-8")) == {"model": "sonnet", "env": {"A": "1"}, "name": "Ελλάδα",
                                                         "hooks": {"added": "meanwhile"}}
    assert f.stat().st_mode & 0o777 == 0o600 and [p.name for p in tmp_path.glob(".settings-*")] == []


def test_a_default_that_was_not_there_goes_again(tmp_path):
    f = _file(tmp_path, {"env": {}})
    with ms.kept_defaults(f):
        f.write_text(json.dumps({"env": {}, "model": WANT}))
    assert json.loads(f.read_text()) == {"env": {}}


def test_a_default_somebody_else_chose_is_left(tmp_path):
    f = _file(tmp_path, {"model": "sonnet"})
    with ms.kept_defaults(f, only=WANT):
        f.write_text(json.dumps({"model": "claude-opus-5-6"}))
    assert json.loads(f.read_text()) == {"model": "claude-opus-5-6"}


def test_a_file_nothing_changed_is_not_written(tmp_path):
    f = _file(tmp_path, {"model": "sonnet"})
    was = f.stat().st_mtime_ns, f.stat().st_ino
    with ms.kept_defaults(f):
        pass
    assert (f.stat().st_mtime_ns, f.stat().st_ino) == was


def test_a_link_to_the_settings_stays_a_link(tmp_path):
    f = _file(tmp_path, {"model": "sonnet"})
    link = tmp_path / "link.json"
    link.symlink_to(f)
    with ms.kept_defaults(link):
        f.write_text(json.dumps({"model": WANT}))
    assert link.is_symlink() and json.loads(f.read_text()) == {"model": "sonnet"}


def test_a_file_that_cannot_be_read_stops_the_switch(tmp_path):
    f = tmp_path / "settings.json"
    f.write_text("{ not json")
    s = Session(prompt())
    assert s.switch(settings=f).outcome == "busy" and s.typed == [] and f.read_text() == "{ not json"


class Torn(Session):
    """A session whose settings file another program is writing when it answers: `f` holds half a file after the Enter,
    and the whole one again once `after_s` seconds have passed."""

    def __init__(self, f, whole: str, after_s: float, **kw):
        super().__init__(prompt(), typed=[box()], Enter=[prompt(*said(SET))], **kw)
        self.f, self.whole, self.until, self.after_s = f, whole, None, after_s

    def press(self, key):
        self.f.write_text(self.whole[:12])
        self.until = self.t + self.after_s
        return super().press(key)

    def sleep(self, s):
        super().sleep(s)
        if self.until is not None and self.t >= self.until:
            self.f.write_text(self.whole)
            self.until = None


def test_a_file_unreadable_at_the_end_leaves_the_switch_as_it_is(tmp_path):
    """The session moved. Only the default of new sessions could not be put back, and that is said beside it, with what
    to put back."""
    f = _file(tmp_path, {"model": "opus"})
    got = Torn(f, json.dumps({"model": WANT}), 1e9).switch(settings=f)
    assert got[:2] == ("switched", SET) and got.done
    assert "could not be put back" in got.default_lost
    f.write_text(json.dumps({"model": WANT}))
    with pytest.raises(ms.DefaultLost) as lost:
        with ms.kept_defaults(f, sleep=lambda s: None):
            f.write_text("{")
    assert lost.value.before == {"model": WANT}
    f.write_text(json.dumps({"model": "haiku", "theme": "dark"}))
    assert ms.put_defaults({"model": "opus", "theme": "light"}, f) is True
    assert json.loads(f.read_text()) == {"model": "opus", "theme": "dark"}
    assert ms.put_defaults({"model": "opus"}, f) is False


def test_a_file_another_program_is_writing_is_waited_for(tmp_path):
    """The write ends two and a half seconds after the Enter, which is after the answer was read (one second) and before the
    last try at the file."""
    f = _file(tmp_path, {"model": "opus", "theme": "dark"})
    got = Torn(f, json.dumps({"model": WANT, "theme": "light"}), 2.5).switch(settings=f)
    assert got == ("switched", SET, "")
    assert json.loads(f.read_text()) == {"model": "opus", "theme": "light"}


@pytest.mark.parametrize("error", [FileNotFoundError("tmux"), subprocess.TimeoutExpired("tmux", 5)])
def test_an_error_of_tmux_says_what_it_leaves_unknown(tmp_path, error):
    """Before anything went out the session is as it was. From the command on, the model it runs on is not known. The
    settings file was read and is put back all the same, and it is never blamed."""
    f = _file(tmp_path, {"model": "opus"})

    class NoTmux(Session):
        def send(self, text):
            super().send(text)
            f.write_text(json.dumps({"model": WANT}))
            raise error

        def screen(self):
            if self.now[0] is None:
                raise error
            return super().screen()

    got = NoTmux(prompt()).switch(settings=f)
    assert got.outcome == "unanswered" and CMD in got.words and "settings" not in got.words and not got.default_lost
    assert json.loads(f.read_text()) == {"model": "opus"}
    s = NoTmux(None)
    got = s.switch(settings=f)
    assert got.outcome == "unsent" and s.typed == [] and "settings" not in got.words
    s = NoTmux(prompt(), typed=[box()], Enter=[None])
    s.send = lambda text: Session.send(s, text)
    assert s.switch(settings=f).outcome == "unanswered" and s.pressed == ["Enter"]


def test_a_fault_inside_the_switch_is_not_the_file_s(tmp_path):
    """An error that is neither tmux's nor the file's is the caller's to see."""
    def broken():
        raise ValueError("the caller's own check")
    with pytest.raises(ValueError, match="own check"):
        Session(prompt()).switch(settings=_file(tmp_path, {"model": "opus"}), ready=broken)


# ------------------------------------------------------------------ a real tmux

FAKE = textwrap.dedent('''
    import json, sys, termios, tty
    settings = sys.argv[1]
    RULE = "─" * 80
    said = []
    def draw(*body):
        sys.stdout.write("\\x1b[2J\\x1b[H" + "\\r\\n".join(body)); sys.stdout.flush()
    def prompt(line=""):
        draw("⏺ ok", *said, RULE, "❯ " + line, RULE, "  ⏵⏵ bypass permissions on")
    def box():
        draw("⏺ ok", "▔" * 80, "  Switch model?", "  This conversation is cached for the current model.",
             "  ❯ 1. Yes, switch to Sonnet 5.6", "    2. No, go back", "", "  enter to confirm · esc to cancel")
    tty.setraw(sys.stdin.fileno())
    line, asking = "", False
    prompt()
    while True:
        ch = sys.stdin.read(1)
        if asking and ch in "\\r\\x1b":
            said += ["❯ " + line, "  ⎿ \\xa0" + ("Set model to Sonnet 5.6 and saved as your default for new sessions"
                                                if ch == "\\r" else "Kept model as Haiku 5.5")]
            if ch == "\\r":
                json.dump({"model": "claude-sonnet-5-6"}, open(settings, "w"))
            line, asking = "", False
            prompt()
        elif ch == "\\r":
            asking = True
            box()
        elif not asking:
            line += ch
            prompt(line)
''')


# ------------------------------------------------------------------ the effort level

EFF = "/effort high"
TOOK = "Set effort level to high (saved as your default for new sessions): Comprehensive implementation with testing"


def turn(*beside: str) -> str:
    """A session in the middle of a turn, its input line free. `beside` stands right above the input line's rule."""
    return "\n".join(["❯ Build it", "✻ Whisking… (12s · thinking)", "  ⎿  Tip: Use /color", *(f"  {b}" for b in beside),
                      RULE, "❯ ", RULE, STATUS + " · esc to interrupt"]) + "\n"


def effort(s: Session, level: str = "high", **kw):
    kw.setdefault("settings", None)
    return ms.switch_effort("work", level, screen=s.screen, press=s.press, send=s.send, sleep=s.sleep, clock=lambda: s.t, **kw)


def test_an_effort_level_between_turns():
    hint = prompt(*said(TOOK, EFF), " " * 100 + "● high · /effort")
    s = Session(prompt(), typed=[prompt(f"❯ {EFF}"), hint])
    assert effort(s) == ("switched", TOOK, "") and s.typed == [EFF] and s.pressed == []


def test_an_effort_level_in_the_middle_of_a_turn():
    s = Session(turn(), typed=[turn(), turn(TOOK), turn()])
    assert effort(s) == ("switched", TOOK, "") and s.typed == [EFF] and s.pressed == []


def test_an_older_answer_is_not_this_one_s():
    old = prompt(*said(TOOK, EFF))
    s = Session(old, typed=[old, prompt(*said(TOOK, EFF), *said(TOOK, EFF))])
    assert effort(s).done and s.t == ms.LOOK_S
    assert effort(Session(old, typed=[old])).outcome == "unanswered"
    # another level's answer still stands beside the turn, goes, and this one comes
    low = TOOK.replace("high", "low")
    s = Session(turn(low), typed=[turn(low), turn(), turn(TOOK)])
    assert effort(s) == ("switched", TOOK, "")


def test_a_level_it_took_a_moment_ago_is_not_typed_again():
    s = Session(turn(TOOK))
    assert effort(s) == ("already", TOOK, "") and effort(s).done and s.typed == []


@pytest.mark.parametrize("words, outcome", [
    (TOOK, "switched"),
    ("Set effort level to low (saved as your default for new sessions): Quick", "refused"),
    ("Unknown option: high. Options: low, medium", "refused"),
    ("Not applied: Set effort level to high is overridden by CLAUDE_CODE_EFFORT_LEVEL", "refused"),
])
def test_what_an_answer_to_effort_means(words, outcome):
    s = Session(prompt(), typed=[prompt(*said(words, EFF))])
    assert effort(s) == (outcome, words, "")


def test_the_words_of_an_answer_in_a_conversation_are_no_answer():
    prose = turn().replace("❯ Build it", f"⏺ It printed\n  {TOOK}\n  and more\n❯ Build it")
    assert ms.effort_answers(prose, EFF) == [] == ms.effort_answers(None, EFF)
    assert effort(Session(turn(), typed=[prose])).outcome == "unanswered"


def test_a_question_before_a_costly_change_is_closed():
    asks = "\n".join(["▔" * 120, "  Change effort level?", "  The full history gets re-read", "  ❯ 1. Yes, use high", "    2. No, go back",
                      "  enter to confirm · esc to cancel"])
    s = Session(prompt(), typed=[prompt(), asks])
    got = effort(s)
    assert got.outcome == "asked" and "Change effort level?" in got.words and s.pressed == ["Escape"]


def test_an_effort_s_lost_enter_is_sent_again_once():
    s = Session(prompt(), typed=[prompt(line=f"❯ {EFF}")], Enter=[prompt(*said(TOOK, EFF))])
    assert effort(s).done and s.pressed == ["Enter"]
    s = Session(prompt(line=f"❯ {EFF}"), Enter=[prompt(line=f"❯ {EFF}")])
    assert effort(s).outcome == "unanswered" and s.pressed == ["Enter", "Enter"] and s.typed == []


def test_no_effort_is_typed_into_a_session_that_is_not_free():
    assert effort(Session(prompt(line="❯ half a thought"))).outcome == "busy"
    s = Session(prompt())
    assert effort(s, ready=lambda: (False, "it ends")) == ("busy", "it ends", "") and s.typed == []
    with pytest.raises(ValueError, match="low, medium, high, xhigh, max, not 'ultra'"):
        effort(s, "ultra")
    s.send = lambda text: (False, "no such session")
    assert effort(s) == ("unsent", "no such session", "")

    def fails(text):
        raise FileNotFoundError("tmux")
    s.send = fails
    assert effort(s).outcome == "unanswered" and s.typed == []


def test_the_saved_level_is_put_back_and_a_model_somebody_chose_stays(tmp_path):
    f = tmp_path / "settings.json"
    f.write_text(json.dumps({"model": "opus", "modelSettings": {"claude-opus-5-6": {"effortLevel": "xhigh"}}}))
    s = Session(prompt(), typed=[prompt(*said(TOOK, EFF))])
    send = s.send

    def saves(text):
        f.write_text(json.dumps({"model": "sonnet", "effortLevel": "high", "theme": "dark",
                                 "modelSettings": {"claude-opus-5-6": {"effortLevel": "high"}}}))
        return send(text)
    s.send = saves
    assert effort(s, settings=f).done
    assert json.loads(f.read_text()) == {"model": "sonnet", "theme": "dark", "modelSettings": {"claude-opus-5-6": {"effortLevel": "xhigh"}}}
    f.write_text("[")
    s = Session(prompt())
    assert effort(s, settings=f).outcome == "busy" and s.typed == []


# ------------------------------------------------------------------ in tmux

@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")
def test_a_session_in_tmux_is_switched(tmp_path):
    f = _file(tmp_path, {"model": "sonnet"})
    fake = tmp_path / "fake.py"
    fake.write_text(FAKE, encoding="utf-8")
    tmux = lambda *a: subprocess.run([ms._inject.TMUX, "-u", *a], capture_output=True, text=True, check=True, env=os.environ)
    tmux("-f", "/dev/null", "new-session", "-d", "-s", "work", "-x", "120", "-y", "30", sys.executable, str(fake), str(f))
    try:
        end = time.monotonic() + 30
        while not cu.empty_prompt(cu.screen_of("tmux", "work"))[0] and time.monotonic() < end:
            time.sleep(0.1)
        got = ms.switch_model("work", WANT, settings=f, sleep=lambda s: time.sleep(0.1))
        assert got == ("switched", SET, "")
        assert json.loads(f.read_text()) == {"model": "sonnet"}
        assert cu.empty_prompt(cu.screen_of("tmux", "work"))[0]
    finally:
        tmux("kill-session", "-t", "work")
