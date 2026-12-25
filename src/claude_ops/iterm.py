"""Tell chats apart in a shared iTerm2 window by giving each tab its own color.

When several Claude Code chats run as tabs of one iTerm2 window, their titles change as they work
and look alike at a glance. A tab color that stays with each chat makes them easy to tell apart.

`assign` is the rule, with no iTerm2 in it: in every window that holds two or more chats, each tab
gets a color no other tab in that window has. A color the user set is kept, a chat takes back the
color it had before when that color is free in its window, and new colors come from PALETTE.
`chat_tabs` reads the windows and `set_tab_color` writes one tab, through iTerm2's Python API (the
`iterm2` package, installed with the `iterm` extra, and the API switched on in iTerm2's settings).

The rest finds and tidies iTerm2's windows through AppleScript: which window shows a session, a
terminal or a tmux pane, which windows hold an idle shell in a folder (where a new session for that
folder belongs), its frame, and the empty frames iTerm2 can leave behind. Every listing
reads each window inside its own `try`, because a window iTerm2 closed can stay in its scripting
model unreadable, and one such window failed every listing that did not. A listing that could not
be taken is None, never "no windows".
"""
from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from types import SimpleNamespace

Color = tuple[int, int, int]

#: distinct, readable tab colors, in the order they are handed out
PALETTE: tuple[Color, ...] = ((234, 116, 104), (237, 221, 104), (185, 144, 212), (235, 175, 90),
                              (126, 196, 123), (104, 166, 234), (106, 204, 204), (232, 140, 186),
                              (172, 172, 172), (196, 164, 122))


def _key(color) -> Color | None:
    return tuple(int(round(x)) for x in color) if color else None


def assign(windows: Sequence[Sequence[tuple[str, Sequence[float] | None]]],
           remembered: Mapping[str, Color] | None = None,
           palette: Sequence[Color] = PALETTE) -> dict[str, Color]:
    """Pure. {chat: color} for the tabs whose color should change, so that no two tabs in a window
    with two or more chats share a color. `windows` is, per window, (chat, its tab's color or None),
    in tab order. A tab keeps its color when no earlier tab in its window has it. Otherwise it takes
    the color it had before (`remembered`) if that is free in the window, else the first free color
    in `palette`. A window with more chats than colors leaves the rest as they are. iTerm2 reports
    colors as floats, and they are compared rounded."""
    remembered = remembered or {}
    out: dict[str, Color] = {}
    for tabs in windows:
        if len(tabs) < 2:
            continue
        used: set[Color] = set()
        for chat, color in tabs:
            now = _key(color)
            if now is not None and now not in used:
                used.add(now)
                continue
            mine = _key(remembered.get(chat))
            pick = mine if mine is not None and mine not in used else next(
                (c for c in palette if c not in used), None)
            if pick is None:
                continue
            used.add(pick)
            out[chat] = pick
    return out


class TmuxNotFound(RuntimeError):
    """The tmux program could not be started: it is not on the PATH a caller passed, or not at the
    path given. Raised instead of answering "no clients", which a caller cannot tell apart from this.
    A background job's PATH often lacks the folder tmux is installed in, so pass its full path."""


def _tmux(tmux: str, args: Sequence[str], *, env: Mapping[str, str] | None, run=None,
          timeout: float = 5) -> subprocess.CompletedProcess:
    """Run tmux. A program that cannot be started raises TmuxNotFound; a timeout and any other OSError
    reach the caller as they are, which reads them as "tmux did not answer"."""
    try:
        return (run or subprocess.run)([tmux, *args], capture_output=True, text=True, timeout=timeout,
                                       env=env)
    except (FileNotFoundError, PermissionError, NotADirectoryError) as e:
        path = (env or os.environ).get("PATH", "")
        raise TmuxNotFound(f"could not start tmux as {tmux!r} ({e.strerror or e}) with PATH {path!r}; "
                           f"pass its full path as tmux=") from e


def tmux_by_tty(*, tmux: str = "tmux", env: Mapping[str, str] | None = None) -> dict[str, str]:
    """{terminal device: tmux session} for every tmux client, {} when tmux answers no clients (no
    server runs) or does not answer in time. Raises TmuxNotFound when tmux cannot be started."""
    try:
        r = _tmux(tmux, ["list-clients", "-F", "#{client_tty} #{session_name}"], env=env)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return dict(line.split(" ", 1) for line in r.stdout.splitlines() if " " in line)


def chat_tabs(*, prefix: str = "claude-", tmux: str = "tmux",
              env: Mapping[str, str] | None = None) -> list[list[tuple[str, Color | None, str]]] | None:
    """Per iTerm2 window, (tmux session, tab color or None, iTerm2 session id) for each tab that
    shows a tmux session whose name starts with `prefix`. None when iTerm2's API does not answer or
    the `iterm2` package is missing, and TmuxNotFound when tmux cannot be started."""
    try:
        import iterm2   # noqa: PLC0415
    except ImportError:
        return None
    names = tmux_by_tty(tmux=tmux, env=env)
    out: list = []

    async def main(connection):
        app = await iterm2.async_get_app(connection)
        for w in app.terminal_windows:
            row = []
            for t in w.tabs:
                s = t.current_session
                name = names.get(await s.async_get_variable("tty") or "")
                if not name or not name.startswith(prefix):
                    continue
                p = await s.async_get_profile()
                c = p.tab_color if p.use_tab_color else None
                row.append((name, _key((c.red, c.green, c.blue)) if c is not None else None, s.session_id))
            out.append(row)

    if not _run(iterm2, main):
        return None
    return out


def _run(iterm2, main) -> bool:
    """Run `main` in a connection of its own; False when iTerm2's API did not answer. The `iterm2`
    package ends the program with SystemExit(1) when it cannot connect ("There was a problem
    connecting to iTerm2"), and SystemExit is not an Exception, so a plain except let every caller's
    whole program end there instead of reading None."""
    try:
        iterm2.run_until_complete(main, retry=False)
    except (Exception, SystemExit):  # noqa: BLE001 - iTerm2 not answering: nothing is known
        return False
    return True


