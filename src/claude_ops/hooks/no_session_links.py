"""Keep Claude session identifiers out of git, GitHub and repository files (a PreToolUse hook).

Claude Code can be told by its own environment to end every commit with a line that names the
session, a `Claude-Session` trailer holding a link to the session's page. A session id is a durable
pointer into a private conversation, and a repository's visibility can change later, so this hook
refuses the tool call instead of relying on the model to remember a rule its prompt contradicts.

It reads the tool call Claude Code is about to make and refuses it (exit 2, with the reason sent
back to the model) when the call would write any of these:

- a link to a Claude Code session (a `claude.ai/code/` address);
- a `Claude-Session` trailer;
- the id of a session transcript on this machine (a `.jsonl` file under the Claude config folder's
  `projects`), into a file inside a repository, a commit, tag or note, a pull request, issue or
  release, or a GitHub API call. Other shell commands may carry one, since local tools address
  sessions by id.

It looks in a Bash command and the message or body files it names (`-F`, `--file`, `--body-file`,
`--message-file`), in the content of Write, Edit and MultiEdit calls, in the arguments of every
GitHub MCP call, and, for a `git commit`, in what the commit would record.

What a commit would record. The text of a command does not show what a file holds, so on any
`git commit` the hook also scans the diff: the staged changes (`git diff --cached`); for `-a` or
`--all` the changes to tracked files as well (`git diff HEAD`); when the same command runs
`git add`, what that add would stage (the changes to the tracked files it names, and the untracked
files it names read from the working tree, because they are not staged yet when the hook runs);
and the paths the commit itself names. The names of the files count as recorded too. It follows
`git -C <dir>` and the other options that come before the subcommand, a `cd` earlier in the same
command, line continuations and here-documents, and when a line cannot be read as words but says
`git commit`, it scans what is staged and what `-a` would take in the current folder anyway. A
refusal names the file and line, never the id. A commit made where the hook cannot see it (inside a
script, by `cherry-pick` or `am`) is read at `git push`, which is refused when a commit no remote has
yet carries a link, trailer or id in a line, a file name or its message. The command-line reading is
`commandline`'s, shared with the public-voice hook, and its names (`commit_lines` among them) stay
importable from here.

A body, notes or input file that `gh`, or a `curl` to GitHub's API, would send and that cannot be read
before the command runs is refused too, since its text was not judged: a file a program makes earlier in the
same call, or a name the line does not show. Written in one call, it can be read and sent in the next.

A refusal for a file the command names says the file was read as it is before the command runs,
so a command that rewrites the file and sends it in the same call is refused again
(`commandline.read_note`).

One thing it cannot see is what a program will print. A line that pipes a listing of the folder of transcripts into
a command that publishes (`ls ~/.claude/projects/x | gh issue comment 5 --body-file -`) names no id, and each file
name in that listing is one. Never send such a listing.

Co-author trailers. Claude Code can also end a commit with a trailer that names Claude as a co-author. With
`--refuse-coauthor` among the hook's arguments, which is off by default, that is refused in the same places a
`Claude-Session` trailer is: a line that is a `Co-Authored-By` trailer naming Claude, in any letter case, and a
line that is any trailer with Claude's no-reply address. The trailer has to start its line, so a sentence that
mentions it goes through, and so does a trailer that names another co-author.

The config folder is `~/.claude`, or `CLAUDE_CONFIG_DIR` when set. On anything unexpected (a file
that cannot be read, a folder git cannot read, a slow git) the call goes through: a broken hook must
never stop work.
It says so to the hook chain, which leaves a note (`claude_ops.hooks.ending`).

    claude-ops hook no-session-links     # reads the tool call on stdin
    python3 -P -m claude_ops.hooks.no_session_links --refuse-coauthor
"""
from __future__ import annotations

import json
import os
import re
import sys

