"""Flows for pull requests, run by `claude_ops.hooks.flows`.

    "pr-squash": {"function": "claude_ops.hooks.pr_flows:squash"},
    "pr-body": {"function": "claude_ops.hooks.pr_flows:body",
                "settings": {"repositories": ["example-org/*"], "words": ["\\\\b(part of|closes) #\\\\d+"],
                             "say": "Name its issue: Part of #N."}},
    "pr-cost": {"function": "claude_ops.hooks.pr_flows:body",
                "settings": {"paths": ["src/*/hooks/*.py"], "words": ["before", "after", "memory", "processes"],
                             "say": "State what one run costs before and after."}}

`body` asks for every pattern of `words` (any case) in the body of a new or edited pull request. `repositories` (all
when absent) limits it, and so does `paths`: then only a new pull request counts whose branch changes a matching file.
`entries` names files, such as a change log entry, whose text counts like the body's when the branch of a new pull
request adds them. Where the same line commits, the entries count as they lie in the folder, and a line that may write one itself passes.
`instead` lists patterns of which any one stands for all of `words`.
Without `words` nothing is held, and neither is a body, a repository or a branch that cannot be read from here: a body
with a command's output in it, for example, or a file that an earlier step of the line may have changed.
"""
from __future__ import annotations

import fnmatch
import os
import re

from claude_ops import github_remote
from claude_ops.hooks import commandline, flows, merge_gate
from claude_ops.hooks.git_flows import ask

PR_TOOL = re.compile(r"mcp__\w*github\w*__(create|update)_pull_request", re.I)
MERGE_TOOL = re.compile(r"mcp__\w*github\w*__merge_pull_request", re.I)
MERGE_PATH = re.compile(r"/?repos/[^/]+/[^/]+/pulls/[^/]+/merge/?(?:\?.*)?")
#: pull requests in the REST API: the list for a new one, a number for a change
PULLS_PATH = re.compile(r"/?repos/([^/]+)/([^/]+)/pulls(?:/(\d+))?/?")
COMMENT = re.compile(r"<!--.*?-->", re.S)


def squash(call: flows.Call):
    """A merge that squashes, in any of the ways to ask for it."""
    moment = held = False
    if MERGE_TOOL.fullmatch(call.tool):
        moment, held = True, str(call.input.get("merge_method")).lower() == "squash"
    for cmd, _here in call.steps() if "merge" in call.command else []:
        words = merge_gate.as_program(cmd["words"])
        program = os.path.basename(words[0])
        if "--help" in words or "-h" in words:
            continue
        if program == "claude-ops" and words[1:2] == ["merge"]:
            moment, held = True, held or merge_gate.option(words, "--method") == "squash"
        if program != "gh":
            continue
        words, _repo = commandline._gh_words(words)
        if words[1:3] == ["pr", "merge"]:
            moment, held = True, held or _gh_squashes(words[3:])
        elif words[1:2] == ["api"] and any(MERGE_PATH.fullmatch(w) for w in words):
            moment, held = True, held or any(re.search(r"(?:^|[?&])merge_method=squash\b", w) for w in words)
        elif words[1:3] == ["api", "graphql"] and "mergePullRequest" in " ".join(words):
            moment, held = True, held or bool(re.search(r"\bSQUASH\b", " ".join(words)))
    if held:
        return flows.Hold("A squash makes one new commit, so a check that follows the parents of a merge finds no earlier run, "
                          "and branches built on this one conflict. Merge with --merge.")
    return flows.Pass() if moment else None


def _gh_squashes(words: list[str]) -> bool:
    valued, rest = merge_gate.VALUE_OPTIONS["gh"], iter(words)
    for w in rest:
        if w in valued:
            next(rest, None)
        elif w in ("--squash", "--squash=true"):
            return True
        elif w.startswith("-") and not w.startswith("--"):
            for at, letter in enumerate(w[1:], 1):   # bundled: -sd, or -st with its title as the next word
                if letter == "s":
                    return True
                if "-" + letter in valued:
                    if at == len(w) - 1:
                        next(rest, None)
                    break
    return False


def _slug_of(folder: str) -> str:
    return (github_remote.slug(ask(folder, "remote", "get-url", "origin")) or "").lower()


#: programs that change no file besides the one their output goes to. After any other one, a body file may be new
STILL = {"cat", "echo", "printf", "git", "gh", "sleep", "true", "test", "[", "export", "mkdir", "ls", "head", "tail", "grep", "wc",
         "date", "set", "tr", "cut", "jq"}
