"""Sources for a watcher on GitHub: a repository's releases, one pull request, or everything
an author has open in other people's repositories.

`claude_ops.watch.run_source` wants a `fetch()` that returns a list of item ids, and wakes the chat
when an id is new. These two functions are such sources for a project the user does not own and wants
to follow, for example to carry a patch until the project merges it.

- `release_tags(repo)` returns the tag of each of the newest releases, newest first. A new release
  is a new id.
- `pull_request_fingerprint(repo, number)` returns one id that changes when somebody comments on the
  pull request or reviews it, or when it is closed or merged. A changed id is a new id, so the chat is
  woken once per change.
- `parse_fingerprint(fingerprint)` reads such an id back into its fields, for the message.

To follow every issue and pull request an author opened in repositories they do not own, without
naming each one, use `open_items_by(author)` to list them and `item_events(...)` for what other
people did on each: every comment, review, review comment and pushed commit, one id per event, so
a seen-set wakes the chat once per event. `item_state(...)` says whether one that left the open
list was closed or merged.

They read GitHub's public API with no credentials, so a scheduler needs no token. GitHub allows 60
such requests an hour per address. A pull request is two requests (the pull request, and its reviews)
and a release list is one, so a watcher on both that runs every 30 minutes makes 6 an hour.

    from claude_ops.watch import State, lock, run_source
    from claude_ops.github_watch import release_tags, pull_request_fingerprint

    run_source(state, "releases", lambda: release_tags("owner/project"), describe, "my-chat")
    run_source(state, "pull-request", lambda: [pull_request_fingerprint("owner/project", 12)],
               describe_change, "my-chat")
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from collections.abc import Callable

API = "https://api.github.com"
USER_AGENT = "claude-ops-github-watch"


def _get(path: str, *, timeout: float = 30.0, token: str | None = None):
    """The JSON answer of one API path, or an exception (a network error, a rate limit)."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(API + path, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def api_get(token: str | None = None) -> Callable:
    """A `get` for the functions here. With a token, requests are authenticated, which raises
    GitHub's limit from 60 to 5000 an hour. The token is sent in a header and never logged."""
    return lambda path: _get(path, token=token)


def release_tags(repo: str, *, count: int = 20, get: Callable = _get) -> list[str]:
    """The tags of the newest `count` releases of `owner/name`, newest first."""
    return [r["tag_name"] for r in get(f"/repos/{repo}/releases?per_page={count}")]


def pull_request_fields(repo: str, number: int, *, get: Callable = _get) -> dict:
    """What changes on a pull request that its follower wants to hear about."""
    pr = get(f"/repos/{repo}/pulls/{number}")
    reviews = get(f"/repos/{repo}/pulls/{number}/reviews?per_page=100")
    return {"state": pr["state"], "merged": bool(pr["merged"]), "comments": pr["comments"],
            "review_comments": pr["review_comments"], "reviews": len(reviews)}


def pull_request_fingerprint(repo: str, number: int, *, get: Callable = _get) -> str:
    """One id for the pull request's current state, such as
    "open;merged=0;comments=2;review_comments=0;reviews=1". It differs from the last one whenever
    a comment, a review comment or a review was added, or the pull request was closed or merged."""
    f = pull_request_fields(repo, number, get=get)
    return (f"{f['state']};merged={int(f['merged'])};comments={f['comments']};"
            f"review_comments={f['review_comments']};reviews={f['reviews']}")


def parse_fingerprint(fingerprint: str) -> dict:
    """The fields of a `pull_request_fingerprint` back, as {"state", "merged", "comments",
    "review_comments", "reviews"}, with the numbers as integers and merged as a boolean."""
    state, *rest = fingerprint.split(";")
    fields = dict(part.split("=", 1) for part in rest)
    return {"state": state, "merged": fields["merged"] == "1", "comments": int(fields["comments"]),
            "review_comments": int(fields["review_comments"]), "reviews": int(fields["reviews"])}


#: the most pages of 100 read from one list, so a runaway thread cannot use up the hourly limit
MAX_PAGES = 5


def _pages(path: str, get: Callable) -> list:
    sep = "&" if "?" in path else "?"
    out: list = []
    for page in range(1, MAX_PAGES + 1):
        batch = get(f"{path}{sep}per_page=100&page={page}")
        out.extend(batch)
        if len(batch) < 100:
            break
    return out


