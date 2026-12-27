"""Which repositories a GitHub account stars or watches, read from GitHub's public API with no key.

A tool that reads messages about repositories (a contact form, an issue tracker, a mailbox) often
needs to know whether the account it works for already stars or watches the repository a message
links, for example to treat a message about a starred repository differently. Both lists are
public, so no token is needed, and each costs one request per hundred repositories.

    listed(account, kind)        -> (frozenset of "owner/name", "") or (None, why)
    marks(account, repos, kinds) -> Marks: for each repository the kinds it is in, and the kinds
                                    that could not be read, with why (stars only, unless asked)

The rule is that a list which could not be read is unknown and never empty. A failed request, a
used-up request limit, an answer that is not a list, or more pages than `MAX_PAGES` each make the
whole list unknown, because a list cut short would answer "not starred" for a repository on a page
that was never read. `marks` keeps what it did read, so a repository found in the starred list is
starred even when the watched list could not be read, and a repository found in neither list is
"not in it" only when every list was read.

GitHub answers 204 with no list for another account's watched list, with a key or without one
(checked in December 2026 on accounts that own repositories, which watch at least those), so
"watched" reads as unknown, and `marks` reads only stars unless a caller asks for both. An account's
own watched list, read with its key from /user/subscriptions, holds every repository it was ever
given access to, since GitHub watches those by itself, so it says little about what the account
chose to follow either.

Without a key GitHub allows 60 requests an hour for each address the requests come from, shared by
every program there, so a caller that checks often should keep its own copy of the lists.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

#: GitHub's REST API
API = "https://api.github.com"
#: the lists this module reads, by the word a caller uses, and the path GitHub serves each at
KINDS = {"starred": "starred", "watched": "subscriptions"}
#: repositories asked for in one request, GitHub's largest page
PER_PAGE = 100
#: pages read at most for one list, so a very long list is unknown rather than read for ever
MAX_PAGES = 20
#: how long one request may take, in seconds
TIMEOUT_S = 15.0
#: what a GitHub account name may hold
_ACCOUNT = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
#: the next page's address in a Link header
_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


def _get(url: str, timeout_s: float) -> tuple[int, dict, bytes]:
    """(status, headers with lower-case names, body) of one GET, or raise OSError when nothing came back."""
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "claude-ops", "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b""
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise OSError(str(e)) from e


def _refused(status: int, headers: dict) -> str:
    """Why GitHub refused a request, in words."""
    if status in (403, 429) and headers.get("x-ratelimit-remaining") == "0":
        reset = headers.get("x-ratelimit-reset", "")
        when = time.strftime("%H:%M UTC", time.gmtime(int(reset))) if reset.isdigit() else "later"
        return f"GitHub's limit of requests without a key is used up until {when}"
    if status == 404:
        return "GitHub knows no such account"
    if status == 204:
        return "GitHub answered 204 with no list, which it does for a list it does not show"
    return f"GitHub answered {status}"


def listed(account: str, kind: str = "starred", *, get=_get, timeout_s: float = TIMEOUT_S,
           max_pages: int = MAX_PAGES) -> tuple[frozenset[str] | None, str]:
    """(every repository `account` stars, or watches for kind "watched", as `owner/name`, "") or
    (None, why) when the whole list could not be read. `get(url, timeout_s)` returns (status,
    headers, body) and raises OSError when nothing came back; tests pass their own."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}, not {kind!r}")
    if not isinstance(account, str) or not _ACCOUNT.match(account):
        return None, f"{account!r} is not a GitHub account name"
    url = f"{API}/users/{account}/{KINDS[kind]}?per_page={PER_PAGE}"
    names: set[str] = set()
    for _ in range(max_pages):
        try:
            status, headers, body = get(url, timeout_s)
        except OSError as e:
            return None, f"GitHub could not be reached for the {kind} list of {account}: {e}"
        if status != 200:
            return None, f"the {kind} list of {account} could not be read: {_refused(status, headers)}"
        try:
            page = json.loads(body)
            names.update(r["full_name"] for r in page)
        except (ValueError, TypeError, KeyError) as e:
            return None, f"the {kind} list of {account} came back in a shape this does not read ({type(e).__name__})"
        nxt = _NEXT.search(headers.get("link", ""))
        if not nxt:
            return frozenset(names), ""
        url = nxt.group(1)
    return None, f"the {kind} list of {account} has more than {max_pages} pages of {PER_PAGE}, so it was not read whole"


@dataclass
class Marks:
    """What `marks` found. `found` maps each repository asked about to the kinds whose list holds it,
    and `unread` maps each kind whose list could not be read to why. A repository with no kinds in
    `found` is in none of the lists only when `unread` is empty."""
    found: dict[str, list[str]] = field(default_factory=dict)
    unread: dict[str, str] = field(default_factory=dict)

    def of(self, repo: str) -> list[str] | None:
        """The kinds `repo` is in, or None when it is in none that were read and some could not be."""
        kinds = self.found.get(repo, [])
        return kinds if kinds or not self.unread else None


def marks(account: str, repos, kinds=("starred",), *, get=_get, timeout_s: float = TIMEOUT_S,
          max_pages: int = MAX_PAGES) -> Marks:
    """For each repository in `repos` (`owner/name`, compared without case), the kinds of `kinds`
    whose list for `account` holds it. Each list is read once, and only when `repos` is not empty."""
    repos = list(dict.fromkeys(repos))
    out = Marks(found={r: [] for r in repos})
    if not repos:
        return out
    for kind in kinds:
        names, why = listed(account, kind, get=get, timeout_s=timeout_s, max_pages=max_pages)
        if names is None:
            out.unread[kind] = why
            continue
        lowered = {n.lower() for n in names}
        for r in repos:
            if r.lower() in lowered:
                out.found[r].append(kind)
    return out
