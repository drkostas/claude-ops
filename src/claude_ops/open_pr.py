"""open_pr.py — open one pull request for a branch, or print the one that is already open.

Opening a pull request by hand has two faults, and both of them cost a person their next move.

The first is that GitHub limits how fast an account may CREATE things, and that limit is a separate
one from the hourly allowance its rate reading reports. A refusal says the rate limit is already
exceeded, while the rate reading in the same second says thousands of calls remain, so the message
and the reading contradict each other. Somebody reading the allowance then waits for a reset that is
not the one holding them, or tries again at once and extends the block. This command reads the
refusal itself, waits as long as GitHub's own Retry-After header asks for when it sends one, and
says which limit refused rather than the one everybody reads.

The second is that a retry after an unclear failure can open a second pull request for the same
branch. This command looks for an open one first, over the REST path rather than the GraphQL one,
because GraphQL answers an EMPTY result under the same limit and an empty answer reads as "there is
no such pull request". When one is already open it prints that one and changes nothing, so running
the command again is always safe.

    claude-ops open-pr --title "..." --body-file notes.md
    claude-ops open-pr --repo owner/name --base main --head my-branch --title "..." --body "..."
    claude-ops open-pr --title "..." --body "..." --tries 8 --wait 300

Exit codes: 0 opened, or already open and printed; 2 something needed was missing; 3 GitHub refused
for a reason that is not a limit; 4 the creation limit refused every try; 5 the branch is not on the
remote yet, so there is nothing to open a pull request from.
"""
from __future__ import annotations

import re
import subprocess
import time

from .accounts import retry_after_seconds

#: words a refusal uses when it is the limit on creating things, not the hourly allowance
LIMIT_WORDS = (
    "secondary rate limit",
    "rate limit already exceeded",
    "was submitted too quickly",
    "exceeded a secondary",
    "abuse detection",
    "retry your request again later",
)
#: words a refusal uses when a pull request for this branch already exists
EXISTS_WORDS = ("already exists", "pull request already exists", "a pull request already exists for")
#: how long to wait between tries when GitHub sends no Retry-After header of its own
DEFAULT_WAIT_S = 300.0
#: how many times to try the creation before giving up
DEFAULT_TRIES = 5


def _gh(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, env=env)


def is_limit(words: str) -> bool:
    """Pure. Whether a refusal's text is the limit on creating things rather than another error."""
    low = (words or "").lower()
    return any(w in low for w in LIMIT_WORDS)


def says_exists(words: str) -> bool:
    """Pure. Whether a refusal's text says a pull request for this branch is already open."""
    low = (words or "").lower()
    return any(w in low for w in EXISTS_WORDS)


def header_wait(words: str) -> float | None:
    """The seconds GitHub's own Retry-After header asks for, read out of a response printed with
    headers, or None when it sent none. Its value may be a count of seconds or an HTTP date, and
    accounts.retry_after_seconds reads both."""
    for line in (words or "").splitlines():
        name, _, value = line.partition(":")
        if name.strip().lower() == "retry-after":
            got = retry_after_seconds(value.strip())
            if got is not None:
                return float(got)
    return None


def allowance(gh=_gh) -> str:
    """One line of what the hourly allowance reading says, for a refusal to quote beside itself, or
    an empty string when that reading cannot be taken either. It is printed to make the
    contradiction visible, never to decide anything."""
    r = gh(["api", "rate_limit", "--jq",
            r'"core \(.resources.core.remaining) of \(.resources.core.limit), '
            r'graphql \(.resources.graphql.remaining) of \(.resources.graphql.limit)"'])
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def repo_here(gh=_gh) -> str | None:
    """The owner/name of the repository the current folder belongs to, or None when there is none.

    gh fills the placeholders from the folder's remotes (or GH_REPO) by itself, and the read is a
    REST one. `gh repo view` asks GraphQL, whose hourly allowance is separate and can be spent while
    REST has room, and then this command could not name the repository it was standing in."""
    r = gh(["api", "repos/{owner}/{repo}", "--jq", ".full_name"])
    name = (r.stdout or "").strip()
    return name if r.returncode == 0 and "/" in name else None


def branch_here(run=subprocess.run) -> str | None:
    """The branch checked out in the current folder, or None when the folder is not on one."""
    r = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True)
    name = (r.stdout or "").strip()
    return name if r.returncode == 0 and name and name != "HEAD" else None


def default_base(repo: str, gh=_gh) -> str | None:
    """The repository's own default branch, so a caller need not name the base. A REST read, for the
    reason repo_here gives."""
    r = gh(["api", f"repos/{repo}", "--jq", ".default_branch"])
    name = (r.stdout or "").strip()
    return name if r.returncode == 0 and name else None


def on_remote(repo: str, branch: str, gh=_gh) -> bool:
    """Whether the remote holds the branch, which a pull request needs before it can be opened."""
    r = gh(["api", f"repos/{repo}/git/ref/heads/{branch}", "--jq", ".object.sha"])
    return r.returncode == 0 and bool((r.stdout or "").strip())