def open_items_by(author: str, *, include_own: bool = False, get: Callable = _get) -> list[dict]:
    """Every open issue and pull request `author` opened, newest change first, as
    {"repo", "number", "pull_request", "title", "updated_at", "url"}.

    Repositories `author` owns are left out unless `include_own`, because those usually have
    their own follower. One search request covers up to 100 items (GitHub's search allows 10
    unauthenticated requests a minute)."""
    terms = [f"author:{author}", "is:open"] + ([] if include_own else [f"-user:{author}"])
    query = urllib.parse.quote_plus(" ".join(terms), safe=":")
    out = []
    for page in range(1, MAX_PAGES + 1):
        found = get(f"/search/issues?q={query}&sort=updated&order=desc&per_page=100&page={page}")
        items = found.get("items", [])
        for item in items:
            out.append({
                "repo": item["repository_url"].split("/repos/", 1)[1],
                "number": item["number"],
                "pull_request": "pull_request" in item,
                "title": item.get("title", ""),
                "updated_at": item.get("updated_at", ""),
                "url": item.get("html_url", ""),
            })
        if len(items) < 100:
            break
    return out


def _login(user) -> str:
    return (user or {}).get("login") or ""


def _is_bot(user) -> bool:
    return (user or {}).get("type") == "Bot"


def item_events(repo: str, number: int, *, pull_request: bool, me: str, also_me: tuple[str, ...] = (),
                get: Callable = _get) -> list[dict]:
    """What people other than `me` did on one issue or pull request, oldest first, as
    {"id", "kind", "who", "at", "url"}.

    The kinds are "comment", "review" (with its state, such as "review:changes_requested"),
    "review_comment" and "commit" (a commit someone else pushed to the pull request's branch, for
    example a maintainer merging the base branch in). Each id is unique and never changes, so a
    seen-set holds what was already reported. Bot accounts and pending reviews are left out.

    A commit whose author has no linked GitHub account is told apart by its git author. It is
    `me`'s when that name or email is in `also_me`, or when `me` committed it. Otherwise it is
    reported under the git author's name. An issue is one request, a pull request four."""
    base = f"/repos/{repo}"
    events: list[dict] = []
    for c in _pages(f"{base}/issues/{number}/comments", get):
        if _login(c.get("user")) != me and not _is_bot(c.get("user")):
            events.append({"id": f"comment:{c['id']}", "kind": "comment", "who": _login(c.get("user")),
                           "at": c.get("created_at", ""), "url": c.get("html_url", "")})
    if pull_request:
        for r in _pages(f"{base}/pulls/{number}/reviews", get):
            if r.get("state") == "PENDING" or _login(r.get("user")) == me or _is_bot(r.get("user")):
                continue
            events.append({"id": f"review:{r['id']}", "kind": f"review:{str(r.get('state', '')).lower()}",
                           "who": _login(r.get("user")), "at": r.get("submitted_at") or "",
                           "url": r.get("html_url", "")})
        for c in _pages(f"{base}/pulls/{number}/comments", get):
            if _login(c.get("user")) != me and not _is_bot(c.get("user")):
                events.append({"id": f"review_comment:{c['id']}", "kind": "review_comment",
                               "who": _login(c.get("user")), "at": c.get("created_at", ""),
                               "url": c.get("html_url", "")})
        mine = {m.lower() for m in also_me}
        for c in _pages(f"{base}/pulls/{number}/commits", get):
            git_author = (c.get("commit") or {}).get("author") or {}
            who = _login(c.get("author"))
            if not who:
                if _login(c.get("committer")) == me or {str(git_author.get("name", "")).lower(),
                                                        str(git_author.get("email", "")).lower()} & mine:
                    continue
                who = git_author.get("name", "")
            if who == me or _is_bot(c.get("author")):
                continue
            events.append({"id": f"commit:{c['sha']}", "kind": "commit", "who": who,
                           "at": (c.get("commit") or {}).get("committer", {}).get("date", ""),
                           "url": c.get("html_url", "")})
    return sorted(events, key=lambda e: e["at"])


def item_state(repo: str, number: int, *, get: Callable = _get) -> str:
    """"open", "closed" or "merged" for one issue or pull request. One request."""
    issue = get(f"/repos/{repo}/issues/{number}")
    if (issue.get("pull_request") or {}).get("merged_at"):
        return "merged"
    return issue.get("state", "")


# Posts since a time: what a reader of a repository, or of the threads that name the user, has not seen yet.
#
# Everything below only reads. Reading notifications with GET does not mark them as read.