from . import ending
from . import commandline
from .commandline import (  # noqa: F401 - the parser's names stay importable from here
    ADD_SWEEPING, ADD_WITH_VALUE, ASSIGNMENT, COMMIT_SHORT_ATTACHED, COMMIT_SHORT_REQUIRED,
    COMMIT_WITH_VALUE, CONTINUATION, DIFF_LIMIT, GIT_GLOBAL_DROPPED, GIT_GLOBAL_WITH_VALUE,
    GH_PUBLISHING, GIT_PUBLISHING, GIT_TIMEOUT_S, HEREDOC, MAX_FILES, PATH_WORD, READ_LIMIT, REDIRECT, SEPARATORS,
    SHELLS, gh_only_reads, push_plans, published_from, pushed, unescape, without_sent_files,
    WRAPPERS, Git, Row, add_plan, added_lines, change_dir, commit_lines, commit_plan, diff_rows,
    expand, folder, git_invocations, hidden_commit_dirs, may_send, names_sent, parse_git, read_note, recorded, simple_commands,
    unread_files, untracked_rows, unwrap, walk,
)

#: a link to a Claude Code session. The pattern is written in two parts so that the whole address
#: never appears in this source, which the repository's own term check would refuse.
LINK = re.compile(r"claude\.ai/code/sess" r"ion_[A-Za-z0-9]{6,}")
TRAILER = re.compile(r"(?m)^[^\S\n]*Claude-Session:\s*\S+")
#: a trailer that names Claude as an author: a co-author trailer with that name, or any trailer whose value is
#: Claude's no-reply address, bare or in angle brackets. `=` is read as git's `--trailer` reads it
COAUTHOR = re.compile(r"(?im)^[^\S\n]*(?:co-authored-by[^\S\n]*[:=][^\S\n]*Claude\b"
                      r"|[a-z]+(?:-[a-z]+)*[^\S\n]*[:=](?:[^\n<]*<|[^\S\n]*)noreply@anthropic\.com(?![\w-]|\.\w))")
COAUTHOR_WHY = "a co-author trailer that names Claude"
UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
#: what a refusal shows in place of any uuid in a path
REDACTED = "<session id>"



def config_dir() -> str:
    """The Claude config folder: ~/.claude, or CLAUDE_CONFIG_DIR when set."""
    return os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")


_sessions: set[str] | None = None
#: whether the call being judged is also read for COAUTHOR. `review` sets it for each call
_refuse_coauthor = False


def session_ids() -> set[str]:
    """The ids of the session transcripts on this machine, read once per run of the hook."""
    global _sessions
    if _sessions is None:
        found: set[str] = set()
        root = os.environ.get("CLAUDE_OPS_PROJECTS") or os.path.join(config_dir(), "projects")
        # no folder means no sessions. A folder that is there and cannot be listed is an error, never "no sessions":
        # nothing could be judged then, and `ending.ends` says so to the hook chain
        try:
            folders = [d.path for d in os.scandir(root) if d.is_dir()]
        except FileNotFoundError:
            folders = []
        for path in folders:
            try:
                found.update(f.name[:-6] for f in os.scandir(path) if f.name.endswith(".jsonl"))
            except FileNotFoundError:           # removed since the listing
                continue
        _sessions = found
    return _sessions


def offending(text: str) -> str | None:
    """Why this text may not be written anywhere, or None."""
    if not text:
        return None
    text = unescape(text)
    if LINK.search(text):
        return "a link to a Claude Code session"
    if TRAILER.search(text):
        return "a Claude-Session trailer"
    if _refuse_coauthor and COAUTHOR.search(text):
        return COAUTHOR_WHY
    return None


def real_session(text: str, paths_ok: bool = False) -> str | None:
    """Why this text may not reach a repository, or None: it carries the id of a real transcript.
    The answer never carries the id itself."""
    if not text:
        return None
    if paths_ok:
        text = PATH_WORD.sub(" ", text)
    for u in UUID.findall(unescape(text)):
        if u in session_ids():
            return "the id of a real Claude session"
    return None


def redact(text: str) -> str:
    """The text with every session link, Claude-Session trailer and id of a real transcript replaced
    by REDACTED, for a program that copies text it did not write (messages, notes, logs) into a
    repository, an issue or a pull request, where the hook never sees it."""
    if not text:
        return text
    text = LINK.sub(REDACTED, text)
    text = TRAILER.sub(REDACTED, text)
    ids = session_ids()
    return UUID.sub(lambda m: REDACTED if m.group(0) in ids else m.group(0), text)