LEFT = re.compile(r"\$[A-Za-z_({]|`")
#: a here-document whose word has no quotes, so the shell fills in its text
_FILLED_IN = re.compile(r"<<-?\s*[^\s'\"\\<-]")


def _document(text: str, command: str) -> str | None:
    """The text of a here-document as the shell gives it on, or None when it fills something in."""
    return None if LEFT.search(text) and _FILLED_IN.search(command) else text


#: commands that give the variables they name a value which the line does not tell
SETTERS = {"read", "mapfile", "readarray", "for", "select", "printf", "getopts", "unset", "let"}


def _changed(text: str, call: flows.Call, cmd: dict) -> bool:
    """Whether the text holds a variable that an earlier command changed in a way the line does not tell."""
    used = {m.group(1) or m.group(2) for m in commandline.VARIABLE.finditer(text)}
    for step in commandline.parse(call.command)[:cmd["at"]] if used else []:
        words = step["words"]
        setter = next((at for at, w in enumerate(words) if w in SETTERS), len(words))
        if used & set(words[setter + 1:]) or any(w.startswith(f"{n}+=") or w.startswith(f"{n}=") and w.endswith("$")
                                                 for w in words for n in used):
            return True
    return False


def _filled(text: str, call: flows.Call, cmd: dict) -> str | None:
    """A body typed on the line as the shell sends it, or None when the line does not tell it."""
    inside = re.fullmatch(r"\$\(\s*cat << (.*?)\s*\)\s*", text, re.S)
    if inside:
        return _document(inside.group(1), call.command)
    if "$'" in call.command and "$" in text:
        return None
    if f"'{text}'" in call.command:
        return text
    if text.endswith("$") or _changed(text, call, cmd):
        return None                                  # `$(...)` without quotes leaves its `$` at the end of the word
    text = commandline.VARIABLE.sub(lambda m: cmd["names"].get(m.group(1) or m.group(2), m.group(0)), text)
    return None if LEFT.search(text) else text


def _held_by(name: str, cmd: dict, here: str, call: flows.Call) -> str | None:
    """The text of a body file at the moment the command reads it, or None when that is not known."""
    if name in commandline.STDIN_NAMES:
        return None if cmd["heredoc"] is None or cmd["piped"] else _document(cmd["heredoc"], call.command)
    if _changed(name, call, cmd):
        return None
    name = commandline.expand(name, cmd["names"])
    if name.startswith("-") or re.search(r"[$`]", name) or "<(" in commandline.without_heredoc_bodies(call.command):
        return None
    path, text, wrote = os.path.normpath(os.path.join(here, name)), None, False
    for step, at in call.steps():
        if step["at"] >= cmd["at"]:
            break
        words, program = step["words"], os.path.basename(step["words"][0])
        into = [os.path.normpath(os.path.join(at, commandline.expand(w, step["names"]))) for w in step["writes"]]
        if program not in STILL or any("$" in w or "`" in w for w in into):
            return None
        if path in into:
            if wrote or words != ["cat"] or step["heredoc"] is None or step["appends"] or step["piped"]:
                return None
            wrote, text = True, _document(step["heredoc"], call.command)
        elif program in ("git", "gh") and any(os.path.basename(w) == os.path.basename(path) for w in words[1:]):
            return None                              # a checkout or a download may bring the file
    if wrote:
        return text
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(commandline.READ_LIMIT)
    except OSError:
        return None


def _asks(call: flows.Call) -> list[dict]:
    """Each pull request the call opens or gives a new body: its body (None when nobody can read it here), its
    repository ("" when nobody can read it, None for the one of the folder), its folder, and its base and head."""
    tool = PR_TOOL.fullmatch(call.tool)
    if tool:
        given = call.input
        if tool.group(1).lower() == "update" and given.get("body") is None:
            return []
        return [{"new": tool.group(1).lower() == "create", "body": str(given.get("body") or ""), "folder": call.cwd,
                 "slug": f"{given.get('owner')}/{given.get('repo')}".lower(), "base": given.get("base"), "head": given.get("head")}]
    if "gh" not in call.command or not re.search(r"\bpr\b|/pulls", call.command):
        return []
    found = []
    for cmd, here in call.steps():
        if os.path.basename(cmd["words"][0]) != "gh":
            continue
        words, repo = commandline._gh_words(cmd["words"])
        one = _by_api(words, cmd, call) if words[1:2] == ["api"] else _by_pr(words, cmd, here, call)
        if one:
            repo = commandline.expand(repo or cmd["env"].get("GH_REPO") or "", cmd["names"])
            slug = "" if re.search(r"[$`]", repo) else "/".join(repo.split("/")[-2:]).lower() or None
            found.append({"slug": slug, "folder": here, **one})
    return found


