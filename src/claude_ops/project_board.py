"""project_board.py — keep a GitHub Project in step with records kept somewhere else.

A program that already keeps its own list of work (tasks, requests, tickets in a database) can show
that list on a GitHub Project, where it has a board view, sub-issue trees and a phone app, without
anyone typing a task twice. This writes one issue per record into a repository, adds each issue to
one project, sets the project's fields from the record, nests issues under a parent issue, and
closes them when the record is closed. The records stay the source of truth: an edit made on
GitHub is overwritten the next time the record is written.

It writes only what changed. `put` takes the state it returned last time for that record (`had`)
and compares, so a pass over a thousand unchanged records makes no write at all. The caller keeps
that state (a row, a JSON file) beside its record.

    board = Board("owner/tracker", "Work", selects={"State": ["Open", "Done"]}, texts=("Topic",))
    board.ensure()                       # the project and its fields, made when missing
    had = board.put("task-17", title="Rotate the backup key", body="...", closed=False,
                    fields={"State": "Open", "Topic": "backups"}, had=None)
    # keep `had`; pass it next time
    board.prune(days=14)                 # closed items leave the board (the issues stay)
    board.set_labels(node, ["kind:bug"], repo="owner/other")   # a missing label is made first
    board.attach(parent_node, child_node)                      # across repositories of one owner
    board.delete([("task-17", had)])     # for good, only an issue it can prove it wrote for that key
    board.ensure_views([{"name": "Goals", "layout": "TABLE_LAYOUT", "filter": "label:goal",
                         "fields": ["Title", "Sub-issues progress"]}], remove=("View 1",))

GitHub limits writes (about 80 a minute and 500 an hour for one account), so each Board counts its
writes and stops at `budget`, raising OutOfBudget before a record it cannot finish. A caller runs
again later and carries on where it stopped. A failure part way through a record raises BoardError
with `had` set to what was written, so the issue it made is not made twice. When `had` was never
kept at all (the caller stopped, or its own next step failed, between the issue being made and the
state being written down), `put` finds the issue again by the marker line its body starts with,
through one search, instead of making a second one.

Everything goes through the gh CLI (`gh api graphql`), so it uses whatever account gh is signed in
to, and needs the `project` scope for the project and `repo` for the issues. Notifications are
never sent to the person whose account writes, and `ignore_notifications()` also stops the
repository's notifications reaching that account from anyone else.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone

#: the first line of every issue body this writes, so an issue can be found by its record's key
MARKER = "<!-- board-key: {key} -->"
#: the longest issue body GitHub takes. A longer one is refused ("Body is too long (maximum is 65536
#: characters)"), and since a refused record ends a pass, every record after it waited too.
BODY_LIMIT = 65536
#: the line that ends a body cut to fit BODY_LIMIT, with the number of characters left out
CUT_NOTE = "\n\n({n} characters left out here, because GitHub keeps at most 65,536 in an issue body.)"
#: the most writes one `put` can make (issue, title or body, state, parent, project item, fields, labels)
PUT_WRITES = 8
#: issues one `find` asks GitHub's search for. Search matches words, so a key that starts another key
#: (k1 and k10) finds both, and only an issue whose first line is the exact marker is taken
FIND_PAGE = 20
#: issues one page of `marked` reads. Each comes with its whole body, which can be 64 KB, so a page is
#: smaller than the 100 GitHub allows
MARKED_PAGE = 50
#: MARKER as a pattern of one whole line, giving back the key
MARKER_LINE = re.compile("^" + re.escape(MARKER).replace(re.escape("{key}"), "(.+)") + "$")
#: the colour a new single-select option gets
COLOR = "GRAY"
#: the colour a label gets when this makes it
LABEL_COLOR = "ededed"
#: what gh prints when GitHub refused a request's HTTP/2 stream. A refused stream was not processed
#: (RFC 9113, section 8.7), so the request is sent again, a write included. gh does not do this itself
#: once it has written the body ("cannot retry err [stream error: ... REFUSED_STREAM ...] after
#: Request.Body was written").
REFUSED_STREAM = "REFUSED_STREAM"
#: what gh prints when GitHub's front end answered for a server that did not. A read is sent again on
#: any of the three. A write is sent again only on a 503 ("No server is currently available to service
#: your request"), which no server took: after a 502 or a 504 the write may have been made, and making
#: some of them twice (a new issue) cannot be undone.
UNAVAILABLE = re.compile(r"\bHTTP 50[234]\b")
UNAVAILABLE_WRITE = re.compile(r"\bHTTP 503\b")
#: ⭐ A READ WHOSE REQUEST NEVER COMPLETED, which has no status code to match on. The retry above
#: reads HTTP statuses, and the failures that actually arrive are mostly below HTTP: the network
#: timing out on the connection, the read or the TLS handshake, a body `gh` could not parse at all,
#: and GitHub's own internal error, which carries a reference to quote when reporting it. Measured
#: over one log of a sync that runs every five minutes: of 21 failures of one call site, 12 were
#: these and not one was sent again, so each ended that whole pass, while the 8 with a gateway
#: status were retried and 1 was a credential the retry rightly leaves alone.
DROPPED_READ = re.compile(r"i/o timeout|operation timed out|TLS handshake timeout"
                          r"|unexpected end of JSON input"
                          r"|Something went wrong while executing your query")
#: how many times a refused or unserved request is sent in all, and the seconds waited before each new
#: try, times its number
REFUSED_TRIES = 3
REFUSED_WAIT = 2.0


def _try_again(stderr: str, write: bool) -> bool:
    """Whether a failed request may be sent again: one GitHub refused or no server took, and a read
    GitHub's own servers failed to answer or the network never carried.

    ⛔ A WRITE KEEPS THE NARROW RULE. A timeout says nothing about whether the mutation reached
    GitHub, and a second createIssue is a second issue, so only "no server took it" (503) and a
    refused stream are sent again. A read can always be asked twice.

    A request that went out without a login (ANONYMOUS_LIMIT) is sent again too, a write included, because GitHub
    refused it before it did anything. gh gives the keychain a few seconds to hand over the login and sends the
    request without one after that, so a busy machine can lose a login for one call. When the login is really gone,
    each try says so and the last one is raised as NotAuthenticated."""
    if REFUSED_STREAM in stderr or ANONYMOUS_LIMIT in stderr:
        return True
    if write:
        return bool(UNAVAILABLE_WRITE.search(stderr))
    return bool(UNAVAILABLE.search(stderr)) or bool(DROPPED_READ.search(stderr))


class BoardError(RuntimeError):
    """A write or read GitHub refused. `had` is the record's state as far as it was written, and `done` the answers a
    run over several records (`delete`) had before the refusal."""

    def __init__(self, message: str, had: dict | None = None, done: list[dict] | None = None):
        super().__init__(message)
        self.had = had
        self.done = done or []


class OutOfBudget(BoardError):
    """The Board has made `budget` writes; run again later."""


#: GitHub adds this to a rate-limit refusal only when the request carried no credential, so it is
#: the one part of the message that tells an anonymous caller apart from a credentialed one.
ANONYMOUS_LIMIT = "Authenticated requests get a higher rate limit"


class RateLimited(BoardError):
    """GitHub refused a write for its rate limit; wait before writing again."""


class NotAuthenticated(BoardError):
    """The request carried no credential, so GitHub applied its limit for anonymous callers.

    This is not a rate limit to wait out. The anonymous allowance is shared by everyone calling
    from the same address, so it can be spent by something else entirely, and waiting changes
    nothing while the credential is still missing. It is reported separately because the two need
    opposite responses, and because the usual cause is an environment where `gh` cannot reach its
    stored token, such as a daemon, a scheduled job or a container that inherits no session.
    """


def _gh(args: list[str], stdin: str | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True, env=env)


def body_with_marker(key: str, body: str) -> str:
    """Pure. The issue body as written: the marker line, then the caller's text, cut to fit (fit_body)."""
    return fit_body(MARKER.format(key=key) + "\n" + body)


