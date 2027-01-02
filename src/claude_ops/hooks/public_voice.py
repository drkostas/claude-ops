"""Keep private names out of public repositories (a PreToolUse hook).

A person who keeps private projects beside public ones has words that must never reach the public
side: the names of private projects and machines, internal paths and addresses, personal details.
A model writing a commit, a README or a pull request does not always remember which repository is
public, so this hook refuses the tool call instead (exit 2, with the reason sent back to the model).

The words are regular expressions in a JSON file the user keeps outside every repository. The hook
checks text only when its target repository is public on GitHub (asked with `gh repo view`, and
cached), and it checks:

- the content of Write, Edit and MultiEdit calls for a file inside a public repository (not one
  inside `.git` or one git ignores);
- a `git commit`, `tag`, `merge` or `notes` message (`-m`, `--message`, `--trailer`, `-F`/`--file`,
  including `-F -` with a here-document, a file written earlier on the same line, and
  `"$(cat <<EOF ...)"` or `"$(cat FILE)"`), and the text of a `gh pr`, `gh issue`, `gh release` or
  `gh repo` command that writes (title, body, notes, subject, description, and their files), a
  `gh api` call to `repos/OWNER/REPO/...` and its fields, with `-R`, `--repo` or `GH_REPO`. A
  repository named through a variable the line sets is read, and one that cannot be read counts as
  public, since nobody can say that it is private. A `gh api graphql` call that changes something
  names no repository, so it counts as public too. Only the texts it shows a person are read there
  (`_GRAPHQL_SHOWN`), and a call that only reads is left alone;
- what a `git commit` would record: the staged changes, the tracked changes for `-a`, what a
  `git add` on the same line would stage and the paths the commit names, with the file names
  (read through `commandline`, which follows `git -C`, `cd`, line continuations, here-documents,
  comments and wrapper programs such as `timeout`);
- what a `git push` would publish: the lines, file names and messages of the commits no remote has
  yet, however they were made (in a script, by `cherry-pick`, `am` or `stash pop`);
- text a Bash command writes into a file inside a public repository: a here-document given to
  `cat` or `tee` whose output goes to the file, `echo` or `printf` redirected to it or piped into
  `tee`, and the new text of each substitution a `sed -i` or a `perl -i -p` makes in it;
- the text arguments of a GitHub MCP call that writes to a public owner/repo;
- and, on a line that publishes to a public repository, the whole command with its path words left
  out, for what the checks above cannot read (a message built from a variable, a shell given a
  string). A path under a temporary folder (/tmp, /private/tmp, /var/tmp, the system's temporary
  folder, `$TMPDIR`) is left out wherever it stands, after a redirection or attached to a short
  option too, since it is never published and a file's own text is checked on its own. And a
  `user.email=` that is the email git is already configured with in the command's folder is left
  out, since every commit there records it anyway. Text a program makes itself (a script, `sed -i`)
  is only seen once it is committed or pushed.

The configuration (all keys optional; a missing file means no terms, so nothing is refused):

    {
      "terms": ["\\\\bmy-private-project\\\\b", "internal\\\\.example\\\\.org"],
      "terms_except_personal": ["\\\\bjane\\\\b"],
      "personal_repositories": ["jane/jane.github.io"],
      "allow": ["github\\\\.com/jane/[A-Za-z0-9_.-]+"],
      "term_files": [{"path": "~/.config/me/more-terms.json", "key": "terms"},
                     {"path": "~/.config/me/more-terms.json", "key": "home", "except_personal": true}],
      "hidden_terms": ["\\\\b1990-01-31\\\\b"],
      "visibility_cache": "~/.cache/claude-ops/public-voice-visibility.json",
      "message": "Write for a reader who has never seen the private projects."
    }

`terms` are refused in every public repository. `terms_except_personal` are refused everywhere but
in the `personal_repositories`, which are about the person and carry their name on purpose.
`allow` patterns are removed from the text before the terms are matched. `term_files` adds the list
under `key` in another JSON file, read on each run, so a list another program keeps current needs
no change here. Matching ignores case. `message` is added to every refusal.

`hidden_terms` are facts that must not even stand in the refusal, such as a birth date or a government
number. A refusal is read by a model and kept in its transcript, so for these it names the place and
not the words. They are refused in every public repository, the personal ones too, also inside a text that `allow` lets through, and no list this
program prints holds them, so a CI check of a public repository never gets a copy. A term file with
`"hidden": true` adds its terms to them.

    python3 -P -m claude_ops.hooks.public_voice [--config FILE]     # reads the tool call on stdin
    python3 -P -m claude_ops.hooks.public_voice [--config FILE] --terms | --terms-for OWNER/REPO | --allow

`--terms` prints every term, `--terms-for` the terms that apply to one repository and `--allow` the
allow list, one per line, for a CI check that reads the same lists from a secret. The configuration
is `--config`, else `CLAUDE_OPS_PUBLIC_VOICE_CONFIG`, else `~/.config/claude-ops/public-voice.json`.
On anything unexpected the call goes through: a broken hook must never stop work.
It says so to the hook chain, which leaves a note (`claude_ops.hooks.ending`) and refuses the calls that the
step's `when_broken` names. A git or a GitHub that gives no answer is said the same way, and never counts as "not public".

A refusal for text read from a file the command names says the file was read as it is before the
command runs, so a command that rewrites the file and sends it in the same call is refused again for
the old text (`commandline.read_note`).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time

from . import ending
from .. import github_remote
from .commandline import (
    GIT_TIMEOUT_S, GRAPHQL, PATH_WORD, READ_LIMIT, UNREAD_TARGET, commit_plan, commit_repos, expand, git_invocations, hidden_commit,
    hidden_commit_dirs, origin_slug, push_plans, push_url, pushed, read_note, recorded, steps, unescape, without_sent_files,
    writes,
)
# what a command sends is read in commandline, for every hook that needs it, and these names stay importable here
from .commandline import (  # noqa: F401
    CAT_SUBST, GH_API_FIELDS, GH_FILE_FLAGS, GH_REPO_TEXT_FLAGS, GH_TEXT_FLAGS, GH_WRITES, GIT_FILE_FLAGS,
    MESSAGE_SUBCOMMANDS, _gh_api, _gh_api_sources, _gh_file, _gh_target, _gh_words, _message_sources,
    _message_texts, _read, _read_from, _with_cat, publish_targets, published, published_from,
)

DEFAULT_CONFIG = "~/.config/claude-ops/public-voice.json"
CONFIG_ENV = "CLAUDE_OPS_PUBLIC_VOICE_CONFIG"
DEFAULT_CACHE = "~/.cache/claude-ops/public-voice-visibility.json"
#: how long a repository's visibility is trusted before it is asked again
TTL_S = 6 * 3600
#: how long GitHub may take to say whether a repository is public, in seconds
GH_TIMEOUT_S = 6
#: keys of a GitHub MCP call that name its target rather than carry text (a branch name is
#: published, so it is text)
GITHUB_TARGET_KEYS = {"owner", "repo", "path", "sha"}
#: GitHub MCP tools that only read
GITHUB_READS = ("get_", "list_", "search_")


class HiddenTerm(str):
    """A term whose match is never shown."""


class Unshown(str):
    """A match of a hidden term. Every refusal quotes its match with repr, so this is what it says. It never holds
    the words themselves, and it is not empty, since an empty match reads as none."""

    def __repr__(self) -> str:
        return "a private fact, which is not repeated here,"

    __str__ = __repr__


class Config:
    """The lists from the configuration file."""

    def __init__(self, data: dict | None = None):
        data = data if isinstance(data, dict) else {}

        def strs(key: str) -> list[str]:
            v = data.get(key) or []
            if isinstance(v, str):
                v = [v]                    # a single term written without its list
            return [s for s in v if isinstance(s, str) and s] if isinstance(v, list) else []

        self.terms = strs("terms")
        self.terms_except_personal = strs("terms_except_personal")
        self.personal = {s.lower() for s in strs("personal_repositories")}
        self.allow = strs("allow")
        self.hidden_terms = strs("hidden_terms")
        files = data.get("term_files") or []
        self.term_files = [f for f in files if isinstance(f, dict) and isinstance(f.get("path"), str)] \
            if isinstance(files, list) else []
        cache = data.get("visibility_cache")
        self.visibility_cache = os.path.expanduser(cache if isinstance(cache, str) and cache else DEFAULT_CACHE)
        message = data.get("message")
        self.message = message if isinstance(message, str) else ""

    def file_terms(self, except_personal: bool, hidden: bool = False) -> list[str]:
        out: list[str] = []
        for f in self.term_files:
            if bool(f.get("hidden")) != hidden or not hidden and bool(f.get("except_personal")) != except_personal:
                continue
            try:
                with open(os.path.expanduser(f["path"])) as fh:
                    got = ending.mapping(json.load(fh))[f.get("key") or "terms"]
            except Exception as e:  # noqa: BLE001 - a list that cannot be read adds no terms
                ending.unread(e, f["path"])
                continue
            out += [t for t in got if isinstance(t, str) and t] if isinstance(got, list) else []
        return out

    def terms_for(self, personal: bool) -> list[str]:
        """Every term that applies to a public repository, which is personal or not."""
        out = self.terms + self.file_terms(False)
        if not personal:
            out += self.file_terms(True) + self.terms_except_personal
        return out

    def checked_for(self, personal: bool) -> list[str]:
        """What a text for a public repository is checked against: the facts that are never shown first, so a
        text that holds one of them is not quoted for another term, then `terms_for`."""
        hidden = self.hidden_terms + self.file_terms(False, hidden=True)
        return [HiddenTerm(t) for t in hidden] + self.terms_for(personal)

    def unsaid(self, text: str | None) -> str | None:
        """A refusal's own words without any hidden fact, since the name of a file may hold one too."""
        for t in self.hidden_terms + self.file_terms(False, hidden=True) if text else ():
            pat = _pattern(t)
            text = pat.sub("[not shown]", text) if pat else text
        return text

    def is_personal(self, slug: str | None) -> bool:
        return bool(slug) and slug.lower() in self.personal