def set_tab_color(session_id: str, color: Color) -> bool:
    """Color the tab of one iTerm2 session, found by its id in a connection of its own (a session
    object read in an earlier connection cannot be written once that connection has closed)."""
    try:
        import iterm2   # noqa: PLC0415
    except ImportError:
        return False

    async def main(connection):
        app = await iterm2.async_get_app(connection)
        session = app.get_session_by_id(session_id)
        if session is None:
            raise LookupError(session_id)
        p = iterm2.LocalWriteOnlyProfile()
        p.set_tab_color(iterm2.Color(*color))
        p.set_use_tab_color(True)
        await session.async_set_profile_properties(p)

    return _run(iterm2, main)


def color_chat_tabs(*, prefix: str = "claude-", remembered: Mapping[str, Color] | None = None,
                    tmux: str = "tmux", env: Mapping[str, str] | None = None) -> dict[str, Color] | None:
    """Read the windows, color the tabs `assign` names, and return {chat: color} for each tab
    colored. None when iTerm2 could not be read."""
    windows = chat_tabs(prefix=prefix, tmux=tmux, env=env)
    if windows is None:
        return None
    change = assign([[(n, c) for n, c, _ in row] for row in windows], remembered)
    ids = {n: sid for row in windows for n, _c, sid in row}
    return {n: c for n, c in change.items() if set_tab_color(ids[n], c)}


def plan_tabs(names: Sequence[str], windows: Sequence[Sequence[str | None]]) -> tuple[int, list[tuple[int, int]]] | None:
    """Pure. Where the tabs of `names` go: (window, [(window, tab), ...]) for `arrange_tabs`, or None when nothing has
    to move.

    `windows` has one list for each window, with the tmux session each tab shows, or None for a tab that shows none. The
    tabs go to the window that shows the most of `names` already, the first of them when two show as many, so the fewest
    tabs change their window. A session shown twice keeps both tabs, side by side. A tab that is not in `names` is never
    in the answer."""
    place = {n: i for i, n in reversed(list(enumerate(names)))}
    tabs = sorted((place[n], w, t) for w, row in enumerate(windows) for t, n in enumerate(row) if n in place)
    if not tabs:
        return None
    home = max(range(len(windows)), key=lambda w: (sum(1 for _p, x, _t in tabs if x == w), -w))
    want = [(w, t) for _place, w, t in tabs]
    return None if want == [(home, t) for t in range(len(want))] else (home, want)


def arrange_tabs(names: Sequence[str], *, apply: bool = True, other_windows: bool = True, tmux: str = "tmux",
                 env: Mapping[str, str] | None = None) -> list[str] | None:
    """Make the tabs that show the tmux sessions `names` the first tabs of one iTerm2 window, in the order given
    (`plan_tabs`), and answer the sessions whose tab moved, [] when all stand right. Tabs in other windows are moved over
    by iTerm2 itself, so nothing is detached, closed or started, and what runs in a tab goes on. A window that lost its
    last tab this way is closed by iTerm2. Every other tab stays in its window, after these.
    The tab that was open in that window stays the open one.

    A tab that comes from another window brings the window it goes to to the front, and with it that window's desktop
    (measured with iTerm2 3.6), so whoever works on another desktop is taken there. `other_windows` False leaves every
    tab in its window and only orders the ones in the window that has most of them, which nobody at the screen notices.

    With `apply` False nothing is changed and the answer is what would move. None when iTerm2's API did not answer or the
    `iterm2` package is missing, and TmuxNotFound when tmux cannot be started."""
    try:
        import iterm2   # noqa: PLC0415
    except ImportError:
        return None
    shown = tmux_by_tty(tmux=tmux, env=env)
    moved: list[str] = []

    async def main(connection):
        app = await iterm2.async_get_app(connection)
        rows: list[list[str | None]] = []
        for w in app.terminal_windows:
            row: list[str | None] = []
            for t in w.tabs:
                here = [shown.get(await s.async_get_variable("tty") or "") for s in t.sessions]
                row.append(next((n for n in here if n in names), None))
            rows.append(row)
        plan = plan_tabs(names, rows)
        if plan is not None and not other_windows:
            plan = plan_tabs(names, [row if w == plan[0] else [None] * len(row) for w, row in enumerate(rows)])
        if plan is None:
            return
        home, want = plan
        if apply:
            window = app.terminal_windows[home]
            open_tab = next((t for t in window.tabs if t.tab_id == window.selected_tab_id), None)
            await window.async_set_tabs([app.terminal_windows[w].tabs[t] for w, t in want])
            if open_tab is not None:      # iTerm2 shows a tab that came in, so whoever reads this window loses their place
                await open_tab.async_activate(order_window_front=False)
        moved.extend(str(rows[w][t]) for i, (w, t) in enumerate(want) if (w, t) != (home, i))

    return moved if _run(iterm2, main) else None


# ----------------------------------------------------------------------------- windows

OSASCRIPT = "/usr/bin/osascript"
SEP = "\t"