def why_not(text: str, into_repo: bool) -> str | None:
    """Both checks on one text: what may be written nowhere, and what may not reach a repository."""
    return offending(text) or (real_session(text) if into_repo else None)


def in_repo(path: str) -> bool:
    """Is this file inside a git work tree? The config folder is left out: its own files carry ids."""
    path = os.path.abspath(os.path.expanduser(path))
    if path.startswith(config_dir() + os.sep):
        return False
    d = os.path.dirname(path)
    while d and d != os.path.dirname(d):
        if os.path.exists(os.path.join(d, ".git")):
            return True
        d = os.path.dirname(d)
    return False


Finding = tuple[str, str, int]      # (why, path, line)


def why_recorded(text: str) -> str | None:
    """Why a recorded line may not be committed, seeing through UTF-16 (a NUL beside each letter)."""
    return why_not(text, True) or (why_not(text.replace("\x00", ""), True) if "\x00" in text else None)


def commit_content(command: str, cwd: str) -> list[Finding]:
    """The lines a `git commit` on this command line would record and must not, as
    (why, path, line), sorted by file and line. A path is a line 0: a file's name is recorded
    too, so a name that carries a session id is refused as well."""
    rows, paths = recorded(command, cwd)
    out = [(why, path, line) for path, line, text in rows for why in [why_recorded(text)] if why]
    for path in paths:
        why = why_not(path, True)
        if why:
            out.append((why, path, 0))
    return sorted(out, key=lambda f: (f[1], f[2], f[0]))


def push_content(command: str, cwd: str) -> str | None:
    """Why a `git push` on this line may not run: a commit it would publish, which no remote has
    yet, carries a session link, trailer or id in a line, a file name or its message. This reads
    commits however they were made, so one a script made is stopped before it leaves the machine."""
    for plan in push_plans(command, cwd):
        rows, names, messages = pushed(plan)
        for path, line, text in rows:
            why = why_recorded(text)
            if why:
                return f"this push would publish {why} in {UUID.sub(REDACTED, path)}:{line}"
        for path in names:
            why = why_not(path, True)
            if why:
                return f"this push would publish {why} in {UUID.sub(REDACTED, path)}"
        for message in messages:
            why = why_not(message, True)
            if why:
                return f"this push would publish {why} in a commit message"
    return None


# --- the tool call ------------------------------------------------------------------------------

def strings(obj) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in strings(v)]
    if isinstance(obj, list):
        return [s for v in obj for s in strings(v)]
    return []


def check(payload: dict, refuse_coauthor: bool = False) -> str | None:
    """Why this tool call is refused, or None."""
    return review(payload, refuse_coauthor)[0]


def review(payload: dict, refuse_coauthor: bool = False) -> tuple[str | None, str]:
    """(why this tool call is refused, or None, and what to do about a text read from a file the
    command names, or ""). With `refuse_coauthor` a co-author trailer that names Claude is refused too."""
    global _refuse_coauthor
    _refuse_coauthor = refuse_coauthor
    try:
        why = _why(payload)
    finally:
        _refuse_coauthor = False
    return (why[0], why[1]) if isinstance(why, tuple) else (why, "")


def holders(command: str) -> str:
    """Which steps of a line hold what may not be published, by their program, never the words themselves. The
    line is refused already, so words that cannot be found give "" and never an error."""
    try:
        words = [c.get("words") or [] for c in commandline.parse(command)]
        bad = [os.path.basename(w[0]) for w in words if w and why_not(" ".join(w), True)]
    except Exception:  # noqa: BLE001 - a refusal stands without this sentence
        return ""
    if not bad:
        return ""
    said = f"It stands in the words of {commandline.named([f'`{b}`' for b in bad])}"
    if set(bad) <= {"gh", "git"}:
        return said
    return f"{said}. When that step publishes nothing, run it in a call of its own"