def fit_body(text: str, limit: int = BODY_LIMIT) -> str:
    """Pure. `text` when it fits in `limit`, else its start and CUT_NOTE with the number of characters left out.

    The start ends at its last line break, or else its last space, when one falls in the second half of what fits,
    so a cut does not split a word when it can help it. The marker line comes first, so a cut never removes it and
    the issue is still found by its key. The size is measured in UTF-8 bytes, which is never less than the count in
    characters or in UTF-16 units, so the cut fits whichever unit GitHub counts. The answer depends only on `text`,
    so the same long body gives the same digest on every pass and is not written again."""
    if len(text.encode("utf-8")) <= limit:
        return text
    # the note for the whole text is at least as long as the note for any part of it, so its room is enough
    room = limit - len(CUT_NOTE.format(n=f"{len(text):,}").encode("utf-8"))
    head = text.encode("utf-8")[:room].decode("utf-8", "ignore")
    for sep in ("\n", " "):
        at = head.rfind(sep)
        if at > len(head) // 2:
            head = head[:at]
            break
    head = head.rstrip()
    return head + CUT_NOTE.format(n=f"{len(text) - len(head):,}")


def not_written_here(key: str, number: int, repo: str, issue: dict) -> str | None:
    """Pure. Why `issue` (a node as GitHub answers it, with __typename, number, body and repository) is not the issue a
    Board on `repo` wrote for `key` with that number, or None when it is. Board.delete deletes only on None."""
    if issue.get("__typename") != "Issue":
        return f"the node is a {issue.get('__typename') or 'thing GitHub did not name'}, not an issue"
    where = ((issue.get("repository") or {}).get("nameWithOwner") or "")
    if where.lower() != repo.lower():
        return f"the issue is in {where or 'a repository GitHub did not name'}, not {repo}"
    if issue.get("number") != number:
        return f"the node is issue #{issue.get('number')}, not #{number}"
    first = ((issue.get("body") or "").splitlines() or [""])[0].strip()
    if first != MARKER.format(key=key):
        return "its body does not start with this key's marker line, so this Board did not write it for this key"
    return None


def marker_key(body: str | None) -> str | None:
    """Pure. The key whose marker line (MARKER) is the first line of `body`, as body_with_marker writes it, or None
    when the first line is not a marker line. It reads the line not_written_here compares, in the same way."""
    first = ((body or "").splitlines() or [""])[0].strip()
    found = MARKER_LINE.match(first)
    return found.group(1) if found else None