def _osa(script: str, timeout: float = 5, *, env: Mapping[str, str] | None = None) -> str | None:
    try:
        r = subprocess.run([OSASCRIPT, "-e", script], capture_output=True, text=True, timeout=timeout,
                           env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


_WINDOWS = '''set sep to (ASCII character 9)
set out to ""
tell application "iTerm2"
repeat with w in (get windows)
try
set b to bounds of w
set out to out & (id of w) & sep & (count of tabs of w) & sep & (item 1 of b) & "," & (item 2 of b) & "," & (item 3 of b) & "," & (item 4 of b) & sep & (name of w) & linefeed
end try
end repeat
end tell
return out'''


def parse_windows(raw: str | None) -> list[dict] | None:
    """Pure. iTerm2's window listing: {"id", "tabs", "frame" (yabai's coordinates), "title"}."""
    if raw is None:
        return None
    out = []
    for line in raw.splitlines():
        parts = line.split(SEP, 3)
        if len(parts) < 4 or not parts[0].isdigit():
            continue
        try:
            left, top, right, bottom = (float(v) for v in parts[2].split(","))
        except ValueError:
            continue
        out.append({"id": int(parts[0]), "tabs": int(parts[1]) if parts[1].isdigit() else None,
                    "frame": {"x": left, "y": top, "w": right - left, "h": bottom - top},
                    "title": parts[3]})
    return out


def windows(*, env: Mapping[str, str] | None = None) -> list[dict] | None:
    """Every window iTerm2 has, as iTerm2 says; None when it does not answer (a launch agent that
    was never allowed to script iTerm2 gets error -1712). iTerm2's window id is also yabai's."""
    return parse_windows(_osa(_WINDOWS, 5, env=env))


_DEAD = '''set out to ""
tell application "iTerm2"
repeat with w in (get windows)
try
set wid to (id of w) as text
on error
set wid to ""
end try
try
set n to count of (get tabs of w)
on error
try
set vis to (visible of w) as text
on error
set vis to ""
end try
if wid is not "" then set out to out & wid & (ASCII character 9) & vis & linefeed
end try
end repeat
end tell
return out'''


def dead_windows(raw: str | None = None, *, env: Mapping[str, str] | None = None) -> set[int] | None:
    """The ids of windows iTerm2 still lists but whose tabs cannot be read: frames iTerm2 closed
    that stayed on screen, blank. Only the window's own close button removes one (through yabai,
    claude_human.desktops.close_window). None when iTerm2 did not answer.

    A window iTerm2 itself calls not visible is left out. A `tmux -CC` attach keeps such windows
    for the tmux session, with no tabs it will show, and they are on no screen at all, so there is
    nothing to close and the window manager cannot find them to try. Each line of the script's
    answer is an id and, after a tab, iTerm2's visible flag; a line with an id alone, whose flag
    could not be read, is kept as before."""
    out = _osa(_DEAD, 8, env=env) if raw is None else raw
    if out is None:
        return None
    dead = set()
    for line in out.splitlines():
        wid, _, vis = line.strip().partition("\t")
        if wid.strip().isdigit() and vis.strip().lower() != "false":
            dead.add(int(wid))
    return dead


def set_bounds(window_id: int, target: dict, *, wait: float = 2.0,
               env: Mapping[str, str] | None = None) -> dict | None:
    """Set an iTerm2 window's frame through iTerm2's own bounds and return the frame it then reads
    back, or None when iTerm2 does not know the window. iTerm2 applies bounds a moment later, so it
    is read again for up to `wait` seconds. Fits claude_human.desktops.frame_window(fallback=...),
    for a window yabai has lost."""
    import time   # noqa: PLC0415
    x, y = int(target["x"]), int(target["y"])
    bounds = f"{{{x}, {y}, {x + int(target['w'])}, {y + int(target['h'])}}}"
    _osa(f'tell application "iTerm2" to set bounds of window id {int(window_id)} to {bounds}', 5, env=env)
    end = time.time() + wait
    while True:
        w = next((v for v in (windows(env=env) or []) if v["id"] == int(window_id)), None)
        if w is None:
            return None
        fr = w["frame"]
        if all(abs(fr[k] - target[k]) <= 2 for k in ("x", "y", "w", "h")) or time.time() >= end:
            return fr
        time.sleep(0.5)


def close_empty_window(window_id: int, *, wait: float = 6.0,
                       env: Mapping[str, str] | None = None) -> str:
    """Close an iTerm2 window that holds no session, and nothing else: "closed" (seen gone),
    "asked" (closed, still there after `wait` seconds), "kept" (it holds a session) or "not found".

    A tmux control-mode window can stay on screen empty after tmux attaches; yabai cannot close it
    but iTerm2's `close window id N` does, and the tmux client stays attached. The close lands a few
    seconds later, so it is read back. A window still holding a session is never closed: that
    would detach whatever runs there."""
    import time   # noqa: PLC0415
    ask = f'tell application "iTerm2" to count of tabs of window id {int(window_id)}'
    out = _osa(ask, 5, env=env)
    if out is None:
        return "not found"
    if out.strip() != "0":
        return "kept"
    if _osa(f'tell application "iTerm2" to close window id {int(window_id)}', 5, env=env) is None:
        return "kept"
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(0.5)
        if _osa(ask, 5, env=env) is None:
            return "closed"
    return "asked"


def session_uuid(session: str | None) -> str | None:
    """Pure. The UUID part of an ITERM_SESSION_ID-shaped value ("w0t1p0:<UUID>" or "tmux:<UUID>")."""
    if not session or ":" not in session:
        return None
    return session.split(":", 1)[1] or None


def _safe(u: str | None) -> bool:
    return bool(u) and all(ch.isalnum() or ch == "-" for ch in u)


def window_of_session(session: str, *, env: Mapping[str, str] | None = None) -> int | None:
    """The iTerm2 window holding this session, or None. Three seconds at most: iTerm2 sometimes
    stops answering scripts altogether, and a caller should ask again later rather than wait."""
    u = session_uuid(session)
    if not _safe(u):
        return None
    out = _osa(f'''tell application "iTerm2" to repeat with w in (get windows)
try
repeat with t in (get tabs of w)
repeat with s in (get sessions of t)
if unique id of s is "{u}" then return (id of w as text)
end repeat
end repeat
end try
end repeat''', 3, env=env)
    return int(out.strip()) if out and out.strip().isdigit() else None


def session_of_tmux_pane(pane: str, *, env: Mapping[str, str] | None = None) -> str | None:
    """The iTerm2 session showing this tmux pane (tmux -CC), as "tmux:<UUID>", or None when no
    window shows it. A process started inside tmux has no ITERM_SESSION_ID of its own, but iTerm2
    records which pane each tmux-mode session shows (its `tmuxWindowPane` variable)."""
    num = (pane or "").lstrip("%")
    if not num.isdigit():
        return None
    out = _osa(f'''tell application "iTerm2" to repeat with w in (get windows)
try
repeat with t in (get tabs of w)
repeat with s in (get sessions of t)
try
if ((variable named "tmuxWindowPane") of s) is "{num}" then return (unique id of s)
end try
end repeat
end repeat
end try
end repeat''', 3, env=env)
    u = (out or "").strip()
    return f"tmux:{u}" if _safe(u) else None


_TTYS = '''set sep to (ASCII character 9)
set out to ""
tell application "iTerm2"
repeat with w in (get windows)
try
repeat with t in (get tabs of w)
repeat with s in (get sessions of t)
try
set out to out & (id of w) & sep & (tty of s) & linefeed
end try
end repeat
end repeat
end try
end repeat
end tell
return out'''


def parse_ttys(raw: str | None) -> list[tuple[int, str]]:
    """Pure. (window id, session terminal) pairs from the terminals listing."""
    out = []
    for line in (raw or "").splitlines():
        w, _, tty = line.partition(SEP)
        if w.strip().isdigit() and tty.strip().startswith("/dev/"):
            out.append((int(w.strip()), tty.strip()))
    return out


def tty_listing(*, env: Mapping[str, str] | None = None) -> str | None:
    """Every iTerm2 session's terminal with its window, read in one AppleScript call, or None when
    iTerm2 did not answer within 8 seconds. Pass it as `raw` to window_of_ttys and windows_of_ttys
    to answer for many terminals from one reading.

    Each of those calls without `raw` walks every window, tab and session again. Asked once per
    tmux session, that is close to a second each while iTerm2 answers, and the whole 8 seconds
    each while it does not (a consent prompt can hold its Apple Events for hours), so a loop over
    eight sessions waited more than a minute before giving up."""
    return _osa(_TTYS, 8, env=env)


def window_of_ttys(ttys: set[str], raw: str | None = None, *,
                   env: Mapping[str, str] | None = None) -> int | None:
    """The one iTerm2 window holding a session on one of these terminals, or None (none, or several:
    never a guess). A terminal is an identity; a window's title names only its front tab."""
    if not ttys:
        return None
    pairs = parse_ttys(tty_listing(env=env) if raw is None else raw)
    hits = {w for w, tty in pairs if tty in ttys}
    return hits.pop() if len(hits) == 1 else None


def windows_of_ttys(ttys: set[str], raw: str | None = None, *,
                    env: Mapping[str, str] | None = None) -> set[int] | None:
    """Every iTerm2 window holding a session on one of these terminals: an empty set when none does,
    and None when iTerm2 could not be read. Ask this to know whether something is shown at all.
    window_of_ttys answers only for exactly one window, so a tmux session attached from two windows
    reads there as shown nowhere, and a caller that then opens a tab for it opens one more each time."""
    if not ttys:
        return set()
    raw = tty_listing(env=env) if raw is None else raw
    if raw is None:
        return None
    return {w for w, tty in parse_ttys(raw) if tty in ttys}


#: the programs a terminal runs when nothing runs but its shell
SHELLS = frozenset({"zsh", "bash", "sh", "fish", "dash", "ksh", "tcsh"})


def shell_pid(ps_text: str) -> int | None:
    """Pure. The shell's pid when it is all that runs in a terminal's foreground, from
    `ps -t <tty> -o pid=,stat=,comm=` (a foreground process has `+` in its state), else None. A
    login shell is listed as `-zsh`; a terminal running a program, or a pipeline, has another
    foreground process and answers None."""
    fore = [parts for parts in (line.split(None, 2) for line in (ps_text or "").splitlines())
            if len(parts) == 3 and "+" in parts[1]]
    if len(fore) != 1 or not fore[0][0].isdigit():
        return None
    name = fore[0][2].strip().rsplit("/", 1)[-1].lstrip("-")
    return int(fore[0][0]) if name in SHELLS else None


def cwd_of(pid: int, *, run=subprocess.run, env: Mapping[str, str] | None = None) -> str | None:
    """The working folder of a process, or None when it cannot be read. On macOS the kernel is asked, and lsof
    when it does not say, or when the caller gives its own `run`."""
    from . import proclist   # noqa: PLC0415
    if run is subprocess.run and (known := proclist.folder(int(pid))) is not None:
        return known
    try:
        r = run(["/usr/sbin/lsof", "-a", "-d", "cwd", "-p", str(int(pid)), "-Fn"],
                capture_output=True, text=True, timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return next((line[1:] for line in (r.stdout or "").splitlines() if line.startswith("n")), None)


def idle_shells(raw: str | None = None, *, run=subprocess.run,
                env: Mapping[str, str] | None = None) -> list[tuple[int, str, str]] | None:
    """Every iTerm2 session whose foreground is only its shell, as (window id, terminal, the shell's
    working folder), in the listing's order. A session a chat or a program left when it ended reads
    this way, so the folders here are the projects whose windows are open with nothing running.
    None when iTerm2 could not be read; pass the listing as `raw` (tty_listing) to answer from one
    reading."""
    raw = tty_listing(env=env) if raw is None else raw
    if raw is None:
        return None
    out: list[tuple[int, str, str]] = []
    for window, tty in parse_ttys(raw):
        try:
            ps = run(["ps", "-t", tty.removeprefix("/dev/"), "-o", "pid=,stat=,comm="],
                     capture_output=True, text=True, timeout=5, env=env)
        except (OSError, subprocess.SubprocessError):
            continue
        pid = shell_pid(ps.stdout or "")
        cwd = cwd_of(pid, run=run, env=env) if pid is not None else None
        if cwd:
            out.append((window, tty, cwd))
    return out


def shell_windows(folder: str, raw: str | None = None, *, run=subprocess.run,
                  env: Mapping[str, str] | None = None) -> dict[int, list[str]] | None:
    """Every iTerm2 window holding a session whose foreground is only its shell, working in `folder`
    or a folder inside it: {window id: [terminal, ...]}, in the listing's order. Such a session is
    what a chat or a program leaves behind in a project's window when it ends, and that window is
    where a new session for the same folder belongs. None when iTerm2 could not be read (idle_shells)."""
    shells = idle_shells(raw, run=run, env=env)
    if shells is None:
        return None
    want = os.path.realpath(folder)
    out: dict[int, list[str]] = {}
    for window, tty, cwd in shells:
        here = os.path.realpath(cwd)
        if here == want or here.startswith(want + os.sep):
            out.setdefault(window, []).append(tty)
    return out


def tmux_client_ttys(session: str, *, tmux: str = "tmux", env: Mapping[str, str] | None = None) -> set[str]:
    """The terminals of the plain clients attached to a tmux session (a control-mode client has
    none of its own that iTerm2 shows). Raises TmuxNotFound when tmux cannot be started."""
    try:
        r = _tmux(tmux, ["list-clients", "-t", session, "-F", "#{client_tty} #{client_control_mode}"],
                  env=env)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if r.returncode != 0:
        return set()
    return {p[0] for p in (line.split() for line in r.stdout.splitlines())
            if len(p) == 2 and p[1] == "0" and p[0].startswith("/dev/")}


# ------------------------------------------------------------------------------------ restarting

#: iTerm2's session server, which owns the terminals when session restoration runs through it
SERVER_MARK = "/iTermServer-"
#: how far up a client's parents to look for iTerm2
_ANCESTORS = 12


def _under_iterm(pid: int, procs: Mapping[int, tuple[int, str]]) -> bool:
    for _ in range(_ANCESTORS):
        if pid not in procs:
            return False
        ppid, command = procs[pid]
        if SERVER_MARK in command or "/iTerm.app/" in command:
            return True
        pid = ppid
    return False


def _parents(env: Mapping[str, str] | None, run=subprocess.run, commands: bool = True) -> dict[int, tuple[int, str]] | None:
    """Every process as {pid: (its parent, its command)}, or None when they cannot be listed. On macOS they come from
    the kernel with no program started (killguard.process_table). A caller that gives its own `run` gets one `ps`.
    `commands=False` leaves the commands empty, which reads less."""
    if run is subprocess.run:
        from .killguard import process_table   # noqa: PLC0415
        table = process_table(commands)
        return None if table is None else {pid: (row[0], row[2]) for pid, row in table.items()}
    try:
        r = run(["ps", "-Ao", "pid=,ppid=,command="], capture_output=True, text=True, timeout=10, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    procs: dict[int, tuple[int, str]] = {}
    for line in r.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            procs[int(parts[0])] = (int(parts[1]), parts[2] if len(parts) > 2 else "")
    return procs


def doubled_clients(*, prefix: str = "claude-", tmux: str = "tmux", env: Mapping[str, str] | None = None,
                    run=subprocess.run) -> dict[str, list[dict]] | None:
    """{tmux session: its plain iTerm2 clients after the first} for each session whose name starts
    with `prefix` that more than one plain client in iTerm2 shows, so the same session is open in two
    tabs (an iTerm2 that restores two saved tabs of one session when it starts does this). Each client
    is {tty, pid, created}, oldest first, and the oldest is left out, so what is returned is what to
    detach. A control-mode client is not counted, nor a client outside iTerm2 (an ssh login, another
    terminal app), which a person may have opened on purpose. None when tmux does not answer or the
    processes cannot be listed, and TmuxNotFound when tmux cannot be started."""
    try:
        r = _tmux(tmux, ["list-clients", "-F", "#{client_tty}\t#{client_pid}\t#{client_created}\t"
                         "#{client_control_mode}\t#{session_name}"], env=env, run=run)
    except (OSError, subprocess.TimeoutExpired):
        return None
    procs = _parents(env, run) if r.returncode == 0 else None
    if procs is None:
        return None
    by: dict[str, list[dict]] = {}
    for line in r.stdout.splitlines():
        p = line.split("\t")
        if len(p) != 5 or p[3] != "0" or not p[4].startswith(prefix) or not p[1].isdigit():
            continue
        if _under_iterm(int(p[1]), procs):
            by.setdefault(p[4], []).append({"tty": p[0], "pid": int(p[1]),
                                            "created": int(p[2]) if p[2].isdigit() else 0})
    return {s: sorted(cs, key=lambda c: (c["created"], c["pid"]))[1:] for s, cs in by.items() if len(cs) > 1}


def detach_client(tty: str, *, tmux: str = "tmux", env: Mapping[str, str] | None = None,
                  run=subprocess.run) -> bool:
    """Detach one tmux client by its terminal, which ends the client and so closes the iTerm2 tab it
    ran in; the session goes on. Whether tmux said yes. Raises TmuxNotFound when tmux cannot be
    started."""
    try:
        return _tmux(tmux, ["detach-client", "-t", tty], env=env, run=run).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _pids(argv: Sequence[str], env: Mapping[str, str] | None) -> list[int]:
    try:
        r = subprocess.run(list(argv), capture_output=True, text=True, timeout=10, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [int(x) for x in r.stdout.split() if x.isdigit()]


def _children(pid: int, env: Mapping[str, str] | None, besides: Sequence[int] = (), run=subprocess.run) -> int:
    """How many processes have `pid` as their parent, leaving out the pids in `besides`. -1 when the
    processes cannot be listed."""
    procs = _parents(env, run, commands=False)
    if procs is None:
        return -1
    return sum(ppid == pid and child not in besides for child, (ppid, _command) in procs.items())


class Processes:
    """What restart_app touches outside iTerm2's scripting, replaced by a fake in tests."""

    def __init__(self, env: Mapping[str, str] | None = None):
        self.env = env

    def app(self) -> list[int]:
        return _pids(["/usr/bin/pgrep", "-x", "iTerm2"], self.env)

    def server(self) -> list[int]:
        return _pids(["/usr/bin/pgrep", "-f", SERVER_MARK], self.env)

    def children(self, pid: int, besides: Sequence[int] = ()) -> int:
        return _children(pid, self.env, besides)

    def kill(self, pid: int) -> None:
        import os, signal   # noqa: E401, PLC0415
        os.kill(pid, signal.SIGKILL)

    def alive(self, pid: int) -> bool:
        from . import proclist   # noqa: PLC0415
        return proclist.alive(pid) is not False

    def table(self) -> list[tuple[int, str, float | None, str]]:
        """Every process as (pid, ps state, seconds since it started, command line); [] when they
        cannot be listed. On macOS they come from the kernel with no program started, and the state is T
        for a stopped process, Z for one that ended and R for every other."""
        import time   # noqa: PLC0415

        from . import proclist   # noqa: PLC0415
        rows = proclist.snapshot()
        if rows is not None:
            now = time.time()
            return [(pid, "T" if row.stopped else "Z" if row.ended else "R", max(0.0, now - row.started),
                     " ".join(words) if words else proclist.program(pid, row, words))
                    for pid, (row, words) in rows.items()]
        try:
            r = subprocess.run(["/bin/ps", "-Ao", "pid=,stat=,etime=,command="], capture_output=True, text=True,
                               timeout=10, env=self.env)
        except (OSError, subprocess.TimeoutExpired):
            return []
        return parse_table(r.stdout)

    def now(self) -> float:
        import time   # noqa: PLC0415
        return time.monotonic()

    def registered(self) -> set[int] | None:
        """The pids macOS has registered as apps (lsappinfo), or None when it did not answer."""
        try:
            r = subprocess.run(["/usr/bin/lsappinfo", "list"], capture_output=True, text=True, timeout=10,
                               env=self.env)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return parse_registered(r.stdout) if r.returncode == 0 else None

    def jobs(self) -> dict[int, str]:
        """launchd's running jobs as {pid: label} ({} when launchctl does not answer)."""
        try:
            r = subprocess.run(["/bin/launchctl", "list"], capture_output=True, text=True, timeout=10, env=self.env)
        except (OSError, subprocess.TimeoutExpired):
            return {}
        return parse_jobs(r.stdout) if r.returncode == 0 else {}

    def resume(self, pid: int) -> None:
        import os, signal   # noqa: E401, PLC0415
        os.kill(pid, signal.SIGCONT)

    def open(self) -> bool:
        try:
            return subprocess.run(["/usr/bin/open", "-a", "iTerm"], capture_output=True, timeout=30,
                                  env=self.env).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def answers(self) -> bool:
        return windows(env=self.env) is not None

    def sleep(self, s: float) -> None:
        import time   # noqa: PLC0415
        time.sleep(s)


def etime_seconds(text: str) -> float | None:
    """Pure. ps's elapsed time ("[[dd-]hh:]mm:ss") in seconds, or None."""
    days, _, rest = text.strip().rpartition("-")
    parts = rest.split(":")
    if not 2 <= len(parts) <= 3 or not all(x.isdigit() for x in parts) or (days and not days.isdigit()):
        return None
    secs = 0
    for x in parts:
        secs = secs * 60 + int(x)
    return float(secs + (int(days) * 86400 if days else 0))


def parse_table(text: str) -> list[tuple[int, str, float | None, str]]:
    """Pure. `ps -Ao pid=,stat=,etime=,command=` as (pid, state, seconds since start, command line)."""
    rows = []
    for line in text.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[0].isdigit():
            rows.append((int(parts[0]), parts[1], etime_seconds(parts[2]), parts[3]))
    return rows


#: an app's own executable, inside its bundle: what a launch through the Finder, the Dock or `open` starts
APP_EXECUTABLE = re.compile(r"\.app/Contents/MacOS/[^/ ]+(?: |$)")
#: an app's own executable in a bundle that sits in no other bundle: a helper inside another app
#: (Contents/Frameworks/X Helper.app) is started by its app, not launched
TOP_APP = re.compile(r"^(?:(?!\.app/).)*\.app/Contents/MacOS/[^/ ]+(?: |$)")
#: how far back an app launch counts for launches_held
LAUNCH_WINDOW_S = 6 * 3600


def parse_registered(text: str) -> set[int] | None:
    """Pure. The pids `lsappinfo list` names, the apps macOS has registered; None when it named none
    (an answer that read nothing is no proof that nothing is registered)."""
    pids = {int(m) for m in re.findall(r"\bpid = (\d+)", text or "")}
    return pids or None


def parse_jobs(text: str) -> dict[int, str]:
    """Pure. `launchctl list` as {pid: label}, for the jobs that run now."""
    jobs = {}
    for line in (text or "").splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].isdigit():
            jobs[int(parts[0])] = parts[2]
    return jobs


def launches_held(table: list[tuple[int, str, float | None, str]], registered: set[int] | None = None,
                  jobs: dict[int, str] | None = None, *, within_s: float = LAUNCH_WINDOW_S) -> str | None:
    """Pure. Why an app opened now would not finish its launch, or None.

    An app launch counts here when its process is a bundle's own executable (in no framework and in
    no other app's bundle), it started within `within_s`, and it runs under launchd's
    "application.<bundle id>" job, as every app macOS launches does (an agent's app bundle runs under
    its agent's label, and a program a script started runs under none; neither registers). With no
    `jobs` (launchctl did not answer) the bundle's place alone decides. macOS can hold launches back:
    the new app sits stopped (state T) until it gets SIGCONT, and even resumed it is never
    registered with LaunchServices, so nothing can script it. So launches are not finishing when
    such an app is missing from `registered` (lsappinfo's pids), or when the newest one is stopped."""
    jobs = jobs or {}
    # ⭐ an app inside a framework is no launch: Homebrew's Python runs every script as
    # Python.framework/.../Python.app/Contents/MacOS/Python, and was always the newest "app"
    # ⭐ AN APP IS A LAUNCH ONLY UNDER LAUNCHD'S "application." JOB when launchctl answered: a bundle's
    # program that a script started itself (a test's stand-in app) is no launch and never registers
    apps = sorted((age, pid, stat, cmd) for pid, stat, age, cmd in table
                  if age is not None and age <= within_s and ".framework/" not in cmd and TOP_APP.search(cmd)
                  and (jobs.get(pid, "").startswith("application.") if jobs else True))
    if not apps:
        return None

    def named(cmd: str) -> str:
        return cmd.split(".app/", 1)[0].rsplit("/", 1)[-1]
    if registered is not None:
        lost = [a for a in apps if a[1] not in registered]
        if lost:
            age, pid, stat, cmd = lost[0]
            return (f"{named(cmd)} (pid {pid}, launched {int(age)} s ago) runs but macOS never registered it "
                    "as an app, so launches are not finishing and iTerm2 could not be opened again")
    age, pid, stat, cmd = apps[0]
    if not stat.startswith("T"):
        return None
    return (f"the app launched most recently on this Mac, {named(cmd)} (pid {pid}, {int(age)} s ago), is "
            "stopped, so launches are not finishing and iTerm2 could not be opened again")


def _wait_answer(p: Processes, answer_wait: float, opened: float) -> tuple[bool, list[int]]:
    """Wait up to `answer_wait` seconds for the iTerm2 opened at `opened` (p.now()) to answer:
    (answered, the pids it resumed). An app that macOS left stopped (state T) at launch never
    answers, however long it is given. SIGCONT makes its process run, but macOS does not register a
    launch it held back, so it may still never answer (the guard in restart_app is what protects).
    Only an iTerm2 that
    started after `opened` is resumed, once: this call's own launch, never another stopped process."""
    waited, resumed = 0.0, []
    while not p.answers():
        mine = set(p.app())
        since = p.now() - opened + 2   # ps counts whole seconds
        for pid, stat, age, _cmd in p.table():
            if pid in mine and pid not in resumed and stat.startswith("T") and age is not None and age <= since:
                p.resume(pid)
                resumed.append(pid)
        if waited >= answer_wait:
            return False, resumed
        p.sleep(3)
        waited += 3
    return True, resumed


def _resumed(detail: dict, resumed: list[int]) -> dict:
    """The result's word that the launch had to be resumed, so a caller can count how often it is."""
    if not resumed:
        return {**detail, "resumed": [], "launch_resumed": False}
    return {**detail, "message": detail["message"] + "; macOS had left its launch stopped, and it was resumed",
            "resumed": resumed, "launch_resumed": True}


def restart_app(*, answer_wait: float = 90.0, procs: Processes | None = None,
                env: Mapping[str, str] | None = None) -> tuple[str, dict]:
    """Restart iTerm2's app while its terminals stay, for an iTerm2 that stopped answering.

    When iTerm2 restores sessions through its session server (iTermServer), every terminal belongs
    to the server, not to the app: the app can be stopped, and opened again it reconnects to them,
    so the programs in them (a tmux client, a shell, a long job) never notice. The app is stopped
    with SIGKILL, because an app that stopped answering usually ignores a polite quit too.

    Refused, with nothing stopped, unless exactly one iTerm2 and one iTermServer run, the server
    holds at least one terminal and the app itself holds none (stopping it would end those), and
    while the Mac holds app launches back (launches_held), or while its list of registered apps
    (lsappinfo) does not answer, since the app could then not be opened again.
    The guard is what protects: a launch macOS held back runs again after the resume of this call's
    own launch (_wait_answer), but it is never registered with LaunchServices, so it does not answer
    and the restart still ends in failure. The server is not counted as the app's own when the app
    started it.
    Returns (outcome, detail): "success" when iTerm2 answers again and the server still holds as
    many terminals as before, "partial" when it holds fewer, "failure" otherwise; detail carries
    "message", "terminals_before" and "terminals_after"."""
    p = procs or Processes(env)
    apps, servers = p.app(), p.server()
    if len(apps) != 1:
        return "failure", {"message": f"expected one iTerm2 process, found {len(apps)}; nothing was stopped"}
    if len(servers) != 1:
        return "failure", {"message": "iTerm2's session server is not running (or more than one is), so "
                                      "stopping the app would end its terminals; nothing was stopped"}
    app, server = apps[0], servers[0]
    # the app may have started the server itself, so the server can be the app's own child. Stopping
    # the app does not end the server (that is what it is for), so it is not counted as the app's
    held, own = p.children(server), p.children(app, besides=(server,))
    if held <= 0:
        return "failure", {"message": "iTerm2's session server holds no terminal, so they belong to the "
                                      "app and would end with it; nothing was stopped"}
    if own != 0:
        return "failure", {"message": f"iTerm2 itself holds {own} process(es), which stopping it would end; "
                                      "nothing was stopped"}
    # ⛔ NEVER STOP AN APP THAT CANNOT BE STARTED AGAIN: while the Mac holds launches back, the new
    # iTerm2 would stay stopped and every window with it
    # ⛔ AND NEVER WHEN WHETHER THEY FINISH IS UNKNOWN: lsappinfo asks LaunchServices, the part that
    # holds launches back, so the day it does not answer is the day this guard matters most
    registered = p.registered()
    if registered is None:
        return "failure", {"message": "macOS's list of registered apps did not answer, so whether launches "
                                      "finish is unknown; nothing was stopped", "launches_held": None}
    held_back = launches_held(p.table(), registered, p.jobs())
    if held_back:
        return "failure", {"message": f"{held_back}; nothing was stopped", "launches_held": True}
    p.kill(app)
    for _ in range(40):
        if not p.alive(app):
            break
        p.sleep(0.25)
    else:
        return "failure", {"message": "iTerm2 did not stop"}
    opened = p.now()
    if not p.open():
        return "failure", {"message": "iTerm2 stopped, and could not be opened again"}
    answered, resumed = _wait_answer(p, answer_wait, opened)
    if not answered:
        return "failure", _resumed({"message": f"iTerm2 opened again but did not answer within {answer_wait:.0f} s",
                                    "terminals_before": held}, resumed)
    kept = p.children(server)
    return ("success" if kept >= held else "partial"), _resumed({
        "message": f"iTerm2 restarted; its session server holds {kept} of {held} terminals",
        "terminals_before": held, "terminals_after": kept}, resumed)


def start_app(*, answer_wait: float = 90.0, procs: Processes | None = None,
              env: Mapping[str, str] | None = None) -> tuple[str, dict]:
    """Open iTerm2 when it is not running, and wait until it answers.

    For an iTerm2 that something else ended (a crash, a signal to every process of the user): nothing
    is stopped, so nothing can be lost, and a running iTerm2 is left as it is ("skipped"). Returns
    (outcome, detail): "success" once it answers, "skipped" when it was running, "failure" when it
    could not be opened or did not answer within `answer_wait` seconds; detail carries "message"."""
    p = procs or Processes(env)
    if p.app():
        return "skipped", {"message": "iTerm2 is running; nothing was started"}
    opened = p.now()
    if not p.open():
        return "failure", {"message": "iTerm2 could not be opened"}
    answered, resumed = _wait_answer(p, answer_wait, opened)
    if not answered:
        return "failure", _resumed({"message": f"iTerm2 opened but did not answer within {answer_wait:.0f} s"},
                                   resumed)
    return "success", _resumed({"message": "iTerm2 was not running, and it is open and answering"}, resumed)


# --------------------------------------------------------------------------- one tab, its profile, its keys

_SELECT = '''tell application "iTerm2"
repeat with w in (get windows)
try
repeat with t in (get tabs of w)
repeat with s in (get sessions of t)
if (tty of s) is "{tty}" then
select t
select s
return (id of w) as text
end if
end repeat
end repeat
end try
end repeat
end tell
return ""'''


def select_tty(tty: str, *, env: Mapping[str, str] | None = None) -> int | None:
    """Make the tab and the session on this terminal the current ones of their window, and answer
    the window's id (bring the window itself forward with the window manager). None when no session
    is on it, or iTerm2 did not answer."""
    import re   # noqa: PLC0415
    if not re.fullmatch(r"/dev/tty[a-z0-9]+", tty or ""):
        return None
    out = (_osa(_SELECT.replace("{tty}", tty), 8, env=env) or "").strip()
    return int(out) if out.isdigit() else None


#: macOS's key codes on a US (ANSI) keyboard for the keys a binding here can name
_KEYCODES = {**dict(zip("asdfhgzxcv", range(10))), "b": 11, "q": 12, "w": 13, "e": 14, "r": 15,
             "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "9": 25, "7": 26,
             "8": 28, "0": 29, "o": 31, "u": 32, "i": 34, "p": 35, "l": 37, "j": 38, "k": 40, "n": 45,
             "m": 46}
_MODS = {"cmd": 0x100000, "ctrl": 0x40000, "alt": 0x80000, "opt": 0x80000, "shift": 0x20000}


def key_string(combo: str) -> str:
    """("cmd+f") -> how iTerm2 names that key in a key map: the character, the modifier flags and
    the key code ("0x66-0x100000-0x3"). Letters and digits, with cmd, ctrl, alt (or opt) and shift.
    Anything else raises ValueError."""
    *mods, key = [p.strip().lower() for p in (combo or "").split("+")]
    if key not in _KEYCODES or any(m not in _MODS for m in mods) or len(set(mods)) != len(mods):
        raise ValueError(f"not a key combination this can name: {combo!r}")
    flags = 0
    for m in mods:
        flags |= _MODS[m]
    return f"0x{ord(key):x}-0x{flags:x}-0x{_KEYCODES[key]:x}"


def hex_bindings(send_hex: Mapping[str, Sequence[int]]) -> dict[str, dict]:
    """{combination: bytes} as key map entries that send those bytes ("cmd+f": [0x0f, 0x2f] makes
    Cmd+F send Ctrl+O and then "/"). iTerm2 splits a binding's hex codes on spaces only, so a newline
    between them sends the first byte alone."""
    out = {}
    for combo, codes in send_hex.items():
        if not codes or any(not 0 <= int(c) <= 0xff for c in codes):
            raise ValueError(f"{combo}: bytes from 0x00 to 0xff")
        out[key_string(combo)] = {"Action": 11, "Text": " ".join(f"0x{int(c):02x}" for c in codes),
                                  "Version": 1, "Label": ""}
    return out


def _set_on_chat_tabs(setting, *, prefix: str, tmux: str, apply: bool, env: Mapping[str, str] | None) -> list[str] | None:
    """Give every iTerm2 tab that shows a tmux session named with `prefix` one setting of its own. `setting(profile)`
    answers the writer for a LocalWriteOnlyProfile, or None when the tab has it already. Answers the tmux sessions that
    lacked it, None when iTerm2's API did not answer or the `iterm2` package is missing."""
    try:
        import iterm2   # noqa: PLC0415
    except ImportError:
        return None
    names = tmux_by_tty(tmux=tmux, env=env)
    lacked: list[str] = []

    async def main(connection):
        app = await iterm2.async_get_app(connection)
        for w in app.terminal_windows:
            for t in w.tabs:
                for s in t.sessions:
                    name = names.get(await s.async_get_variable("tty") or "")
                    if not name or not name.startswith(prefix):
                        continue
                    write = setting(await s.async_get_profile())
                    if write is None:
                        continue
                    if apply:
                        lp = iterm2.LocalWriteOnlyProfile()
                        write(lp)
                        await s.async_set_profile_properties(lp)
                    lacked.append(name)

    return lacked if _run(iterm2, main) else None


def bind_chat_keys(send_hex: Mapping[str, Sequence[int]], *, prefix: str = "claude-", tmux: str = "tmux",
                   apply: bool = True, env: Mapping[str, str] | None = None) -> list[str] | None:
    """Give every iTerm2 tab that shows a tmux session named with `prefix` these key bindings
    (hex_bindings), as that session's own setting, so only those tabs have them and the profile and
    the session's other settings stay. Answers the tmux sessions whose tab changed; a tab that has the
    bindings already is left alone. With `apply` False nothing is changed and the answer is the
    sessions whose tab lacks them. None when iTerm2's API did not answer or the `iterm2` package is
    missing, and TmuxNotFound when tmux cannot be started.

    A program in fullscreen (the alternate screen) keeps its history to itself, so iTerm2's Cmd+F
    finds only what is on the screen; a binding that sends the program's own search keys instead is
    the use this was written for."""
    want = hex_bindings(send_hex)

    def setting(profile):
        have = dict(profile.key_mappings or {})
        if all(have.get(k) == v for k, v in want.items()):
            return None
        return lambda lp: lp.set_key_mappings({**have, **want})

    return _set_on_chat_tabs(setting, prefix=prefix, tmux=tmux, apply=apply, env=env)


#: iTerm2's title components, a sum of bits: the program in the foreground, and the ones that show a name
_TITLE_JOB, _TITLE_NAMES = 1 << 1, 1 << 0 | 1 << 6 | 1 << 11


def _short_title(components) -> int | None:
    """Pure. The components without the program's name, or None when there is nothing to take off: the title does not show
    the program, or shows nothing but it."""
    if not isinstance(components, int) or not components & _TITLE_JOB or not components & _TITLE_NAMES:
        return None
    return components & ~_TITLE_JOB


def shorten_chat_titles(*, prefix: str = "claude-", tmux: str = "tmux", apply: bool = True,
                        env: Mapping[str, str] | None = None) -> list[str] | None:
    """Take the program's name off the title of every iTerm2 tab that shows a tmux session named with `prefix`, as that
    tab's own setting, so the profile and every other tab stay. Answers the tmux sessions whose tab changed; with `apply`
    False nothing is changed and the answer is the sessions whose title still shows it. None when iTerm2's API did not
    answer or the `iterm2` package is missing, and TmuxNotFound when tmux cannot be started.

    In such a tab the program is always tmux, so every title ends in "(tmux)". With many tabs in one window iTerm2 cuts a
    title from the front, and that word was all that was left of each name."""
    def setting(profile):
        short = _short_title((profile.all_properties or {}).get("Title Components"))
        # the sum goes in as one component: a bit that iTerm2 sets and its package does not name yet is kept that way
        return None if short is None else lambda lp: lp.set_title_components([SimpleNamespace(value=short)])

    return _set_on_chat_tabs(setting, prefix=prefix, tmux=tmux, apply=apply, env=env)
