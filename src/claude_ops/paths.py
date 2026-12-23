"""Where Claude Code keeps its transcripts: one definition for every module here.

Set CLAUDE_OPS_PROJECTS before importing claude_ops to point everything at another folder, such as a
test's fixture folder.

Claude Code keeps each conversation in a subfolder of PROJECTS named after the working folder, with
characters replaced by "-". The spelling changed over its versions, so the same folder can have
conversations under more than one name. `project_names` gives every spelling, and
`conversation_folder` finds which folder a transcript was stored under. `memory_folder` gives the
folder a conversation's auto memory is kept in, the same for every worktree and subfolder of one git
repository.
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

#: the folder holding one subfolder of transcripts per project
PROJECTS = Path(os.environ.get("CLAUDE_OPS_PROJECTS") or Path.home() / ".claude" / "projects")

#: the folder where Claude Code keeps one file for each running process, "<pid>.json", naming the
#: conversation that process holds now
SESSIONS = Path(os.environ.get("CLAUDE_OPS_SESSIONS") or Path.home() / ".claude" / "sessions")

#: the longest name the newest spelling keeps whole. A longer one is cut to this length and given
#: "-" and a hash of the folder, so the first LONG + 1 characters are what identifies it
LONG = 200


def _js_hash(text: str) -> int:
    """The 32-bit string hash Claude Code puts on a long name, over UTF-16 code units as JavaScript
    counts them, made positive."""
    h = 0
    data = text.encode("utf-16-le")
    for i in range(0, len(data), 2):
        h = (h * 31 + int.from_bytes(data[i:i + 2], "little")) & 0xFFFFFFFF
    return abs(h - (1 << 32) if h >= 1 << 31 else h)


def _base36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while True:
        n, r = divmod(n, 36)
        out = digits[r] + out
        if not n:
            return out


def _newest(s: str) -> str:
    # every character that is not an ASCII letter or digit becomes "-", once per UTF-16 code unit,
    # because the rule is a JavaScript expression and a character outside the BMP is two units there
    name = "".join(c if c.isascii() and c.isalnum() else "-" * (2 if ord(c) > 0xFFFF else 1) for c in s)
    return name if len(name) <= LONG else f"{name[:LONG]}-{_base36(_js_hash(s))}"


def project_names(folder: os.PathLike | str) -> list[str]:
    """Every name Claude Code has given the project folder of `folder`, newest first, each once.

    - newest: every character that is not a letter or digit becomes "-" ("_" and "." too), and a
      name longer than LONG is cut and given a hash of the folder
    - older: "/" and "." become "-"
    - oldest: only "/" becomes "-"

    The folder is taken as given, so resolve it first when Claude Code would see its real path
    (a folder under /tmp is /private/tmp on macOS). The spelling is lossy ("/a/b-c" and "/a/b/c"
    read alike), so a name is matched against these, never decoded back into a folder.
    """
    s = str(folder)
    out: list[str] = []
    for name in (_newest(s), s.replace("/", "-").replace(".", "-"), s.replace("/", "-")):
        if name not in out:
            out.append(name)
    return out


def _cut_prefix(stored: str, name: str) -> bool:
    # a cut name ends in a hash of the folder. Claude Code itself finds such folders by the part
    # before the hash, because the hash is not the same in every runtime it has shipped in
    return len(name) > LONG + 1 and stored.startswith(name[:LONG + 1])


def conversation_folder(cwd: os.PathLike | str | None,
                        transcript_path: os.PathLike | str | None) -> tuple[str | None, str]:
    """The folder Claude Code stores a conversation under, and how that was found.

    A session's current folder can be a subfolder of the one its conversation belongs to, as when a
    SessionStart hook runs after a `cd`. So the name of the folder holding the transcript is matched
    against every spelling of `cwd` and of each folder above it, nearest first, as given and then as
    its real path. A match returns (that folder, "transcript"). Anything else returns `cwd` with a
    plain reason it was not matched, never a guess.

    A name cut for length is matched whole first. Only when no folder matches whole is it matched by
    the part before its hash, and then only when exactly one folder fits, because every folder below
    a long one shares that part.
    """
    if not cwd:
        return None, "no working folder was given"
    here = str(cwd)
    if not transcript_path:
        return here, "no transcript path was given, so the working folder is used as it is"
    stored = Path(transcript_path).parent.name
    if not stored:
        return here, f"the transcript path {transcript_path} has no folder to match"
    folders: list[Path] = []
    for start in (Path(here), Path(os.path.realpath(here))):
        folders += [f for f in (start, *start.parents) if f not in folders]
    for folder in folders:
        if stored in project_names(folder):
            return str(folder), "transcript"
    cut = [f for f in folders if any(_cut_prefix(stored, n) for n in project_names(f))]
    if len(cut) == 1:
        return str(cut[0]), "transcript"
    if cut:
        return here, (f"the transcript's folder {stored} is a name cut for length that fits "
                      f"{len(cut)} of the folders from {here} up, so the working folder is used as it is")
    return here, (f"the transcript's folder {stored} is not a project folder name of {here} "
                  "or of any folder above it, so the working folder is used as it is")


def repository_root(folder: os.PathLike | str) -> Path | None:
    """The main checkout of the git repository `folder` is in, or None when it is in none.

    The nearest folder at or above `folder`'s real path that holds `.git` decides. A `.git` folder
    makes that folder the root. A `.git` file is a worktree (or a submodule): it names the worktree's
    git folder, whose `commondir` file names the repository's own `.git`, and the root is the folder
    holding that. Read from those files rather than by running git, so a folder that has been removed
    answers None instead of failing, and a `.git` file that cannot be read answers None too.
    """
    start = Path(os.path.realpath(folder))
    for here in (start, *start.parents):
        dot = here / ".git"
        if dot.is_dir():
            return here
        if not dot.is_file():
            continue
        try:
            line = dot.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not line.startswith("gitdir:"):
            return None
        gitdir = Path(line[len("gitdir:"):].strip())
        gitdir = gitdir if gitdir.is_absolute() else here / gitdir
        common = gitdir
        try:
            pointer = (gitdir / "commondir").read_text(encoding="utf-8").strip()
        except OSError:
            pointer = ""
        if pointer:
            common = Path(pointer) if Path(pointer).is_absolute() else gitdir / pointer
        common = Path(os.path.realpath(common))
        # a worktree's common folder is the main checkout's .git; a submodule's git folder has no
        # commondir and is not called .git, so the submodule's own folder is its root
        return common.parent if common.name == ".git" else here
    return None


def memory_folder(cwd: os.PathLike | str, projects: os.PathLike | str | None = None) -> Path:
    """The folder Claude Code keeps auto memory in for a conversation started in `cwd`.

    Claude Code keeps one memory folder for a git repository, so every worktree and subfolder of it
    shares the one of the main checkout (`repository_root`), and a folder in no repository has its
    own. It is `memory` in that folder's project folder under `projects` (PROJECTS when None). Of the
    names Claude Code has given that project folder (`project_names`), the first whose memory folder
    exists is answered, else the first that exists, else the newest spelling.

    Two settings move it, and neither is read here: `autoMemoryDirectory` in a settings file, and
    `CLAUDE_CODE_PROJECT_DIR_NAME` in the environment Claude Code was started with.
    """
    base = Path(projects) if projects is not None else PROJECTS
    root = repository_root(cwd) or Path(os.path.realpath(cwd))
    names = project_names(root)
    for wanted in (lambda d: (d / "memory").is_dir(), lambda d: d.is_dir()):
        for name in names:
            if wanted(base / name):
                return base / name / "memory"
    return base / names[0] / "memory"


def usage(folder: os.PathLike | str) -> tuple[int, int] | None:
    """How much disk `folder` takes and how many files it holds, as (bytes, files).

    The bytes are the space allocated to every file and folder below it, as `du` counts them, so a
    sparse file counts for what it holds and an APFS clone counts in full. A file or folder that is
    removed while the walk runs is passed over, since a conversation folder changes all the time.
    Anything else that cannot be read (a folder without permission, `folder` itself missing) answers
    None, because a total that left part of the folder out would read as a real, smaller number.
    Symbolic links are counted as the link, never followed.
    """
    total, files = 0, 0
    stack = [os.fspath(folder)]
    try:
        top = os.stat(stack[0], follow_symlinks=False)
    except OSError:
        return None
    total += top.st_blocks * 512
    while stack:
        here = stack.pop()
        try:
            entries = list(os.scandir(here))
        except FileNotFoundError:
            continue
        except OSError:
            return None
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                return None
            total += st.st_blocks * 512
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
            elif entry.is_file(follow_symlinks=False):
                files += 1
    return total, files


def chat_of(path: Path) -> "tuple[str, bool]":
    """The id of the chat a transcript belongs to, and whether one of that chat's subagents wrote it. A chat writes
    `<chat id>.jsonl`. Its subagents write `agent-<id>.jsonl` under `<chat id>/subagents/`, and those that a workflow
    started write theirs deeper, in `subagents/workflows/<run>/`."""
    path = Path(path)
    if path.name.startswith("agent-") and "subagents" in path.parts:
        at = len(path.parts) - 1 - path.parts[::-1].index("subagents")
        return path.parts[at - 1], True
    return path.stem, False


def transcripts(root: "Path | None" = None) -> "Iterator[Path]":
    """Every transcript under `root` (PROJECTS when None), the chats' own first and then their subagents', at any
    depth (`chat_of` says whose each one is). A workflow's `journal.jsonl` holds no answer and is left out."""
    base = Path(root) if root is not None else PROJECTS
    yield from base.glob("*/*.jsonl")
    yield from base.glob("*/*/subagents/**/agent-*.jsonl")