def config_path(argv_path: str | None = None) -> str:
    return os.path.expanduser(argv_path or os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG)


def load(path: str) -> Config:
    """The configuration in this file; a missing or unreadable file is an empty one."""
    try:
        with open(path) as f:
            return Config(ending.mapping(json.load(f)))
    except Exception as e:  # noqa: BLE001 - no configuration, no terms
        ending.unread(e, path, DEFAULT_CONFIG)
        return Config()


_compiled: dict[str, re.Pattern | None] = {}


def _pattern(p: str) -> re.Pattern | None:
    if p not in _compiled:
        try:
            _compiled[p] = re.compile(p, re.I)
        except re.error:
            _compiled[p] = None           # a pattern that does not compile matches nothing
    if _compiled[p] is None:
        ending.fault("a pattern of its settings does not compile")
    return _compiled[p]


def offending(text: str, terms: list[str], allow: list[str]) -> str | None:
    """The first text in TEXT that a term matches, after the allowed text is removed, or None. No allowed text
    covers a hidden term: it is looked for in the text as it is."""
    if not text:
        return None
    whole = clean = unescape(text)
    for a in allow:
        pat = _pattern(a)
        if pat:
            clean = pat.sub("", clean)
    for t in terms:
        pat = _pattern(t)
        m = pat.search(whole if isinstance(t, HiddenTerm) else clean) if pat else None
        if m:
            return Unshown("hidden") if isinstance(t, HiddenTerm) else m.group(0)
    return None


