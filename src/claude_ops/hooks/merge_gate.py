"""Refuse a session's own merge of a pull request in a repository that merges only through its ship
tool (a PreToolUse hook).

Some repositories merge only through a ship script: it takes a lock, runs the whole test suite on
the branch rebased onto the newest main branch, merges, and then lands what the merge needs (a
database change, a deploy). A merge typed by hand skips the suite and the lock, so the main branch
can go red under every ship waiting behind the lock, and each of them then holds on that red. This
hook refuses such a call (exit 2, with the reason sent back to the model):

- `claude-ops merge <n> --repo <repo>` (or run in a clone of it, with no --repo);
- `gh pr merge` with `-R`/`--repo <repo>` (or run in a clone of it);
- `gh api` with `-X PUT` (or `--method PUT`) on `repos/<repo>/pulls/<n>/merge`;
- the GitHub MCP server's `merge_pull_request` for that owner and repository.

The ship script itself runs `gh` or `claude-ops merge` from its own process, not as a session's
tool call, so it is not refused. Other repositories are not touched.

The repositories (owner/name, any case) and the message come from `--repo` (repeatable) and
`--message`, else from a JSON file:

    {
      "repositories": ["example-org/service"],
      "message": "Ship it with tools/ship.sh <pr> <worktree>."
    }

The file is `--config`, else `CLAUDE_OPS_MERGE_GATE_CONFIG`, else
`~/.config/claude-ops/merge-gate.json`. With no repositories nothing is refused. On anything
unexpected the call goes through: a broken hook must never stop work.
It says so to the hook chain, which leaves a note (`claude_ops.hooks.ending`) and refuses the calls that the
step's `when_broken` names. A git that does not say which repository a merge is for is said the same way.

The file may also hold a second list, of repositories whose pull requests merge by hand but only
once someone approved the head being merged:

    {
      "approval": {
        "repositories": ["example-org/library"],
        "command": ["approved", "--quiet"],
        "message": "Ask the reviewer for an approval of the new head.",
        "timeout": 20
      }
    }

For a merge in one of them, the hook reads the pull request's head from GitHub at the time of the
call (`gh api repos/<repo>/pulls/<n>`) and runs the command with three more arguments: the
repository, the number and that head's full sha. Exit 0 lets the merge through. Any other answer
refuses it with the command's own last line: an exit code, no answer within `timeout` seconds, a
command that cannot start, a head GitHub would not give, or a merge whose number the hook cannot
read (`gh pr merge` on the current branch). This list exists to stop exactly those merges, so here a
failure refuses instead of letting the call through, and so does a command the hook cannot read that
names `merge` and one of the repositories.

A merge that would take a head other than the one approved is refused in these repositories too:
`gh pr merge --auto` (GitHub merges later, whatever the head is then), `claude-ops merge
--follow-head`, and GraphQL's `enablePullRequestAutoMerge`, whose pull request id does not say the
repository, so it is refused in any repository while an approval list is set.

The hook sees the calls of a session, and a merge that a script runs is none of them. So `claude-ops merge`
asks the same command itself, right before it merges (`unapproved_merge`). It is started by programs that
know nothing of this hook's `--config`, so it looks in every place a machine may keep the file (`gates`):
the file that `CLAUDE_OPS_MERGE_GATE_CONFIG` names, and always `~/.config/claude-ops/merge-gate.json` as
well, under `HOME` and in the account's own home when `HOME` says another. Every list found has to say yes.
Whoever keeps the file elsewhere and passes `--config` to the hook puts a link to it at the default path.
For that command a file that is there and cannot be read, or whose approval list has another shape than the
one above, refuses the merge.

    python3 -P -m claude_ops.hooks.merge_gate [--repo OWNER/NAME ...] [--message TEXT] [--config FILE]
"""
from __future__ import annotations

import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys

from . import commandline, ending