#: the reasons GitHub gives for a notification that asks the user personally, rather than one about a
#: repository the user only watches
ASKED_REASONS = ("mention", "team_mention", "review_requested", "assign")


class ListCut(RuntimeError):
    """A list on GitHub is longer than this module reads, so the part that was read is not the whole list."""


def _whole(path: str, get: Callable, max_pages: int = MAX_PAGES) -> list:
    """Every entry of a list that GitHub serves in pages of 100. Raises ListCut rather than return a part."""
    sep = "&" if "?" in path else "?"
    out: list = []
    for page in range(1, max_pages + 1):
        batch = get(f"{path}{sep}per_page=100&page={page}")
        out.extend(batch)
        if len(batch) < 100:
            return out
    raise ListCut(f"{path.split('?')[0]} has more than {max_pages} pages of 100")


def _number(url: str) -> int:
    return int(str(url).rstrip("/").rsplit("/", 1)[1])


def _post(kind: str, pid: str, repo: str, number: int, title: str, user, at: str, url: str, body) -> dict:
    return {"id": pid, "kind": kind, "repo": repo, "number": number, "title": title or "",
            "who": _login(user), "at": at or "", "url": url or "", "body": body or ""}


def _keep(post: dict, user, since: str, me: str) -> bool:
    """A post counts when someone other than `me` wrote it, it is no bot's, and it was written at or after `since`.
    GitHub writes every time as "YYYY-MM-DDTHH:MM:SSZ", so two such times compare as text."""
    return post["at"] >= since and post["who"] != me and not _is_bot(user)


def _reviews(repo: str, number: int, title: str, since: str, me: str, get: Callable) -> list[dict]:
    out = []
    for r in _whole(f"/repos/{repo}/pulls/{number}/reviews", get):
        if r.get("state") == "PENDING":
            continue
        p = _post(f"review:{str(r.get('state', '')).lower()}", f"review:{r['id']}", repo, number, title,
                  r.get("user"), r.get("submitted_at") or "", r.get("html_url", ""), r.get("body"))
        if _keep(p, r.get("user"), since, me):
            out.append(p)
    return out


def repository_posts(repo: str, since: str, *, me: str = "", get: Callable = _get) -> list[dict]:
    """Every post written in `repo` at or after `since` by anyone but `me` and bot accounts, oldest first.

    A post is an issue or pull request that was opened ("issue", "pull_request"), a comment on one
    ("comment"), a review ("review:approved" and the like) or a review comment ("review_comment"), as
    {"id", "kind", "repo", "number", "title", "who", "at", "url", "body"}, with the post's whole text in
    `body`. Each id is unique on GitHub and never changes, so a seen-set holds what was already told.
    `since` is a UTC time as GitHub writes it, "2026-01-31T09:00:00Z". A post edited later keeps the
    time it was written, so an edit is not a new post.

    Three lists are read, and the reviews of each pull request that changed since then, one request each.
    A list longer than MAX_PAGES pages raises ListCut, so a caller never takes a part for the whole."""
    base = f"/repos/{repo}"
    posts: list[dict] = []
    titles: dict[int, str] = {}
    pulls: list[int] = []
    for i in _whole(f"{base}/issues?state=all&since={since}", get):
        is_pr = "pull_request" in i
        titles[i["number"]] = i.get("title", "")
        if is_pr:
            pulls.append(i["number"])
        p = _post("pull_request" if is_pr else "issue", f"{'pull_request' if is_pr else 'issue'}:{repo}#{i['number']}",
                  repo, i["number"], i.get("title", ""), i.get("user"), i.get("created_at", ""),
                  i.get("html_url", ""), i.get("body"))
        if _keep(p, i.get("user"), since, me):
            posts.append(p)
    for c in _whole(f"{base}/issues/comments?since={since}", get):
        n = _number(c.get("issue_url", ""))
        p = _post("comment", f"comment:{c['id']}", repo, n, titles.get(n, ""), c.get("user"),
                  c.get("created_at", ""), c.get("html_url", ""), c.get("body"))
        if _keep(p, c.get("user"), since, me):
            posts.append(p)
    for c in _whole(f"{base}/pulls/comments?since={since}", get):
        n = _number(c.get("pull_request_url", ""))
        p = _post("review_comment", f"review_comment:{c['id']}", repo, n, titles.get(n, ""), c.get("user"),
                  c.get("created_at", ""), c.get("html_url", ""), c.get("body"))
        if _keep(p, c.get("user"), since, me):
            posts.append(p)
    for n in pulls:
        posts += _reviews(repo, n, titles.get(n, ""), since, me, get)
    return sorted(posts, key=lambda p: (p["at"], p["id"]))