def _by_pr(words: list[str], cmd: dict, here: str, call: flows.Call) -> dict | None:
    if words[1:2] != ["pr"] or words[2:3] not in (["create"], ["new"], ["edit"]) or "--help" in words:
        return None
    text, name = merge_gate.option(words, "-b", "--body"), merge_gate.option(words, "-F", "--body-file")
    if words[2] == "edit" and text is None and name is None:
        return None
    body = _filled(text, call, cmd) if text is not None else _held_by(name, cmd, here, call) if name else None
    return {"new": words[2] != "edit", "body": body, "base": merge_gate.option(words, "-B", "--base"),
            "head": merge_gate.option(words, "-H", "--head")}


def _by_api(words: list[str], cmd: dict, call: flows.Call) -> dict | None:
    """The same for `gh api repos/<owner>/<name>/pulls -f title=... -f body=...`."""
    path = next((m for w in words[2:] if (m := PULLS_PATH.fullmatch(commandline.expand(w, cmd["names"])))), None)
    fields = {w.partition("=")[0]: (flag, w.partition("=")[2]) for flag, w in zip(words, words[1:])
              if flag in commandline.GH_API_FIELDS and "=" in w}
    if not path or (merge_gate.option(words, "-X", "--method") or "").upper() == "GET":
        return None
    new = path.group(3) is None
    if "body" not in fields and not (new and "title" in fields):
        return None
    flag, text = fields.get("body", ("", ""))
    of_file = flag in ("-F", "--field") and text.startswith("@")
    slug = f"{path.group(1)}/{path.group(2)}".lower()
    return {"new": new, "body": None if of_file or "--input" in words else _filled(text, call, cmd),
            "base": fields.get("base", ("", None))[1], "head": fields.get("head", ("", None))[1],
            **({} if "{" in slug or ":" in slug else {"slug": "" if "$" in slug else slug})}


def _changes(pr: dict, patterns: list[str]) -> bool:
    """Whether the branch of a new pull request changes a file that matches, as the folder's own git knows it."""
    return bool(_files(pr, patterns)[0])


def _files(pr: dict, patterns: list[str], *only: str) -> tuple[list[str], str]:
    """The matching files that the branch of a new pull request changes, and the branch's name in git."""
    head = str(pr["head"] or "HEAD").split(":")[-1]
    if not pr["new"] or (pr["slug"] and _slug_of(pr["folder"]) != pr["slug"]):
        return [], head
    bases = [f"origin/{pr['base']}"] if pr["base"] else ["origin/HEAD", "origin/main", "origin/master"]
    # the first base there is, also when nothing differs from it: an older one would show what it has long had
    base = next((b for b in bases if ask(pr["folder"], "rev-parse", "--verify", "-q", b)), None)
    names = ask(pr["folder"], "-c", "core.quotePath=false", "diff", "--name-only", *only, f"{base}...{head}", "--") if base else ""
    return [n for n in names.splitlines() if any(fnmatch.fnmatch(n, p) for p in patterns)], head


def _added_text(pr: dict, patterns: list[str]) -> str:
    """What the matching files that the branch adds hold, in the commit and not in the folder."""
    names, head = _files(pr, patterns, "--diff-filter=A")
    return "\n".join(ask(pr["folder"], "show", f"{head}:{n}") or "" for n in names)


def _commits(call: flows.Call) -> bool:
    return any(os.path.basename(cmd["words"][0]) == "git" and "commit" in cmd["words"][1:] for cmd, _ in call.steps())


def _top(pr: dict) -> str:
    return (ask(pr["folder"], "rev-parse", "--show-toplevel") or "").strip() or pr["folder"]


def _in_folder(pr: dict, patterns: list[str]) -> str:
    """What the entries of the branch hold as they lie in the folder: those it adds, also when repaired since the last
    commit, and those that are new and in no commit yet."""
    top = _top(pr)
    names = set(_files(pr, patterns, "--diff-filter=A")[0])
    rows = (ask(pr["folder"], "status", "--porcelain", "-z", "--untracked-files=all") or "").split("\0")
    names |= {row[3:] for row in rows if row[:2] in ("??", "A ", "AM") and any(fnmatch.fnmatch(row[3:], p) for p in patterns)}
    text = ""
    for name in sorted(names):
        try:
            with open(os.path.join(top, name), encoding="utf-8", errors="replace") as f:
                text += "\n" + f.read(100_000)
        except OSError:
            continue  # deleted, a folder or a link to nothing
    return text