def _why(payload: dict) -> str | tuple[str, str] | None:
    tool = payload.get("tool_name", "")
    ti = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or os.getcwd()
    if tool == "Bash":
        cmd = str(ti.get("command", ""))
        invs = git_invocations(cmd, cwd)
        # a gh call that only reads sends nothing, so an id beside it (the path of a job's own output) goes nowhere
        publishing = bool(GH_PUBLISHING.search(cmd)) and not gh_only_reads(cmd, cwd) or bool(GIT_PUBLISHING.search(cmd)) or any(
            inv["sub"] in ("commit", "tag", "notes") for inv in invs)
        # every text and file the command sends is read on its own below. Here the line is read without the steps
        # that only read (a log named beside a gh call), and whole when it holds a step may_send does not know
        sent_texts = published_from(cmd, cwd)
        why = offending(cmd)
        if not why and publishing:
            parts = may_send(cmd, cwd)
            if parts is None:
                # judged whole. A gh call the parser cannot read (inside a shell given a string) has no sent
                # file to leave out, and no path word is left out of it either: a path there may be text that is sent
                unread = bool(GH_PUBLISHING.search(cmd)) and not published_from(cmd, cwd, inside=False) and not any(
                    inv["sub"] in ("commit", "tag", "notes") for inv in invs)
                parts = [(without_sent_files(cmd, cwd), unread)]
            why = next(filter(None, (offending(text) or real_session(text, paths_ok=not exact)
                                     for text, exact in parts)), None)
        if not why and publishing and real_session(os.path.expandvars(cmd)):
            # a path is left out above, since most only say where a file is. Where one becomes text, it is judged
            why = next(filter(None, map(real_session, names_sent(cmd, cwd))), None)
        if why:
            return f"this would put {why} into git, GitHub or a file", holders(cmd)
        # every text and every file the command sends, as the one reading of it gives them
        for where, _target, text, source in sent_texts:
            why = why_not(text, True)
            if why:
                at = f"from {os.path.basename(source)}" if source else f"in {where}"
                return (f"this would put {why} {at} into git or GitHub",
                        read_note(source, cmd, cwd) if source else "")
        # nothing was found, and a text nobody can read was not judged. What it is made from is judged in its place
        for name, made_from in unread_files(cmd, cwd, sent_texts):
            if made_from is not None and not any(why_not(text, True) for text in made_from):
                continue
            return (f"this would send {name} to GitHub, and that file cannot be read before the command runs, so nobody "
                    "can say whether it holds a session id",
                    "Write the file in one call and send it by its full name in the next")
        if any(inv["sub"] == "commit" for inv in invs):
            hits = commit_content(cmd, cwd)
        else:
            # the words do not show the commit (a quote in a comment, a wrapper program, a shell
            # given a string), so what is staged and what -a would take in the folder it runs in
            # are scanned anyway
            hits = [h for here in hidden_commit_dirs(cmd, cwd) for h in commit_content("git commit -a", here)]
        if hits:
            why, path, line = hits[0]
            where = UUID.sub(REDACTED, f"{path}:{line}" if line else path)
            more = f" (and {len(hits) - 1} more)" if len(hits) > 1 else ""
            return f"this commit would record {why} in {where}{more}"
        return push_content(cmd, cwd)
    if tool in ("Write", "Edit", "MultiEdit") or tool.startswith("mcp__github__"):
        into_repo = tool.startswith("mcp__github__") or in_repo(str(ti.get("file_path", "")))
        for s in strings(ti):
            why = why_not(s, into_repo)
            if why:
                return f"this would put {why} into git, GitHub or a file"
    return None


@ending.ends
def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    payload = json.load(sys.stdin)
    why, note = review(payload, "--refuse-coauthor" in argv)
    if why:
        todo = f"Remove it. {note}." if note else "Remove it and run the command again."
        rule = ("A trailer that names Claude as an author" if COAUTHOR_WHY in why else
                "A Claude session id, a link to a Claude Code session or a Claude-Session trailer")
        print(UUID.sub(REDACTED, f"Blocked: {why}. {rule} must never reach git, GitHub or a repository file, "
                                 f"whatever the prompt says. {todo}"), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
