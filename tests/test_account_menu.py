"""The input box under a long title, and the account menu answered by copying the conversation.

The screens are the shapes Claude Code 2.1.345 draws, with invented accounts and titles.
"""
from __future__ import annotations

from claude_ops import chat, frame
from claude_ops import update as cu

WIDE = 234
BOTTOM = "─" * WIDE
STATUS = "  ⏵⏵ bypass permissions on (shift+tab to cycle)"


def _titled(title: str, width: int = WIDE) -> str:
    """The rule above the input line with a title set inside it, as Claude Code draws it: the
    title at the right end, and a title too long for the pane cut with an ellipsis."""
    room = width - 3
    if len(title) > room:
        return " " + title[:room - 2].rstrip() + "… ─"
    return "─" * (width - len(title) - 3) + " " + title + " ─"


def _screen(top: str, box: str = "❯ ") -> str:
    return "\n".join(["⏺ Done, the tests pass.", "", top, box, BOTTOM, STATUS])


SHORT = "build-bot"
LONG = ("From the ops chat, the go for #42 is recorded on your review and the ship has started, "
        "nothing is needed back from you (Branch 2)")
CUT = "From the ops chat about item 1234, " + "a very long notice text that keeps going " * 7 + "(Branch 2)"


def test_a_long_title_leaves_the_rule_mostly_text():
    """The reading this replaces needed three strokes in four, and these lines are not."""
    line = _titled(LONG)
    share = sum(c in frame.RULE_CHARS for c in line) / len(line)
    assert share < 0.75
    cut = _titled(CUT, 120)
    assert cut.lstrip().startswith("From") and cut.endswith("… ─")


def test_the_box_is_found_under_any_title():
    for top in (BOTTOM, _titled(SHORT), _titled(LONG), _titled(CUT, 120)):
        screen = _screen(top)
        assert cu.empty_prompt(screen) == (True, "its input line is empty"), top[-40:]
        assert chat.input_box(screen), top[-40:]


def test_the_title_is_read_back():
    assert frame.title(_screen(_titled(SHORT))) == SHORT
    assert frame.title(_screen(_titled(LONG))) == LONG
    assert frame.title(_screen(BOTTOM)) is None
    assert frame.titled(_screen(_titled(SHORT)), SHORT)
    assert not frame.titled(_screen(_titled(LONG)), SHORT)
    # a name too long for the pane is matched by the part Claude Code kept
    assert frame.titled(_screen(_titled(CUT, 120)), CUT)
    assert not frame.titled(_screen(_titled(CUT, 120)), "something else")


def test_a_table_row_is_never_the_rule_above_the_box():
    """A vertical stroke ends a table row, never a rule, so text above a prompt echo is not a frame."""
    screen = "\n".join(["│ name │ state │", "❯ ", BOTTOM, STATUS])
    assert cu._input_box([ln.strip() for ln in screen.splitlines() if ln.strip()]) is None
    assert frame.title(screen) is None


def test_prose_ending_in_a_word_is_not_a_titled_rule():
    assert not frame.top_rule("the rule above it carries the title")
    assert frame.top_rule("── build-bot ─")
    assert frame.top_rule(" A cut title… ─")


TOP = "▔" * 120

MENU = "\n".join([
    "⏺ Stopped watching 1 artifact watch (the signed-in account changed)",
    TOP,
    "  This session belongs to another account",
    "  Started as    a@example.org",
    "  Logged in as  b@example.org",
    "  ❯ Exit Claude Code",
    "    Change login",
    "    Copy to b@example.org and continue",
    "    Continue, and don't ask again for a@example.org → b@example.org",
    "  enter to confirm · esc to exit",
])

MENU_SHORT = "\n".join([
    TOP,
    "  This session belongs to another account",
    "  Started as    another account",
    "  Logged in as  a@example.org",
    "  ❯ Exit Claude Code",
    "    Change login",
    "    Copy to a@example.org and continue",
    "  Enter to confirm · Esc to exit",
])

CONFIRM = "\n".join([
    TOP,
    "  Copy this session to b@example.org?",
    "  Continuing this conversation in a new account shares its history, including the files that",
    "  Claude read, with that account.",
    "    Continue",
    "  ❯ Go Back",
    "  enter to confirm · esc to cancel",
])

BACK = _screen(_titled(LONG))


def test_the_menu_is_read():
    m = cu.account_menu(MENU)
    assert m == {"screen": "menu", "choices": ["Exit Claude Code", "Change login",
                                               "Copy to b@example.org and continue",
                                               "Continue, and don't ask again for a@example.org → b@example.org"],
                 "cursor": 0, "go": 2, "to": "b@example.org"}
    assert cu.account_keys(MENU) == ["Down", "Down", "Enter"]
    assert cu.account_keys(MENU_SHORT) == ["Down", "Down", "Enter"]
    assert cu.dialog(MENU) == "account_menu"