#: programs that name a file without writing it
_READ_ONLY = {"git", "gh", "cat", "ls", "grep", "head", "tail", "echo", "printf", "wc"}
#: calls in inline code that act on a file and put no text into it, which `commandline` counts as writes
_NO_TEXT = re.compile(r"""(?<![\w/-])(?:remove|unlink|rmdir|removedirs|rmtree|rm|rm_rf|delete|chmod|chown|utime|"""
                      r"""copymode|copystat|mkdir|mkdir_p|makedirs|touch|truncate|"""
                      r"""rename|renames|replace|move|mv|link|symlink|symlink_to|hardlink_to)(?:Sync)?(?=\s*[('"])""")


def _writes_entry(call: flows.Call, pr: dict, patterns: list[str]) -> bool:
    """Whether the line itself may write a matching file: a redirection to one, a program that names one and may write
    it, a script on the line that names the entries' folder, a copy or move that puts one into a folder, or inline
    code that writes one. Code that only removes, moves or links it or changes its mode does not count, and
    neither does code that moves a finished file into its place: the line does not show that text."""
    top = os.path.realpath(_top(pr))
    folders = [p.split("*")[0] for p in patterns]
    in_repo = lambda path: os.path.relpath(os.path.realpath(path), top)
    paths = [os.path.join(here, path) for program, code, here in commandline.inline_programs(call.command, call.cwd)
             for path in commandline.code_write_targets(program, _NO_TEXT.sub("_", code))
             if not commandline.unknown_start(path)]
    for cmd, here in call.steps():
        words = cmd["words"]
        program = os.path.basename(words[0]) if words else ""
        named = [*cmd["writes"], *cmd.get("appends", [])]
        if program and program not in _READ_ONLY:
            plain = [w for w in words[1:] if not w.startswith("-")]
            named += plain
            # the line does not tell a folder from a new file's name, so the destination is read as a folder only when
            # a pattern's files lie in it, and as the file itself otherwise
            if program in ("cp", "mv") and plain and any(
                    fnmatch.fnmatch(in_repo(os.path.join(here, commandline.expand(plain[-1], cmd["names"]))),
                                    os.path.dirname(p) or ".") for p in patterns):
                named += [os.path.join(plain[-1], os.path.basename(commandline.expand(w, cmd["names"]).rstrip("/")))
                          for w in plain[:-1]]
            if any(f and f in str(cmd.get("heredoc") or "") for f in folders):
                return True
        paths += [os.path.join(here, commandline.expand(target, cmd["names"])) for target in named]
    return any(fnmatch.fnmatch(name, p) for name in map(in_repo, paths) for p in patterns)


def body(call: flows.Call):
    """The body of a pull request says what the settings ask for."""
    words = call.settings.get("words")
    if not words:
        return None
    moment = False
    for pr in _asks(call):
        if "paths" in call.settings and not _changes(pr, call.settings["paths"]):
            continue
        if "repositories" in call.settings:
            slug = _slug_of(pr["folder"]) if pr["slug"] is None else pr["slug"]
            if not slug or not any(fnmatch.fnmatch(slug, str(r).lower()) for r in call.settings["repositories"]):
                continue
        moment = True
        if pr["body"] is None:
            continue
        text = COMMENT.sub("", pr["body"])
        missing = [w for w in words if not re.search(w, text, re.I)]
        if missing and "entries" in call.settings:
            patterns, commits = call.settings["entries"], _commits(call)
            if commits and _writes_entry(call, pr, patterns):
                continue  # the entry is written by this very line, so nobody can read it yet
            text += "\n" + COMMENT.sub("", _in_folder(pr, patterns) if commits else _added_text(pr, patterns))
            missing = [w for w in words if not re.search(w, text, re.I)]
        instead = call.settings.get("instead")  # only a list: a text would be read as one pattern for each letter
        if isinstance(instead, list) and any(re.search(w, text, re.I) for w in instead):
            missing = []
        if missing:
            return flows.Hold(f"The body of this pull request lacks: {', '.join(missing)}. {call.settings.get('say', '')}".strip())
    return flows.Pass() if moment else None