# --- which repository, and is it public ----------------------------------------------------------

def slug_of(directory: str) -> str | None:
    """owner/repo of the GitHub `origin` remote of the git work tree holding `directory`, or None. When git gives no
    answer, the call was not judged (`commandline.origin_slug`)."""
    d = directory
    while d and not os.path.isdir(d):
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent
    if not d:
        return None
    return origin_slug(d)


#: what gh prints when GitHub answered that it knows no such repository, or none that this login may see
NO_SUCH_REPOSITORY = "Could not resolve to a Repository"


class NoAnswer(Exception):
    """GitHub did not say whether a repository is public. The words say how, and name nothing of the call."""


def repo_visibility(slug: str) -> str | None:
    """PUBLIC, PRIVATE or INTERNAL as GitHub answers for owner/repo, or None when GitHub knows no such repository. No
    answer (no network, no login, a limit, no gh) raises NoAnswer. One that did not come in time gives None, and the
    call was then not judged (`ending.fault`), whatever GitHub said before."""
    try:
        r = subprocess.run(["gh", "repo", "view", slug, "--json", "visibility", "-q", ".visibility"],
                           capture_output=True, text=True, timeout=GH_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        ending.fault("GitHub did not say in time whether the repository is public")
        return None
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        raise NoAnswer("gh could not ask GitHub whether the repository is public") from e
    vis = r.stdout.strip()
    if vis in ("PUBLIC", "PRIVATE", "INTERNAL"):
        return vis
    if r.returncode <= 0 or NO_SUCH_REPOSITORY not in r.stderr:
        raise NoAnswer("GitHub did not say whether the repository is public")
    return None


def visibility(slug: str, cache_file: str, ttl_s: float, *, old_private: bool = False) -> str | None:
    """What `repo_visibility` says, kept in `cache_file` for `ttl_s`. An unknown answer (None) is not kept. No answer from
    GitHub gives None too, and the call was then not judged (`ending.fault`). With `old_private` a last answer of PRIVATE,
    however old, counts in its place."""
    try:
        with open(cache_file) as f:
            cache = json.load(f)
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}
    hit = cache.get(slug)
    if isinstance(hit, list) and len(hit) == 2 and time.time() - hit[1] < ttl_s:
        return hit[0]
    try:
        vis = repo_visibility(slug)
    except NoAnswer as e:
        if old_private and isinstance(hit, list) and hit[:1] == ["PRIVATE"]:
            return "PRIVATE"
        ending.fault(str(e))
        return None
    if vis is None:
        return None
    cache[slug] = [vis, time.time()]
    try:
        os.makedirs(os.path.dirname(cache_file), exist_ok=True)
        with open(cache_file, "w") as f:
            json.dump(cache, f)
    except OSError:
        pass
    return vis