def digest(text: str) -> str:
    """Pure. A short fingerprint of a body, kept in `had` instead of the body itself."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class Board:
    """One repository's issues shown on one project of the repository's owner.

    `selects` maps each single-select field to the options it starts with (a value not among them
    is added the first time a record uses it). `texts` names the text fields. A field that already
    exists on the project is used as it is. `public` makes the project public (True) or private
    (False), and `description` sets its short description; None leaves either as it is. A new
    project starts private.

    `budget` is how many writes one Board may make. `seconds`, when given, also bounds how long it may
    write: once that many seconds have passed since the Board was made (or since restart_clock(), for
    a caller that reads or waits before the work), the next write raises OutOfBudget, as a spent
    write budget does. A record that put() has started is always finished,
    so the bound is checked before each record and before each write outside one. A pass whose calls
    are slow then stops on time and leaves the rest for the next run, instead of running long.
    prune() also checks the bound before each page it reads, because a large project's listing can
    take longer than its writes. When it stops there, `prune_after` holds the cursor to begin from
    the next time, and it is None once a listing has reached its last page.
    """

    def __init__(self, repo: str, title: str, *, selects: dict[str, list[str]] | None = None,
                 texts: tuple[str, ...] = (), budget: int = 60, pause: float = 1.0,
                 public: bool | None = None, description: str | None = None,
                 gh=None, env: dict | None = None, sleep=time.sleep, seconds: float | None = None,
                 clock=time.monotonic):
        self.owner, self.name = repo.split("/", 1)
        self.repo, self.title = repo, title
        self.selects, self.texts = dict(selects or {}), tuple(texts)
        self.public, self.description = public, description
        self.budget, self.pause, self.sleep = budget, pause, sleep
        self.writes = 0
        self.seconds, self.clock = seconds, clock
        self.started = clock()
        self._in_put = False
        self._gh = gh or (lambda args, stdin=None: _gh(args, stdin, env))
        self.project: dict | None = None
        self.repository_id: str | None = None
        self.fields: dict[str, dict] = {}
        self._labels: dict[tuple[str, str], str] = {}
        self.prune_after: str | None = None
        self.prune_complete = False

    # -- talking to GitHub ---------------------------------------------------------------------

    def restart_clock(self) -> None:
        """Count `seconds` from now. For a caller that makes the Board before the work the bound is for, such as
        reads it makes first or a wait for its turn, so that time does not use up the bound."""
        self.started = self.clock()

    def _check_time(self) -> None:
        """Raise OutOfBudget once `seconds` have passed since the Board was made, or since restart_clock()
        (no bound when None)."""
        if self.seconds is not None:
            spent = self.clock() - self.started
            if spent >= self.seconds:
                raise OutOfBudget(f"{spent:.0f} s spent, the bound is {self.seconds:g} s")

    def graphql(self, query: str, variables: dict | None = None, *, write: bool = False) -> dict:
        """Run one GraphQL query or mutation and return its `data`. A write counts against the
        budget and waits `pause` seconds first, so a long pass stays under GitHub's write rate."""
        if write:
            if self.writes >= self.budget:
                raise OutOfBudget(f"{self.writes} writes made, the budget is {self.budget}")
            if not self._in_put:
                self._check_time()
            if self.writes:
                self.sleep(self.pause)
            self.writes += 1
        request = json.dumps({"query": query, "variables": variables or {}})
        for attempt in range(1, REFUSED_TRIES + 1):
            out = self._gh(["api", "graphql", "--input", "-"], request)
            if out.returncode == 0 or attempt == REFUSED_TRIES or not _try_again(out.stderr or "", write):
                break
            self.sleep(REFUSED_WAIT * attempt)
        try:
            reply = json.loads(out.stdout or "{}")
        except ValueError:
            reply = {}
        errors = reply.get("errors") or []
        if out.returncode != 0 or errors:
            words = "; ".join(e.get("message", "") for e in errors) or (out.stderr or "").strip()
            if ANONYMOUS_LIMIT in words:
                # GitHub offers a higher limit only to a caller that did not use one, so this
                # sentence is how an anonymous request is told apart from a credentialed one that
                # ran out. Without the distinction a missing token reads as ordinary load, and the
                # advice that follows a rate limit (wait, then retry) is the wrong advice for it.
                raise NotAuthenticated(words)
            if "rate limit" in words.lower():
                raise RateLimited(words or "rate limited")
            raise BoardError(words or f"gh exited {out.returncode}")
        return reply.get("data") or {}

    def ignore_notifications(self) -> None:
        """Stop the repository's notifications reaching the account gh is signed in to."""
        out = self._gh(["api", "-X", "PUT", f"repos/{self.repo}/subscription", "-F", "ignored=true"])
        if out.returncode != 0:
            raise BoardError((out.stderr or "").strip() or "could not change the subscription")

    # -- the project and its fields ------------------------------------------------------------

    def ensure(self) -> dict:
        """Find the project by its title among the owner's projects, or make it, linked to the
        repository; then make each field that is missing. Returns the project (id, number, url)."""
        data = self.graphql(
            """query($owner: String!, $name: String!, $title: String!) {
                 repository(owner: $owner, name: $name) {
                   id
                   owner { id ... on ProjectV2Owner {
                     projectsV2(first: 20, query: $title) {
                       nodes { id number title url public shortDescription } } } } } }""",
            {"owner": self.owner, "name": self.name, "title": self.title})
        repo = data.get("repository") or {}
        if not repo:
            raise BoardError(f"no repository {self.repo}")
        self.repository_id = repo["id"]
        nodes = ((repo.get("owner") or {}).get("projectsV2") or {}).get("nodes") or []
        found = [p for p in nodes if p.get("title") == self.title]
        if found:
            self.project = found[0]
        else:
            made = self.graphql(
                """mutation($owner: ID!, $title: String!, $repo: ID!) {
                     createProjectV2(input: {ownerId: $owner, title: $title, repositoryId: $repo}) {
                       projectV2 { id number title url public shortDescription } } }""",
                {"owner": repo["owner"]["id"], "title": self.title, "repo": self.repository_id},
                write=True)
            self.project = made["createProjectV2"]["projectV2"]
        self._settle_project()
        self._read_fields()
        for name, options in self.selects.items():
            if name not in self.fields:
                self._create_field(name, "SINGLE_SELECT", options or [name])
        for name in self.texts:
            if name not in self.fields:
                self._create_field(name, "TEXT")
        return self.project

    def _settle_project(self) -> None:
        """Make the project's visibility and short description what was asked, when they differ."""
        change = {}
        if self.public is not None and bool(self.project.get("public")) != self.public:
            change["public"] = self.public
        if self.description is not None and (self.project.get("shortDescription") or "") != self.description:
            change["shortDescription"] = self.description
        if not change:
            return
        sets = ", ".join(f"{k}: ${k}" for k in change)
        types = ", ".join(f"${k}: {'Boolean' if k == 'public' else 'String'}" for k in change)
        self.graphql(
            f"""mutation($id: ID!, {types}) {{ updateProjectV2(input: {{projectId: $id, {sets}}}) {{
                  projectV2 {{ id }} }} }}""",
            {"id": self.project["id"], **change}, write=True)
        self.project.update(change)

    def _read_fields(self) -> None:
        data = self.graphql(
            """query($id: ID!) { node(id: $id) { ... on ProjectV2 { fields(first: 50) { nodes {
                 ... on ProjectV2FieldCommon { id name dataType }
                 ... on ProjectV2SingleSelectField { options { id name } } } } } } }""",
            {"id": self.project["id"]})
        self.fields = {}
        for f in ((data.get("node") or {}).get("fields") or {}).get("nodes") or []:
            if f.get("name"):
                self.fields[f["name"]] = {"id": f["id"], "type": f.get("dataType"),
                                          "options": {o["name"]: o["id"] for o in f.get("options") or []}}

    def _create_field(self, name: str, kind: str, options: list[str] | None = None) -> None:
        variables = {"project": self.project["id"], "name": name, "kind": kind}
        extra = ""
        if kind == "SINGLE_SELECT":
            variables["options"] = [{"name": o, "color": COLOR, "description": ""} for o in options]
            extra = ", singleSelectOptions: $options"
        self.graphql(
            f"""mutation($project: ID!, $name: String!, $kind: ProjectV2CustomFieldType!
                         {", $options: [ProjectV2SingleSelectFieldOptionInput!]" if extra else ""}) {{
                  createProjectV2Field(input: {{projectId: $project, dataType: $kind, name: $name{extra}}}) {{
                    projectV2Field {{ ... on ProjectV2FieldCommon {{ id }} }} }} }}""",
            variables, write=True)
        self._read_fields()

    def option_id(self, field: str, value: str) -> str:
        """The id of a single-select option, adding the option when the field lacks it. GitHub
        replaces a field's whole option list, so the existing options are sent with their ids and
        keep the values already set on items."""
        f = self.fields[field]
        if value in f["options"]:
            return f["options"][value]
        options = [{"id": i, "name": n, "color": COLOR, "description": ""} for n, i in f["options"].items()]
        options.append({"name": value, "color": COLOR, "description": ""})
        self.graphql(
            """mutation($field: ID!, $options: [ProjectV2SingleSelectFieldOptionInput!]) {
                 updateProjectV2Field(input: {fieldId: $field, singleSelectOptions: $options}) {
                   projectV2Field { ... on ProjectV2SingleSelectField { id } } } }""",
            {"field": f["id"], "options": options}, write=True)
        self._read_fields()
        if value not in self.fields[field]["options"]:
            raise BoardError(f"GitHub did not add the option {value!r} to {field}")
        return self.fields[field]["options"][value]

    # -- one record ----------------------------------------------------------------------------

    def put(self, key: str, *, title: str, body: str, closed: bool = False, parent: str | None = None,
            fields: dict[str, str] | None = None, had: dict | None = None,
            labels: list[str] | None = None) -> dict:
        """Make the record's issue say what the record says, writing only what changed since `had`.

        `parent` is the node id of the issue this one sits under (the `node` of its `had`), or None.
        A field set to "" is cleared. `labels` are added to the issue when `had` does not list them,
        and a label is never taken off, since a person may have put it there. Returns the new `had`,
        which the caller keeps.

        When `had` has no node, the issue is looked for first (`find`) and made only when there is
        none, so a record whose state the caller lost gets its own issue back, brought up to date.
        """
        if self.project is None:
            raise BoardError("call ensure() first")
        if self.writes + PUT_WRITES > self.budget:
            raise OutOfBudget(f"{self.writes} writes made, the budget is {self.budget}")
        self._check_time()
        new = dict(had or {})
        new.setdefault("fields", {})
        new["fields"] = dict(new["fields"])
        full = body_with_marker(key, body)
        self._in_put = True
        try:
            if not new.get("node"):
                found = self.find(key)
                if found:
                    new.update(found)
                else:
                    made = self.graphql(
                        """mutation($repo: ID!, $title: String!, $body: String!) {
                             createIssue(input: {repositoryId: $repo, title: $title, body: $body}) {
                               issue { id number url } } }""",
                        {"repo": self.repository_id, "title": title, "body": full}, write=True)["createIssue"]["issue"]
                    new.update(node=made["id"], number=made["number"], url=made["url"],
                               title=title, body=digest(full), closed=False)
            if new.get("title") != title or new.get("body") != digest(full):
                self.graphql(
                    """mutation($id: ID!, $title: String!, $body: String!) {
                         updateIssue(input: {id: $id, title: $title, body: $body}) { issue { id } } }""",
                    {"id": new["node"], "title": title, "body": full}, write=True)
                new.update(title=title, body=digest(full))
            if bool(new.get("closed")) != bool(closed):
                if closed:
                    self.graphql(
                        """mutation($id: ID!) { closeIssue(input: {issueId: $id, stateReason: COMPLETED}) {
                             issue { id } } }""", {"id": new["node"]}, write=True)
                else:
                    self.graphql(
                        """mutation($id: ID!) { reopenIssue(input: {issueId: $id}) { issue { id } } }""",
                        {"id": new["node"]}, write=True)
                new["closed"] = bool(closed)
            if new.get("parent") != parent:
                if parent:
                    self.graphql(
                        """mutation($parent: ID!, $child: ID!) {
                             addSubIssue(input: {issueId: $parent, subIssueId: $child, replaceParent: true}) {
                               issue { id } } }""", {"parent": parent, "child": new["node"]}, write=True)
                else:
                    self.graphql(
                        """mutation($parent: ID!, $child: ID!) {
                             removeSubIssue(input: {issueId: $parent, subIssueId: $child}) { issue { id } } }""",
                        {"parent": new["parent"], "child": new["node"]}, write=True)
                new["parent"] = parent
            if not new.get("item"):
                new["item"] = self.add_item(new["node"])
            for name, value in (fields or {}).items():
                if new["fields"].get(name) != value:
                    self._set_field(new["item"], name, value)
                    new["fields"][name] = value
            missing = [n for n in labels or [] if n not in new.get("labels", [])]
            if missing:
                self.set_labels(new["node"], missing)
                new["labels"] = [*new.get("labels", []), *missing]
        except BoardError as e:
            e.had = new
            raise
        finally:
            self._in_put = False
        return new

    def find(self, key: str) -> dict | None:
        """The issue of this repository whose body starts with `key`'s marker line, as `put` keeps it
        (node, number, url, title, a digest of the body, closed, parent, labels), or None.

        `put` asks this before it makes an issue for a record whose `had` has no node, so an issue
        whose state the caller never kept is taken back instead of made again. It is one search read.
        When several issues carry the marker (made twice before this existed), the one with the lowest
        number is taken. GitHub's search finds an issue only once it has indexed it, so an issue made
        moments before may not be found yet, and a caller still keeps `had` as soon as `put` returns."""
        marker = MARKER.format(key=key)
        words = marker.removeprefix("<!--").removesuffix("-->").strip()
        words = words.replace('"', " ").replace("\\", " ")
        data = self.graphql(
            f"""query($q: String!) {{ search(query: $q, type: ISSUE, first: {FIND_PAGE}) {{ nodes {{
                  ... on Issue {{ id number url title body closed repository {{ nameWithOwner }}
                                 parent {{ id }} labels(first: 50) {{ nodes {{ name }} }} }} }} }} }}""",
            {"q": f'repo:{self.repo} is:issue in:body "{words}"'})
        mine = [n for n in ((data.get("search") or {}).get("nodes") or [])
                if n.get("id") and (n.get("repository") or {}).get("nameWithOwner", "").lower() == self.repo.lower()
                and ((n.get("body") or "").splitlines() or [""])[0].strip() == marker]
        if not mine:
            return None
        issue = min(mine, key=lambda n: n["number"])
        return {"node": issue["id"], "number": issue["number"], "url": issue["url"], "title": issue["title"],
                "body": digest(issue.get("body") or ""), "closed": bool(issue.get("closed")),
                "parent": (issue.get("parent") or {}).get("id"),
                "labels": [n["name"] for n in ((issue.get("labels") or {}).get("nodes") or []) if n.get("name")]}

    def marked(self, *, page: int = MARKED_PAGE):
        """Every issue of this repository whose body starts with a marker line, newest first, each as
        {"key", "node", "number"}. These are the issues `put` wrote, whatever the caller's record still holds of
        them, so a caller whose record has lost a key (a second issue made before `find` existed, a row taken off
        by hand) can still reach that issue, for example to hand it to `delete`, which reads it again first.

        It only reads, one page of `page` issues at a time, and yields as it goes, so a caller that needs a few
        stops after the first page and reads no more. Pull requests are never listed. The seconds bound is checked
        before each page, and OutOfBudget is raised there rather than the listing ending quietly, because a
        listing cut short reads as a repository that holds fewer issues. A repository GitHub does not show this
        account is a BoardError, never an empty listing."""
        after = None
        while True:
            self._check_time()
            data = self.graphql(
                """query($owner: String!, $name: String!, $first: Int!, $after: String) {
                     repository(owner: $owner, name: $name) {
                       issues(first: $first, after: $after, orderBy: {field: CREATED_AT, direction: DESC}) {
                         pageInfo { hasNextPage endCursor } nodes { id number body } } } }""",
                {"owner": self.owner, "name": self.name, "first": page, "after": after})
            if data.get("repository") is None:
                raise BoardError(f"GitHub showed no repository {self.repo} to this account")
            issues = data["repository"].get("issues") or {}
            for issue in issues.get("nodes") or []:
                key = marker_key(issue.get("body"))
                if key is not None and issue.get("id") and isinstance(issue.get("number"), int):
                    yield {"key": key, "node": issue["id"], "number": issue["number"]}
            info = issues.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                return
            if not info.get("endCursor"):
                raise BoardError(f"GitHub said more issues of {self.repo} follow and gave no cursor to read them")
            after = info["endCursor"]

    # -- labels and parents of anything the account can write ------------------------------------

    def label_id(self, name: str, repo: str | None = None) -> str:
        """The id of a label in `repo` (the board's own by default), made when the repository lacks
        it, so a new label never fails a pass."""
        repo = repo or self.repo
        if (repo, name) in self._labels:
            return self._labels[(repo, name)]
        owner, short = repo.split("/", 1)
        read = """query($owner: String!, $name: String!, $label: String!) {
                    repository(owner: $owner, name: $name) { id label(name: $label) { id } } }"""
        found = self.graphql(read, {"owner": owner, "name": short, "label": name}).get("repository") or {}
        if not found:
            raise BoardError(f"no repository {repo}")
        label = (found.get("label") or {}).get("id")
        if not label:
            try:
                label = self.graphql(
                    """mutation($repo: ID!, $name: String!, $color: String!) {
                         createLabel(input: {repositoryId: $repo, name: $name, color: $color}) {
                           label { id } } }""",
                    {"repo": found["id"], "name": name, "color": LABEL_COLOR}, write=True)["createLabel"]["label"]["id"]
            except BoardError as e:
                if "already" not in str(e).lower():    # another writer made it first
                    raise
                label = (self.graphql(read, {"owner": owner, "name": short, "label": name})
                         .get("repository") or {}).get("label", {}).get("id")
                if not label:
                    raise
        self._labels[(repo, name)] = label
        return label

    def set_labels(self, node: str, names: list[str], repo: str | None = None) -> None:
        """Add labels to an issue or pull request of `repo` (by node id). Labels it already has stay."""
        if names:
            self.graphql(
                """mutation($node: ID!, $labels: [ID!]!) {
                     addLabelsToLabelable(input: {labelableId: $node, labelIds: $labels}) { clientMutationId } }""",
                {"node": node, "labels": [self.label_id(n, repo) for n in names]}, write=True)

    def attach(self, parent: str, child: str) -> None:
        """Put an issue under a parent issue (both node ids), which may be in another repository of
        the same owner. An issue that already has a parent keeps it unless this is called for it."""
        self.graphql(
            """mutation($parent: ID!, $child: ID!) {
                 addSubIssue(input: {issueId: $parent, subIssueId: $child, replaceParent: true}) {
                   issue { id } } }""", {"parent": parent, "child": child}, write=True)

    # -- views ---------------------------------------------------------------------------------

    def views(self) -> list[dict]:
        """The project's views in their order: id, name, layout, filter and visible field names."""
        data = self.graphql(
            """query($id: ID!) { node(id: $id) { ... on ProjectV2 { views(first: 50) { nodes {
                 id name layout filter fields(first: 50) { nodes { ... on ProjectV2FieldCommon { name } } } } } } } }""",
            {"id": self.project["id"]})
        return [{"id": v["id"], "name": v["name"], "layout": v.get("layout"), "filter": v.get("filter") or "",
                 "fields": [f["name"] for f in ((v.get("fields") or {}).get("nodes") or []) if f.get("name")]}
                for v in ((data.get("node") or {}).get("views") or {}).get("nodes") or []]

    def ensure_views(self, wanted: list[dict], remove: tuple[str, ...] = ()) -> list[str]:
        """Make `wanted` the project's first views, in that order. Each is {"name", "layout", and
        optionally "filter" and "fields", the visible field names}. Views named in `remove`
        go, and any other view a person made stays, after these. GitHub cannot reorder views, so a
        wanted view that is out of place is made again; a view is made before any is removed, because
        a project keeps at least one. Returns what it did, in words."""
        if self.project is None:
            raise BoardError("call ensure() first")
        have, did = self.views(), []
        names = [w["name"] for w in wanted]
        kept = 0
        while kept < min(len(have), len(wanted)) and have[kept]["name"] == names[kept]:
            kept += 1
        for w, v in zip(wanted[:kept], have[:kept]):
            if self._view_differs(w, v):
                self._write_view(v["id"], w)
                did.append(f"changed {w['name']}")
        for w in wanted[kept:]:
            made = self.graphql(
                """mutation($project: ID!, $name: String!, $layout: ProjectV2ViewLayout!) {
                     createProjectV2View(input: {projectId: $project, name: $name, layout: $layout}) {
                       projectV2View { id } } }""",
                {"project": self.project["id"], "name": w["name"], "layout": w["layout"]},
                write=True)["createProjectV2View"]["projectV2View"]
            self._write_view(made["id"], w)
            did.append(f"made {w['name']}")
        for v in have[kept:]:
            if v["name"] in remove or v["name"] in names:
                self.graphql("""mutation($id: ID!) { deleteProjectV2View(input: {viewId: $id}) { clientMutationId } }""",
                             {"id": v["id"]}, write=True)
                did.append(f"removed {v['name']}")
        return did

    @staticmethod
    def _view_differs(want: dict, view: dict) -> bool:
        return (want["layout"] != view["layout"] or want.get("filter", "") != view["filter"]
                # GitHub answers with the project's own field order, so which are shown is what compares
                or ("fields" in want and set(want["fields"]) != set(view["fields"])))

    def _write_view(self, view: str, want: dict) -> None:
        unknown = [n for n in want.get("fields", []) if n not in self.fields]
        if unknown:
            raise BoardError(f"the project has no field {unknown[0]!r}")
        given = {"visibleFieldIds": [self.fields[n]["id"] for n in want["fields"]]} if "fields" in want else None
        self.graphql(
            """mutation($id: ID!, $layout: ProjectV2ViewLayout!, $filter: String, $config: ProjectV2ViewConfigurationInput) {
                 updateProjectV2View(input: {viewId: $id, layout: $layout, filter: $filter, configuration: $config}) {
                   projectV2View { id } } }""",
            {"id": view, "layout": want["layout"], "filter": want.get("filter", ""), "config": given}, write=True)

    def add_item(self, content_id: str) -> str:
        """Put an issue or pull request (by node id) on the project. Returns the item's id.

        A project's built-in workflows can add an issue first (a new project adds every sub-issue
        of an issue it holds), and GitHub then refuses the add with "Content already exists in this
        project", so the existing item is looked up instead."""
        try:
            data = self.graphql(
                """mutation($project: ID!, $content: ID!) {
                     addProjectV2ItemById(input: {projectId: $project, contentId: $content}) { item { id } } }""",
                {"project": self.project["id"], "content": content_id}, write=True)
            return data["addProjectV2ItemById"]["item"]["id"]
        except BoardError as e:
            if "already exists" not in str(e).lower():
                raise
        data = self.graphql(
            """query($id: ID!) { node(id: $id) {
                 ... on Issue { projectItems(first: 50) { nodes { id project { id } } } }
                 ... on PullRequest { projectItems(first: 50) { nodes { id project { id } } } } } }""",
            {"id": content_id})
        for it in (((data.get("node") or {}).get("projectItems") or {}).get("nodes")) or []:
            if (it.get("project") or {}).get("id") == self.project["id"]:
                return it["id"]
        raise BoardError(f"GitHub says {content_id} is on the project, but it has no item there")

    def add_pull_request(self, url: str) -> str | None:
        """Put a pull request on the project by its URL. Returns the item id, or None when the URL
        is not a pull request GitHub knows."""
        data = self.graphql("""query($url: URI!) { resource(url: $url) { ... on PullRequest { id } } }""",
                            {"url": url})
        node = (data.get("resource") or {}).get("id")
        return self.add_item(node) if node else None

    def _set_field(self, item: str, name: str, value: str) -> None:
        f = self.fields.get(name)
        if f is None:
            raise BoardError(f"the project has no field {name!r}")
        if value == "":
            self.graphql(
                """mutation($project: ID!, $item: ID!, $field: ID!) {
                     clearProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item, fieldId: $field}) {
                       projectV2Item { id } } }""",
                {"project": self.project["id"], "item": item, "field": f["id"]}, write=True)
            return
        if f["type"] == "SINGLE_SELECT":
            given = {"singleSelectOptionId": self.option_id(name, value)}
        else:
            given = {"text": value}
        self.graphql(
            """mutation($project: ID!, $item: ID!, $field: ID!, $value: ProjectV2FieldValue!) {
                 updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item, fieldId: $field,
                                                       value: $value}) { projectV2Item { id } } }""",
            {"project": self.project["id"], "item": item, "field": f["id"], "value": given}, write=True)

    # -- keeping the board small ---------------------------------------------------------------

    def prune(self, days: float, now: datetime | None = None, *, after: str | None = None) -> int:
        """Take off the project every issue and pull request closed more than `days` ago. The
        issues and pull requests themselves stay. Returns how many items it took off; stops
        quietly when the write budget or the seconds bound is spent, and the next run takes off the
        rest. `after` begins the listing at that cursor (a `prune_after` an earlier call left).
        Afterwards `prune_after` is the cursor to begin from next time (None for the start), and
        `prune_complete` says whether this call read the listing to its last page."""
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)
        removed = 0
        self.prune_after, self.prune_complete = after, False
        while True:
            try:
                self._check_time()                 # a listing of many pages is bounded too, not only its writes
            except OutOfBudget:
                self.prune_after = after
                return removed
            data = self.graphql(
                """query($id: ID!, $after: String) { node(id: $id) { ... on ProjectV2 {
                     items(first: 100, after: $after) {
                       pageInfo { hasNextPage endCursor }
                       nodes { id content { ... on Issue { closed closedAt }
                                            ... on PullRequest { closed closedAt } } } } } } }""",
                {"id": self.project["id"], "after": after})
            items = ((data.get("node") or {}).get("items")) or {}
            for it in items.get("nodes") or []:
                c = it.get("content") or {}
                at = c.get("closedAt")
                if c.get("closed") and at and datetime.fromisoformat(at.replace("Z", "+00:00")) < cutoff:
                    try:
                        self.graphql(
                            """mutation($project: ID!, $item: ID!) {
                                 deleteProjectV2Item(input: {projectId: $project, itemId: $item}) { deletedItemId } }""",
                            {"project": self.project["id"], "item": it["id"]}, write=True)
                    except OutOfBudget:
                        self.prune_after = after           # this page again, for the items it did not take off
                        return removed
                    removed += 1
            page = items.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                self.prune_after, self.prune_complete = None, True
                return removed
            after = page.get("endCursor")

    def remove(self, items) -> list[str]:
        """Take the named project items off the project, each one a write. Returns the ids taken
        off, with any the project no longer holds counted as taken off, in the order given. It
        stops quietly when the write budget or the seconds bound is spent, so the ids it did not
        reach are left for the next run. For a caller that already knows which items to take off,
        so it need not list the project."""
        done: list[str] = []
        for item in items:
            try:
                self.graphql(
                    """mutation($project: ID!, $item: ID!) {
                         deleteProjectV2Item(input: {projectId: $project, itemId: $item}) { deletedItemId } }""",
                    {"project": self.project["id"], "item": item}, write=True)
            except OutOfBudget:
                break
            except BoardError as e:
                if "could not resolve to a node" not in str(e).lower():
                    raise
            done.append(item)
        return done

    def delete(self, issues) -> list[dict]:
        """Delete issues this Board wrote, for good. `issues` is a list of (key, had) pairs, each `had` as `put`
        returned it for that key. Deleting an issue cannot be undone, so each one is read first, and it is deleted
        only when GitHub answers, at that moment, that its node is an issue (never a pull request) of this Board's
        repository, with the number `had` names, whose body starts with `put`'s marker line for that key. Anything
        else is refused and left exactly as it is, so a key kept against the wrong issue never deletes other work.

        Returns one answer per issue reached, in the order given: {"key", "number", "outcome", "why"}, where the
        outcome is "deleted", "gone" (GitHub no longer knows the node, which a caller counts as deleted) or "refused"
        (with why). Each deletion is one write, so it stops quietly when the write budget or the seconds bound is
        spent, and the issues it did not reach are left for the next run. Any other refusal from GitHub is raised,
        so a token without admin rights on the repository stops the run on its first issue. The error's `done` holds
        the answers so far, since what was deleted before the refusal is gone all the same."""
        done: list[dict] = []
        for key, had in issues:
            had = had or {}
            node, number = had.get("node"), had.get("number")
            try:
                self._check_time()
            except OutOfBudget:
                break
            if self.writes >= self.budget:
                break
            answer = {"key": key, "number": number}
            if not node or not isinstance(number, int):
                done.append({**answer, "outcome": "refused", "why": "no node and number were kept for this key"})
                continue
            try:
                found = self.graphql(
                    """query($id: ID!) { issue: node(id: $id) { __typename
                         ... on Issue { number body repository { nameWithOwner } } } }""", {"id": node}).get("issue")
            except BoardError as e:
                if "could not resolve to a node" not in str(e).lower():
                    e.done = done
                    raise
                found = None
            if found is None:
                done.append({**answer, "outcome": "gone", "why": "GitHub no longer knows this node"})
                continue
            why = not_written_here(key, number, self.repo, found)
            if why:
                done.append({**answer, "outcome": "refused", "why": why})
                continue
            try:
                self.graphql("""mutation($id: ID!) { deleteIssue(input: {issueId: $id}) { clientMutationId } }""",
                             {"id": node}, write=True)
            except OutOfBudget:
                break
            except BoardError as e:
                if "could not resolve to a node" not in str(e).lower():
                    e.done = done
                    raise
                done.append({**answer, "outcome": "gone", "why": "GitHub no longer knows this node"})
                continue
            done.append({**answer, "outcome": "deleted", "why": ""})
        return done