def existing(repo: str, branch: str, gh=_gh) -> tuple[str | None, str]:
    """The address of the pull request already open for `branch`, with the owner this reading used,
    or (None, "") when there is none.

    It asks the REST path, never the GraphQL one. Under the limit on creating things GraphQL answers
    an empty result with no error, and an empty answer is indistinguishable from "no such pull
    request", which is the reading that makes a retry open a second one.

    ⛔ `pr_list.read` reads the same list with the same filters and must NOT be used here, however
    much tidier it looks. It asks `gh pr list`, which is the GraphQL path, so under the one limit
    this command exists for it answers the empty result described above. Its own job, reading a list
    whole rather than its newest page, is a different job from this one.
    """
    owner = repo.split("/", 1)[0]
    r = gh(["api", f"repos/{repo}/pulls", "-X", "GET",
            "-f", f"head={owner}:{branch}", "-f", "state=open",
            "--jq", ".[0].html_url"])
    if r.returncode != 0:
        return None, (r.stderr or r.stdout or "").strip()
    return ((r.stdout or "").strip() or None), ""


def create(repo: str, base: str, branch: str, title: str, body: str, *, draft: bool = False,
           gh=_gh) -> tuple[str | None, str]:
    """Open the pull request, returning its address, or None with what GitHub answered.

    It posts to the API with the headers included, so a refusal carries GitHub's own Retry-After
    when it sends one. `gh pr create` prints no headers, so the wait after it can only be guessed.
    """
    args = ["api", "--include", "-X", "POST", f"repos/{repo}/pulls",
            "-f", f"title={title}", "-f", f"body={body}",
            "-f", f"head={branch}", "-f", f"base={base}"]
    if draft:
        args += ["-F", "draft=true"]
    r = gh(args)
    out = (r.stdout or "") + ("\n" + r.stderr if r.stderr else "")
    if r.returncode != 0:
        return None, out.strip()
    found = re.search(r'"html_url"\s*:\s*"([^"]+/pull/\d+)"', out)
    return (found.group(1) if found else ""), out.strip()


def url_of(said: str) -> str | None:
    """The pull request's address in what open_pull_request said, or None when it carries none.

    One reader, because a caller that cuts the address out of the sentence itself is right only for
    the messages it happened to think of. The answers that carry an address are the address alone
    and "already open: <address>", and every other answer carries none, including every refusal.
    """
    last = said.strip().rsplit(" ", 1)[-1].rstrip("/")
    return last if re.fullmatch(r"https://\S+/pull/\d+", last) else None


def open_pull_request(*, repo: str | None = None, base: str | None = None, branch: str | None = None,
                      title: str = "", body: str = "", draft: bool = False,
                      tries: int = DEFAULT_TRIES, wait_s: float = DEFAULT_WAIT_S,
                      gh=_gh, sleep=time.sleep, run=subprocess.run) -> tuple[int, str]:
    """Open one pull request for `branch`, or print the one already open. (exit code, what to say).

    Every try looks for an existing pull request first, so the command is safe to run again however
    it ended last time. A refusal that is the limit on creating things is waited out, for as long as
    GitHub's Retry-After asks when it sends one and `wait_s` when it does not. Any other refusal
    ends it at once, because trying again cannot help.
    """
    repo = repo or repo_here(gh)
    if not repo:
        return 2, "no repository: give --repo owner/name, or run this inside a checkout of one"
    branch = branch or branch_here(run)
    if not branch:
        return 2, "no branch: give --head, or run this on a branch rather than a detached head"
    base = base or default_base(repo, gh)
    if not base:
        return 2, f"no base branch: give --base, because {repo}'s own default could not be read"
    if not title:
        return 2, "no title: give --title"
    if not on_remote(repo, branch, gh):
        return 5, (f"{repo} has no branch {branch}, so there is nothing to open a pull request "
                   f"from; push it first")

    last = ""
    for attempt in range(1, max(1, tries) + 1):
        url, trouble = existing(repo, branch, gh)
        if url:
            return 0, f"already open: {url}"
        if trouble and is_limit(trouble):
            last = trouble
        made, said = create(repo, base, branch, title, body, draft=draft, gh=gh)
        if made:
            return 0, made
        if made == "":
            # It WAS created and GitHub's answer carried no address, so read the list again: the
            # pull request now exists and existing() gives its real address. ⛔ Never return a
            # sentence with no address on a 0 code, because a caller reading the address out of
            # that answer gets the sentence instead: a caller in this package read the address
            # out of it and asked GitHub for the checks of a pull request numbered with the
            # sentence's last words. A non-zero code is right when nothing can be read at all,
            # because the caller must not carry on with a number it invented.
            url, trouble = existing(repo, branch, gh)
            if url:
                return 0, url
            return 1, (f"opened a pull request on {branch}, and neither the answer nor the list of "
                       f"open pull requests carried its address"
                       + (f": {trouble}" if trouble else "")
                       + f". Look at https://github.com/{repo}/pulls before opening another")
        last = said
        if says_exists(said):
            url, _ = existing(repo, branch, gh)
            return (0, f"already open: {url}") if url else (
                3, f"GitHub says a pull request for {branch} already exists but none was found "
                   f"open; it may have been closed. What it answered: {said[:400]}")
        if not is_limit(said):
            return 3, f"GitHub refused and waiting cannot help: {said[:600]}"
        if attempt == tries:
            break
        pause = header_wait(said) or wait_s
        sleep(pause)

    reading = allowance(gh)
    return 4, (
        f"the limit on CREATING things refused every one of {tries} tries. That limit is not the "
        f"hourly allowance, and the allowance reading does not report it"
        + (f" (it says {reading})" if reading else "")
        + f". So read the refusal, not the allowance, and try again later. "
          f"What GitHub answered: {last[:400]}")