def is_public(slug: str | None, cfg: Config) -> bool:
    """owner/repo is public on GitHub. Cached for TTL_S. False when GitHub knows no such repository, and when it gave no
    answer, which `visibility` has then said to `ending`."""
    return bool(slug) and visibility(slug, cfg.visibility_cache, TTL_S, old_private=True) == "PUBLIC"


# --- what a tool call would publish ---------------------------------------------------------------

def strings(obj) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in strings(v)]
    if isinstance(obj, list):
        return [s for v in obj for s in strings(v)]
    return []


def _known_public(target: str) -> bool:
    """A target that counts as public without asking GitHub: a repository the command creates as public, and one whose
    name cannot be read from the line, because nobody can say that it is private."""
    return target.startswith(("public:", UNREAD_TARGET))


def _unread(target: str) -> str:
    """What a refusal adds when the repository's name could not be read."""
    if target == UNREAD_TARGET + GRAPHQL:
        return (" (a GraphQL change names no repository, so it counts as public. For a private repository use the gh command "
                "or the `gh api repos/OWNER/REPO/...` path that does the same)")
    return (f" ({target.removeprefix(UNREAD_TARGET)} names a repository that this check cannot read, so it counts as public. "
            f"Write owner/repo out)" if target.startswith(UNREAD_TARGET) else "")


def _slug(target: str) -> str | None:
    if target.startswith(UNREAD_TARGET):
        return None
    if target.startswith(("slug:", "public:")):
        return target.split(":", 1)[1]
    return slug_of(target)