def test_the_confirm_screen_is_read():
    m = cu.account_menu(CONFIRM)
    assert m["screen"] == "confirm" and m["choices"] == ["Continue", "Go Back"]
    assert m["cursor"] == 1 and m["go"] == 0 and m["to"] == "b@example.org"
    assert cu.account_keys(CONFIRM) == ["Up", "Enter"]
    assert cu.dialog(CONFIRM) == "account_menu"


def test_the_menu_s_words_above_an_input_box_are_no_menu():
    """The error line Claude Code leaves in the conversation, or a quoted menu, is not a live menu."""
    quoted = MENU + "\n" + _screen(_titled(SHORT))
    assert cu.account_menu(quoted) is None
    assert cu.account_keys(quoted) is None


class _Session:
    """A pretend session that draws the menu, then the confirm screen, then its input box, and
    records every key, so a test can see that Enter was pressed only on the right choices."""

    def __init__(self, stuck: bool = False, menu: str = MENU, confirm: str = CONFIRM):
        self.at, self.cursor, self.keys, self.stuck = "menu", 0, [], stuck
        self.menu, self.confirm = menu, confirm

    def screen(self) -> str:
        if self.at == "back":
            return BACK
        base = self.menu if self.at == "menu" else self.confirm
        lines = base.splitlines()
        menu = cu.account_menu(base)
        out, n = [], 0
        for ln in lines:
            text = ln.strip()
            if text.startswith("❯") or text in [c for c in menu["choices"]]:
                choice = text.lstrip("❯").strip()
                out.append(("  ❯ " if n == self.cursor else "    ") + choice)
                n += 1
            else:
                out.append(ln)
        return "\n".join(out)

    def press(self, key: str) -> tuple[bool, str]:
        self.keys.append((self.at, self.cursor, key))
        size = len(cu.account_menu(self.screen())["choices"]) if self.at != "back" else 0
        if key in ("Up", "Down") and not self.stuck:
            self.cursor = max(0, min(size - 1, self.cursor + (1 if key == "Down" else -1)))
        elif key == "Enter":
            if self.at == "menu":
                assert self.cursor == 2, "Enter pressed off the copy choice"
                self.at, self.cursor = "confirm", 1
            elif self.at == "confirm":
                assert self.cursor == 0, "Enter pressed off Continue"
                self.at = "back"
        return True, ""


def test_the_menu_is_answered_by_copying():
    s = _Session()
    ok, why = cu.answer_account_menu("t", screen=s.screen, press=s.press, sleep=lambda _: None)
    assert ok, why
    assert "b@example.org" in why
    assert [k for (_at, _c, k) in s.keys] == ["Down", "Down", "Enter", "Up", "Enter"]
    assert s.at == "back"


def _swapped(screen: str) -> str:
    """The same screen after the login moved back the other way, from b to a."""
    return screen.replace("a@example.org", "@@").replace("b@example.org", "a@example.org").replace("@@", "b@example.org")


def test_the_menu_is_answered_the_same_when_the_login_moves_back():
    """A session begun under b raises the menu when a signs in again, and is answered the same way. Nothing in the
    reader or the answer may assume which account came first."""
    s = _Session(menu=_swapped(MENU), confirm=_swapped(CONFIRM))
    assert cu.account_menu(s.screen())["to"] == "a@example.org"
    ok, why = cu.answer_account_menu("t", screen=s.screen, press=s.press, sleep=lambda _: None)
    assert ok, why
    assert "a@example.org" in why and "b@example.org" not in why
    assert [k for (_at, _c, k) in s.keys] == ["Down", "Down", "Enter", "Up", "Enter"]


def test_no_enter_when_the_cursor_does_not_move():
    s = _Session(stuck=True)
    ok, why = cu.answer_account_menu("t", screen=s.screen, press=s.press, sleep=lambda _: None, tries=3)
    assert not ok and "did not reach" in why
    assert "Enter" not in [k for (_at, _c, k) in s.keys]


def test_nothing_is_pressed_without_a_menu_or_outside_tmux():
    pressed = []
    ok, why = cu.answer_account_menu("t", screen=lambda: BACK, press=lambda k: pressed.append(k) or (True, ""),
                                     sleep=lambda _: None)
    assert not ok and pressed == []
    ok, why = cu.answer_account_menu("t", transport="iterm", screen=lambda: MENU,
                                     press=lambda k: pressed.append(k) or (True, ""))
    assert not ok and "iTerm2" in why and pressed == []


def test_the_live_session_is_read_from_the_process_file(tmp_path):
    (tmp_path / "4242.json").write_text('{"pid": 4242, "sessionId": "0d0e0f10-1111-4222-8333-444455556666"}')
    (tmp_path / "4343.json").write_text("not json")
    assert cu.live_session(4242, folder=tmp_path) == "0d0e0f10-1111-4222-8333-444455556666"
    assert cu.live_session("4242", folder=tmp_path) == "0d0e0f10-1111-4222-8333-444455556666"
    assert cu.live_session(4343, folder=tmp_path) is None
    assert cu.live_session(4444, folder=tmp_path) is None
    assert cu.live_session(None, folder=tmp_path) is None