DEFAULT_CONFIG = "~/.config/claude-ops/merge-gate.json"
#: the variable that names the file when it is not at the default path
CONFIG_ENV = "CLAUDE_OPS_MERGE_GATE_CONFIG"
#: the merge endpoint of the REST API
MERGE_PATH = re.compile(r"(?:^|/)repos/([^/]+)/([^/]+)/pulls/(\d+)/merge/?$")
#: a pull request's address, as `gh pr merge` takes it
PR_URL = re.compile(r"github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)")
#: the options that take a value, so their value is not read as a pull request
VALUE_OPTIONS = {
    "claude-ops": {"--repo", "--method", "--timeout", "--poll", "--dependency-bump", "--bot", "--prod-environment"},
    "gh": {"-R", "--repo", "-b", "--body", "-F", "--body-file", "-t", "--subject", "-A", "--author-email",
           "--match-head-commit"},
}
#: how long the approval command may take, unless the file says otherwise
APPROVAL_TIMEOUT_S = 20.0
#: how long the read of a pull request's head from GitHub may take
HEAD_TIMEOUT_S = 10.0
SHA = re.compile(r"^[0-9a-f]{40}$")
#: the GitHub MCP server's merge tool, under whatever name the server is registered
MCP_MERGE = re.compile(r"^mcp__[^_]*github[^_]*__merge_pull_request$")


def config(argv: list[str]) -> tuple[set[str], str]:
    """(the gated repositories in lower case, the extra message) from the command line or the file."""
    repos, message, path, i = [], "", None, 0
    while i < len(argv):
        if argv[i] in ("--repo", "--message", "--config") and i + 1 < len(argv):
            if argv[i] == "--repo":
                repos.append(argv[i + 1])
            elif argv[i] == "--message":
                message = argv[i + 1]
            else:
                path = argv[i + 1]
            i += 2
        else:
            i += 1
    if not repos:
        path = path or os.environ.get("CLAUDE_OPS_MERGE_GATE_CONFIG") or DEFAULT_CONFIG
        try:
            with open(os.path.expanduser(path)) as f:
                data = ending.mapping(json.load(f))
            repos = list(data.get("repositories") or [])
            message = message or str(data.get("message") or "")
        except (OSError, ValueError) as e:
            ending.unread(e, path, DEFAULT_CONFIG)
            return set(), ""
    return {r.strip().lower() for r in repos if r and "/" in r}, message


def _config_file(argv: list[str]) -> dict | None:
    path, i = None, 0
    while i < len(argv):
        if argv[i] == "--config" and i + 1 < len(argv):
            path = argv[i + 1]
        i += 1
    path = path or os.environ.get("CLAUDE_OPS_MERGE_GATE_CONFIG") or DEFAULT_CONFIG
    try:
        with open(os.path.expanduser(path)) as f:
            data = ending.mapping(json.load(f))
    except (OSError, ValueError) as e:
        ending.unread(e, path, DEFAULT_CONFIG)
        return None
    return data if isinstance(data, dict) else None


def approval_config(argv: list[str]) -> dict | None:
    """The file's approval list: {repositories (lower case), command (argv), message, timeout}, or None
    when the file has none. A list without a command is kept, and every merge in it is refused."""
    return approval_of(_config_file(argv) or {})