def not_published(path: str) -> bool:
    """A file that never reaches GitHub from its repository: one inside `.git`, or one git ignores."""
    path = os.path.abspath(path)
    if ".git" in path.split(os.sep):
        return True
    d = os.path.dirname(path)
    while d and not os.path.isdir(d):
        parent = os.path.dirname(d)
        if parent == d:
            return False
        d = parent
    try:
        r = subprocess.run(["git", "-C", d, "check-ignore", "-q", path],
                           capture_output=True, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def _hit(texts: list[str], slug: str | None, cfg: Config, path: str | None = None,
         known_public: bool = False) -> str | None:
    """The first term TEXTS carry when SLUG is a public repository, else None. Visibility is asked
    only when a term matched that this repository may not hold, so no other text costs a call to GitHub. A PATH that is never
    published (inside .git, or ignored) carries nothing."""
    widest = cfg.checked_for(personal=False)
    if not any(offending(t, widest, cfg.allow) for t in texts if t):
        return None
    if path and not_published(path):
        return None
    terms = cfg.checked_for(cfg.is_personal(slug))
    hit = next((h for t in texts for h in [offending(t, terms, cfg.allow)] if h), None)
    return hit if hit and (known_public or is_public(slug, cfg)) else None


def _commit_hit(command: str, cwd: str, cfg: Config) -> str | None:
    """A term in what a `git commit` on this line would record into a public repository."""
    reads = {top: (command, cwd) for top in commit_repos(command, cwd)}
    if not reads and hidden_commit(command):
        # the words do not show the commit (a shell given a string), so what is staged and what -a
        # would take in the folder it runs in are read anyway
        reads = {top: ("git commit -a", here) for here in hidden_commit_dirs(command, cwd)
                 for top in commit_repos("git commit -a", here)}
    widest = cfg.checked_for(personal=False)
    for top, (read, here) in sorted(reads.items()):
        rows, paths = recorded(read, here, top)
        # a recorded line, seen through UTF-16 (a NUL beside each letter), and each file name
        items = [(p, n, t.replace("\x00", "")) for p, n, t in rows] + [(p, 0, p) for p in paths]
        if not any(offending(t, widest, cfg.allow) for _, _, t in items):
            continue
        slug = slug_of(top)
        terms = cfg.checked_for(cfg.is_personal(slug))
        hits = [(p, n, h) for p, n, t in sorted(items) for h in [offending(t, terms, cfg.allow)] if h]
        if hits and is_public(slug, cfg):
            path, line, hit = hits[0]
            where = f"{path}:{line}" if line else f"the file name {path}"
            more = f" (and {len(hits) - 1} more)" if len(hits) > 1 else ""
            return f"{hit!r} in {where}{more}, which this commit would record"
    return None


def _push_hit(command: str, cwd: str, cfg: Config) -> str | None:
    """A term in what a `git push` on this line would publish to a public repository: the lines,
    file names and messages of the commits no remote has yet, however they were made."""
    widest = cfg.checked_for(personal=False)
    for plan in push_plans(command, cwd):
        rows, names, messages = pushed(plan)
        items = ([(p, n, t.replace("\x00", "")) for p, n, t in rows] + [(p, 0, p) for p in names]
                 + [("", -1, m) for m in messages])
        if not any(offending(t, widest, cfg.allow) for _, _, t in items):
            continue
        slug = github_remote.slug(push_url(plan))
        terms = cfg.checked_for(cfg.is_personal(slug))
        first = next(((p, n, h) for p, n, t in items for h in [offending(t, terms, cfg.allow)] if h), None)
        if first and is_public(slug, cfg):
            path, line, hit = first
            where = "a commit message" if line < 0 else f"{path}:{line}" if line else f"the file name {path}"
            return f"{hit!r} in {where}, which this push would publish"
    return None


def temp_roots() -> list[str]:
    """The folders temporary files live in: /tmp, /private/tmp, /var/tmp and the system's temporary
    folder, as it is named and as it resolves."""
    here = tempfile.gettempdir().rstrip("/")
    return sorted({"/tmp", "/private/tmp", "/var/tmp", here, os.path.realpath(here).rstrip("/")} - {""},
                  key=len, reverse=True)


def temp_words() -> re.Pattern:
    """A path under a temporary folder, wherever it starts a word: after a space, a quote, `=`, `:`, a
    redirection (`>`, `2>`, `<`) or a short option it is attached to (`-F/tmp/x`)."""
    roots = "|".join([r"\$TMPDIR", r"\$\{TMPDIR\}", *(re.escape(r) for r in temp_roots())])
    return re.compile(r"(?:^|(?<=[\s'\"=:<>])|(?<=\s-[A-Za-z]))(?:" + roots + r")(?=[/\s'\"]|$)[^\s'\"]*")


#: a git identity given for one command, `-c user.email=X`
_EMAIL_SETTING = re.compile(r"(?<![\w.-])user\.email=(['\"]?)([^\s'\"]+)\1")


def configured_emails(command: str, cwd: str) -> set[str]:
    """The email git is configured with in each folder the command runs git in (`git config
    user.email`, read now), so a `-c user.email=` that only repeats it says nothing new."""
    found = set()
    for d in {cwd, *(inv["dir"] for inv in git_invocations(command, cwd))}:
        try:
            r = subprocess.run(["git", "-C", d, "config", "user.email"], capture_output=True, text=True,
                               timeout=GIT_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0 and r.stdout.strip():
            found.add(r.stdout.strip())
    return found


def command_text(command: str, cwd: str) -> str:
    """The command as the whole-command check reads it: without path words, paths under a temporary
    folder, or a `user.email=` that repeats the email git is configured with there."""
    text = temp_words().sub(" ", PATH_WORD.sub(" ", without_sent_files(command, cwd)))
    if _EMAIL_SETTING.search(text):
        own = configured_emails(command, cwd)
        text = _EMAIL_SETTING.sub(lambda m: " " if m.group(2) in own else m.group(0), text)
    return text


def _command_hit(command: str, cwd: str, cfg: Config) -> str | None:
    """A term anywhere in a command line that publishes to a public repository. The checks above
    name where a term is; this one catches what they cannot read (a message built from a
    variable, a shell given a string, a file a command changes before the commit). Path words
    are left out: they say where things go, not what is published."""
    targets = publish_targets(command, cwd)
    if not targets:
        return None
    text = command_text(command, cwd)
    for target in targets:
        hit = _hit([text], _slug(target), cfg, known_public=_known_public(target))
        if hit:
            return (f"{hit!r} in the command, which publishes to a public repository (if the term is "
                    f"only in a step that publishes nothing, run that step in a Bash call of its own){_unread(target)}")
    return None


def check(payload: dict, cfg: Config) -> str | None:
    """Why this tool call is refused, or None."""
    return review(payload, cfg)[0]


def review(payload: dict, cfg: Config) -> tuple[str | None, str]:
    """(why this tool call is refused, or None, and what to do about a text read from a file the
    command names, or "")."""
    why = _why(payload, cfg)
    said, note = why if isinstance(why, tuple) else (why, "")
    return cfg.unsaid(said), cfg.unsaid(note) or ""


def _why(payload: dict, cfg: Config) -> str | tuple[str, str] | None:
    if not (cfg.terms or cfg.terms_except_personal or cfg.term_files or cfg.hidden_terms):
        return None
    tool = payload.get("tool_name", "")
    ti = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or os.getcwd()
    if tool == "Bash":
        cmd = str(ti.get("command", ""))
        for where, target, text, source in published_from(cmd, cwd):
            hit = _hit([text], _slug(target), cfg, known_public=_known_public(target))
            if hit:
                return f"{hit!r} in {where}{_unread(target)}", (read_note(source, cmd, cwd) if source else "")
        for path, text in writes(cmd, cwd):
            hit = _hit([text], slug_of(os.path.dirname(path)), cfg, path)
            if hit:
                return f"{hit!r} in the text written to {os.path.basename(path)}"
        if any(inv["sub"] == "commit" and commit_plan(inv) is not None
               for inv in git_invocations(cmd, cwd)) or hidden_commit(cmd):
            hit = _commit_hit(cmd, cwd, cfg)
            if hit:
                return hit
        hit = _push_hit(cmd, cwd, cfg)
        if hit:
            return hit
        return _command_hit(cmd, cwd, cfg)
    if tool in ("Write", "Edit", "MultiEdit"):
        path = str(ti.get("file_path", ""))
        if tool == "Write":
            texts = [str(ti.get("content", ""))]
        elif tool == "Edit":
            texts = [str(ti.get("new_string", ""))]
        else:
            texts = [str(e.get("new_string", "")) for e in ti.get("edits") or [] if isinstance(e, dict)]
        hit = _hit(texts, slug_of(os.path.dirname(path)), cfg, path)
        return f"{hit!r} in {os.path.basename(path)}" if hit else None
    if tool.startswith("mcp__github__") and not tool[len("mcp__github__"):].startswith(GITHUB_READS):
        owner, repo = ti.get("owner"), ti.get("repo")
        if owner and repo:
            texts = [s for k, v in ti.items() if k not in GITHUB_TARGET_KEYS for s in strings(v)]
            hit = _hit(texts, f"{owner}/{repo}", cfg)
            return f"{hit!r} in the GitHub call" if hit else None
    return None


@ending.ends(by_hand=("--terms", "--terms-for", "--allow"))
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    path = None
    if argv[:1] == ["--config"] and len(argv) > 1:
        path, argv = argv[1], argv[2:]
    cfg = load(config_path(path))
    if argv == ["--terms"]:
        print("\n".join(cfg.terms_for(personal=False)))
        return 0
    if len(argv) == 2 and argv[0] == "--terms-for":
        print("\n".join(cfg.terms_for(cfg.is_personal(argv[1]))))
        return 0
    if argv == ["--allow"]:
        print("\n".join(cfg.allow))
        return 0
    payload = json.load(sys.stdin)
    why, note = review(payload, cfg)
    if why:
        tail = f" {cfg.message}" if cfg.message else ""
        todo = f"Rewrite it for a reader outside the private projects. {note}." if note else \
            "Rewrite it for a reader outside the private projects and run it again."
        print(f"Blocked: {why} would go into a public repository, and that term is on the list of "
              f"words kept out of public repositories. {todo}{tail}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