def thread_posts(repo: str, number: int, since: str, *, me: str = "", get: Callable = _get) -> list[dict]:
    """The posts of one issue or pull request written at or after `since`, as `repository_posts` gives them.
    An issue is two requests, a pull request four."""
    base = f"/repos/{repo}"
    i = get(f"{base}/issues/{number}")
    is_pr, title = "pull_request" in i, i.get("title", "")
    posts: list[dict] = []
    p = _post("pull_request" if is_pr else "issue", f"{'pull_request' if is_pr else 'issue'}:{repo}#{number}",
              repo, number, title, i.get("user"), i.get("created_at", ""), i.get("html_url", ""), i.get("body"))
    if _keep(p, i.get("user"), since, me):
        posts.append(p)
    for c in _whole(f"{base}/issues/{number}/comments?since={since}", get):
        p = _post("comment", f"comment:{c['id']}", repo, number, title, c.get("user"),
                  c.get("created_at", ""), c.get("html_url", ""), c.get("body"))
        if _keep(p, c.get("user"), since, me):
            posts.append(p)
    if is_pr:
        for c in _whole(f"{base}/pulls/{number}/comments?since={since}", get):
            p = _post("review_comment", f"review_comment:{c['id']}", repo, number, title, c.get("user"),
                      c.get("created_at", ""), c.get("html_url", ""), c.get("body"))
            if _keep(p, c.get("user"), since, me):
                posts.append(p)
        posts += _reviews(repo, number, title, since, me, get)
    return sorted(posts, key=lambda p: (p["at"], p["id"]))


def changed_repositories(owner: str, since: str, *, get: Callable = _get) -> list[str]:
    """The repositories of `owner` in which an issue or pull request changed at or after `since`, sorted.
    One search request covers 100 changed threads. The search sees the private repositories the token can
    read. It can lag behind by a minute or so, so a repository that must never be missed is also read
    directly. Raises ListCut when GitHub says its answer is incomplete or it has more pages than are read."""
    query = urllib.parse.quote_plus(f"user:{owner} updated:>={since}", safe=":")
    repos: set[str] = set()
    for page in range(1, MAX_PAGES + 1):
        found = get(f"/search/issues?q={query}&sort=updated&order=desc&per_page=100&page={page}")
        if found.get("incomplete_results"):
            raise ListCut(f"GitHub's search for changes in {owner}'s repositories answered only in part")
        items = found.get("items", [])
        repos.update(i["repository_url"].split("/repos/", 1)[1] for i in items)
        if len(items) < 100:
            return sorted(repos)
    raise ListCut(f"more than {MAX_PAGES * 100} threads changed in {owner}'s repositories")


def _web_url(api_url: str) -> str:
    """The page of an issue or pull request, from its API address."""
    if not api_url:
        return ""
    path = api_url.split("/repos/", 1)[-1].replace("/pulls/", "/pull/")
    return f"https://github.com/{path}"


def asked_threads(since: str, *, reasons: tuple[str, ...] = ASKED_REASONS, get: Callable = _get) -> list[dict]:
    """The threads in which the token's user was named or asked personally (a mention, a requested review, an
    assignment) and which changed at or after `since`, read or not, as {"id", "reason", "repo", "type",
    "number", "title", "url", "updated_at"}. `number` is None for a subject that has no issue number, such as
    a discussion or a commit. Needs a token that may read notifications. It reads them with GET only, which
    leaves them unread on GitHub."""
    out = []
    for n in _whole(f"/notifications?all=true&participating=true&since={since}", get):
        if n.get("reason") not in reasons:
            continue
        subject = n.get("subject") or {}
        url = subject.get("url") or ""
        number = _number(url) if subject.get("type") in ("Issue", "PullRequest") and url else None
        out.append({"id": str(n.get("id", "")), "reason": n.get("reason", ""),
                    "repo": (n.get("repository") or {}).get("full_name", ""), "type": subject.get("type", ""),
                    "number": number, "title": subject.get("title", ""), "url": _web_url(url),
                    "updated_at": n.get("updated_at", "")})
    return out