def approval_of(settings: dict) -> dict | None:
    """Pure. approval_config's answer for the settings of one file."""
    data = settings.get("approval")
    if not isinstance(data, dict):
        return None
    repos = {str(r).strip().lower() for r in data.get("repositories") or [] if r and "/" in str(r)}
    if not repos:
        return None
    cmd = data.get("command") or []
    cmd = shlex.split(cmd) if isinstance(cmd, str) else [str(a) for a in cmd]
    try:
        timeout = float(data.get("timeout") or APPROVAL_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout = APPROVAL_TIMEOUT_S
    return {"repositories": repos, "command": cmd, "message": str(data.get("message") or ""), "timeout": timeout}


class Unreadable(Exception):
    """A settings file that is there and cannot be used, with the reason in words."""


def settings_files(env: dict | None = None) -> list[str]:
    """Every place that may hold this machine's settings, each once: the file the variable names, in this process or in
    `env` (the environment a caller hands on), and the default path under HOME and in the account's home."""
    named = [e[CONFIG_ENV] for e in (os.environ, env or {}) if e.get(CONFIG_ENV)]
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:                       # an account with no entry, as in some containers, has HOME alone
        home = "~"
    return list(dict.fromkeys(os.path.expanduser(p) for p in (*named, DEFAULT_CONFIG, DEFAULT_CONFIG.replace("~", home, 1))))


def gates(env: dict | None = None) -> list[dict]:
    """The approval list of each settings file of this machine (`settings_files`), for a program that no hook judges.
    None of them there gives an empty list. Raises Unreadable for one that is there and cannot be read or has another
    shape, and for a missing one that the variable names, because then nobody knows which repositories are on it. When HOME is
    another folder, as in a sandbox, a home of the account that this program may not look into holds nothing it could read, and that
    place is passed over."""
    named = {os.path.expanduser(e[CONFIG_ENV]) for e in (os.environ, env or {}) if e.get(CONFIG_ENV)}
    out = []
    for path in settings_files(env):
        try:
            os.lstat(path)                 # a link that leads nowhere is there, and the open below refuses it
        except (FileNotFoundError, NotADirectoryError):
            if path in named:
                raise Unreadable(f"{CONFIG_ENV} names a settings file that is not there ({path})") from None
            continue
        except PermissionError as e:
            if path in named or path == os.path.expanduser(DEFAULT_CONFIG):
                raise Unreadable(f"the settings file {path} cannot be read ({type(e).__name__})") from e
            continue                       # a program with a HOME of its own may not look into the account's home at all
        except OSError as e:
            raise Unreadable(f"the settings file {path} cannot be read ({type(e).__name__})") from e
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            raise Unreadable(f"the settings file {path} cannot be read ({type(e).__name__})") from e
        approval = data.get("approval", {}) if isinstance(data, dict) else None
        listed = approval.get("repositories", None if approval else []) if isinstance(approval, dict) else None
        if not isinstance(listed, list) or not all(isinstance(r, str) and "/" in r for r in listed):
            raise Unreadable(f"the settings file {path} has an approval list this cannot read")
        if (gate := approval_of(data)):
            out.append(gate)
    return out


def unapproved_merge(names: set[str], number: int, sha: str, found: list[dict], env: dict | None = None) -> str:
    """Why a merge of pull request `number` at `sha` is not approved by the lists in `found`, or "". `names` are the
    names of its repository, in any case. Every list that holds one of them has to say yes."""
    names = {n.lower() for n in names}
    for gate in found:
        for repo in sorted(names & gate["repositories"]):
            if (why := not_approved(gate, repo, number, sha, lambda *a: ask(*a, env=env))):
                return f"{why}. {gate['message']}".strip() if gate["message"] else why
    return ""


def repo_of(folder: str) -> str | None:
    """owner/name of the GitHub remote `origin` of the clone at `folder`, in lower case, or None. The
    reading is github_remote's, and the lower case is this hook's own: it compares the name with its
    configured lists, which it keeps in lower case, and GitHub matches a repository's name in any case.
    When git gives no answer, the merge was not judged (`commandline.origin_slug`)."""
    found = commandline.origin_slug(folder)
    return found.lower() if found else None


def option(words: list[str], *names: str) -> str | None:
    """The value of the first of `names` among `words` (`--repo X` or `--repo=X`), or None."""
    for k, w in enumerate(words):
        for n in names:
            if w == n and k + 1 < len(words):
                return words[k + 1]
            if n.startswith("--") and w.startswith(n + "="):
                return w.split("=", 1)[1]
    return None


def positionals(words: list[str], prog: str) -> list[str]:
    """The words that are not options or an option's value."""
    out, skip = [], False
    for w in words:
        if skip:
            skip = False
        elif w.startswith("-"):
            skip = w in VALUE_OPTIONS.get(prog, set())
        else:
            out.append(w)
    return out


#: modules that are a program of this list when run with python -m, by the name the program has
MODULE_PROGRAMS = {"claude_ops": "claude-ops", "claude_ops.cli": "claude-ops"}


def as_program(words: list[str]) -> list[str]:
    """The words with a `python -m <module>` run of a listed module written as its program
    (`python3 -m claude_ops.cli merge 7` reads as `claude-ops merge 7`), so a merge is known by what it
    runs and not by how it is spelled. Any other words come back as they are."""
    run = commandline.module_run(words)
    if run and run[0] in MODULE_PROGRAMS:
        return [MODULE_PROGRAMS[run[0]], *run[1]]
    return words


def merge_target(words: list[str], here: str) -> tuple[str | None, list[int]]:
    """(the repository a simple command merges a pull request in, the numbers it merges), with no
    repository when it merges none and no numbers when they cannot be read from the command."""
    if not words or "-h" in words or "--help" in words:   # asking how to merge merges nothing
        return None, []
    words = as_program(words)
    prog = os.path.basename(words[0])
    if prog == "claude-ops" and words[1:2] == ["merge"]:
        repo = option(words[2:], "--repo")
        return (repo.lower() if repo else repo_of(here),
                [int(w) for w in positionals(words[2:], prog) if w.isdigit()])
    if prog == "gh" and words[1:3] == ["pr", "merge"]:
        repo = option(words[3:], "-R", "--repo")
        args = positionals(words[3:], prog)
        url = PR_URL.search(args[0]) if args else None
        if url:
            return f"{url.group(1)}/{url.group(2)}".lower(), [int(url.group(3))]
        return (repo.lower() if repo else repo_of(here),
                [int(args[0])] if args and args[0].isdigit() else [])
    if prog == "gh" and words[1:2] == ["api"]:
        method = (option(words[2:], "-X", "--method") or "").upper()
        if method != "PUT":
            return None, []
        for w in words[2:]:
            m = MERGE_PATH.search(w.split("?", 1)[0])
            if m:
                return f"{m.group(1)}/{m.group(2)}".lower(), [int(m.group(3))]
    return None, []


def merged_repo(words: list[str], here: str) -> str | None:
    """The repository a simple command merges a pull request in, or None when it merges none."""
    return merge_target(words, here)[0]


#: options that hand the merge to a later moment, when the head may be one nobody approved
LATER_HEAD = {"gh": ("--auto",), "claude-ops": ("--follow-head",)}
#: GraphQL's mutation that turns auto-merge on
AUTO_MERGE_MUTATION = re.compile(r"enablePullRequestAutoMerge", re.I)


def merge_calls(payload: dict) -> list[tuple[str, list[int], str, list[str]]]:
    """Each merge the call makes: (repository, the numbers it merges, the words that make it, its
    options that take a later head)."""
    tool = str(payload.get("tool_name") or "")
    ti = payload.get("tool_input") or {}
    out = []
    if tool == "Bash":
        for words, here in commandline.walk(str(ti.get("command", "")), payload.get("cwd") or os.getcwd()):
            repo, numbers = merge_target(words, here)
            if repo:
                later = LATER_HEAD.get(os.path.basename(as_program(words)[0]), ())
                flags = [w for w in words if w in later or any(w.startswith(f + "=") for f in later)]
                out.append((repo, numbers, f"`{' '.join(words[:4])}`", flags))
    elif MCP_MERGE.match(tool):
        repo = f"{ti.get('owner', '')}/{ti.get('repo', '')}".lower()
        number = str(ti.get("pullNumber", ""))
        out.append((repo, [int(number)] if number.isdigit() else [], tool, []))
    return out


def names_a_listed_merge(payload: dict, gate: dict) -> bool:
    """Whether the raw call holds the word merge and one of the gate's repositories (by owner/name or
    by name), for a call the hook could not read word by word."""
    text = json.dumps(payload.get("tool_input") or {}).lower()
    if "merge" not in text and "merge" not in str(payload.get("tool_name") or "").lower():
        return False
    return any(r in text or r.split("/", 1)[1] in text for r in gate["repositories"])


def head_of(repo: str, number: int, timeout: float = HEAD_TIMEOUT_S) -> tuple[str | None, str]:
    """(the pull request's head sha as GitHub has it now, or None with why)."""
    gh = shutil.which("gh") or next((p for p in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh", "/usr/bin/gh")
                                     if os.path.exists(p)), None)
    if not gh:
        return None, "gh is not installed"
    try:
        p = subprocess.run([gh, "api", f"repos/{repo}/pulls/{int(number)}", "--jq", ".head.sha"],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"GitHub did not answer within {timeout:g} s"
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"gh could not start ({e})"
    sha = p.stdout.strip()
    if p.returncode != 0 or not SHA.match(sha):
        return None, _last_line(p.stderr) or _last_line(p.stdout) or f"gh exited {p.returncode}"
    return sha, ""


def _last_line(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:300] if lines else ""


def ask(command: list[str], repo: str, number: int, sha: str, timeout: float, *, env: dict | None = None) -> tuple[bool, str]:
    """(whether the approval command says yes for this head, its last line or why it gave no answer)."""
    argv = [os.path.expanduser(command[0]), *command[1:], repo, str(int(number)), sha]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return False, f"the approval command did not answer within {timeout:g} s"
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return False, f"the approval command could not start ({e})"
    said = _last_line(p.stderr) or _last_line(p.stdout)
    if p.returncode == 0:
        return True, said
    return False, said or f"the approval command exited {p.returncode}"


def not_approved(gate: dict, repo: str, number: int, sha: str, answer=ask) -> str:
    """Why `gate` does not approve this head, or "": its command says no or gives no answer, or there is none."""
    if not gate.get("command"):
        return f"{repo}#{number} needs an approval, and no approval command is set"
    ok, said = answer(gate["command"], repo, number, sha, gate["timeout"])
    return "" if ok else f"{repo}#{number} at {sha[:12]}, a head that is not approved ({said})"


def approve(payload: dict, gate: dict | None, *, head=None, answer=None) -> str | None:
    """Why a merge in the approval list is refused, or None. A merge it cannot check is refused.
    `head` and `answer` stand in for head_of and ask."""
    if not gate:
        return None
    head, answer = head or head_of, answer or ask
    if payload.get("tool_name") == "Bash" and AUTO_MERGE_MUTATION.search(
            str((payload.get("tool_input") or {}).get("command", ""))):
        return ("GraphQL's enablePullRequestAutoMerge turns on auto-merge, which merges whatever head the "
                "pull request has when its checks pass, and its pull request id does not say the repository, so "
                "it cannot be approved for one head")
    for repo, numbers, what, later in merge_calls(payload):
        if repo not in gate["repositories"]:
            continue
        if later:
            return (f"{what} in {repo} with {later[0]} merges whatever head the pull request has later, and an "
                    "approval holds for one head only. Merge it without " + later[0])
        if not numbers:
            return (f"{what} merges a pull request in {repo} without naming its number, so its approval "
                    "cannot be checked. Name the pull request by its number")
        for n in numbers:
            sha, err = head(repo, n) if gate.get("command") else ("", "")
            if not sha and gate.get("command"):
                return f"{what} merges {repo}#{n}, and its head could not be read from GitHub ({err})"
            if (why := not_approved(gate, repo, n, sha or "", answer)):
                return f"{what} merges {why}"
    return None


def check(payload: dict, repos: set[str]) -> str | None:
    """Why the call is refused, or None."""
    if not repos:
        return None
    tool = str(payload.get("tool_name") or "")
    ti = payload.get("tool_input") or {}
    if tool == "Bash":
        for words, here in commandline.walk(str(ti.get("command", "")), payload.get("cwd") or os.getcwd()):
            repo = merged_repo(words, here)
            if repo in repos:
                return f"`{' '.join(words[:4])}` merges a pull request in {repo} by hand"
        return None
    if MCP_MERGE.match(tool):
        repo = f"{ti.get('owner', '')}/{ti.get('repo', '')}".lower()
        if repo in repos:
            return f"{tool} merges pull request {ti.get('pullNumber', '?')} in {repo} by hand"
    return None


@ending.ends
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    payload = json.load(sys.stdin)
    try:
        repos, message = config(argv)
        why = check(payload, repos)
    except Exception as e:  # noqa: BLE001 - the approval list below is judged all the same
        ending.fault(ending.kind(e))
        why = None
    if why:
        print(f"Blocked: {why}. This repository merges only through its ship script, which runs the "
              "whole suite on the branch rebased onto the newest main branch, under a lock, before it "
              "merges. A merge by hand skips both, and when it breaks the main branch every waiting ship "
              "holds on that red." + (f" {message}" if message else ""), file=sys.stderr)
        return 2
    try:
        gate = approval_config(argv)
    except Exception as e:  # noqa: BLE001 - no list can be read, so none is set
        ending.fault(ending.kind(e))
        gate = None
    if not gate:
        return 0
    try:
        refused = approve(payload, gate)
    except Exception as e:  # noqa: BLE001 - this list exists to stop a merge, so a check that breaks refuses it
        refused = (f"the approval check failed ({type(e).__name__}: {e}) on a call that names merge and a "
                   "repository whose merges need an approval") if names_a_listed_merge(payload, gate) else None
    if refused:
        print(f"Blocked: {refused}. This repository merges a pull request only once its head is approved."
              + (f" {gate['message']}" if gate["message"] else ""), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
