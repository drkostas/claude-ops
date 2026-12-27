"""project_board: a project kept in step with outside records, writing only what changed."""
import json
import re
import subprocess
from datetime import datetime, timezone

import pytest

from claude_ops import project_board
from claude_ops.project_board import Board, BoardError, NotAuthenticated, OutOfBudget, RateLimited


class AlreadyThere(Exception):
    pass


class LabelTaken(Exception):
    pass


class NotFound(Exception):
    pass


def run(code=0, out="", err=""):
    return subprocess.CompletedProcess([], code, out, err)


class FakeGitHub:
    """gh api graphql against an in-memory repository and project. Each call is kept with the
    operation it ran (the first word after `mutation` or the query's first field)."""

    def __init__(self, project=False, fail=None):
        self.calls, self.ops = [], []
        self.issues, self.items, self.fields = {}, {}, {}
        self.project = {"id": "P1", "number": 3, "title": "Work", "url": "https://github.com/users/o/projects/3"} \
            if project else None
        self.parents, self.fail, self.n, self.ignored = {}, fail, 0, False
        self.labels, self.labelled, self.views, self.label_race = {}, {}, [], False
        self.unindexed, self.searches = set(), []    # issues the search does not see yet; each query asked
        self.honour_repo = True                       # False: a search that answers wider than its repo: asks
        # a listing in pages of page_size (None: one page), its cursor the last item it gave, as
        # GitHub's is stable while items are taken off; on_list runs before each page is answered
        self.order, self.page_size, self.on_list = [], None, None
        self.pulls, self.deny_delete = set(), False   # node ids that are pull requests; deleteIssue refused
        self.hidden = False                           # True: the repository is not shown to this account

    def _id(self, prefix):
        self.n += 1
        return f"{prefix}{self.n}"

    def __call__(self, args, stdin=None):
        self.calls.append(args)
        if args[:3] == ["api", "-X", "PUT"]:
            self.ignored = True
            return run(out="{}")
        req = json.loads(stdin)
        q, v = req["query"], req["variables"]
        if q.lstrip().startswith("mutation"):
            op = re.search(r"\)\s*\{\s*(\w+)", q).group(1)      # after the variable list
        else:
            op = re.search(r"\{\s*(\w+)", q).group(1)
        self.ops.append(op)
        if self.fail and op == self.fail:
            return run(1, json.dumps({"errors": [{"message": f"{op} refused"}]}))
        try:
            return run(out=json.dumps({"data": getattr(self, op)(v)}))
        except AlreadyThere:
            return run(1, json.dumps({"errors": [{"message": "Content already exists in this project"}]}))
        except LabelTaken:
            return run(1, json.dumps({"errors": [{"message": "Name has already been taken"}]}))
        except NotFound as e:
            return run(1, json.dumps({"errors": [{"type": "NOT_FOUND",
                                                  "message": f"Could not resolve to a node with the global id of '{e}'."}]}))
        except PermissionError as e:
            return run(1, json.dumps({"errors": [{"type": "FORBIDDEN", "message": str(e)}]}))

    # queries
    def repository(self, v):
        if "first" in v:                           # the repository's own issues, newest first, in pages
            if self.hidden:
                return {"repository": None}
            mine = sorted((nid for nid, i in self.issues.items() if i.get("repo", "o/r") == "o/r"),
                          key=lambda nid: -self.issues[nid]["number"])
            start = mine.index(v["after"]) + 1 if v.get("after") else 0
            page = mine[start:start + v["first"]]
            return {"repository": {"issues": {
                "pageInfo": {"hasNextPage": start + v["first"] < len(mine), "endCursor": page[-1] if page else None},
                "nodes": [{"id": nid, "number": self.issues[nid]["number"], "body": self.issues[nid]["body"]}
                          for nid in page]}}}
        nodes = [self.project] if self.project else []
        label = {"id": self.labels[v["label"]]} if v.get("label") in self.labels else None
        return {"repository": {"id": "R1", "label": label, "owner": {"id": "U1", "projectsV2": {"nodes": nodes}}}}

    def node(self, v):
        if v.get("id") in self.issues:
            items = [{"id": i, "project": {"id": "P1"}} for i, c in self.items.items() if c == v["id"]]
            return {"node": {"projectItems": {"nodes": items}}}
        if "after" in v:
            if self.on_list:
                self.on_list()
            self.order += [i for i in self.items if i not in self.order]
            start = self.order.index(v["after"]) + 1 if v.get("after") else 0
            live = [i for i in self.order[start:] if i in self.items]
            size = self.page_size or max(len(live), 1)
            page = live[:size]
            nodes = [{"id": i, "content": self.issues.get(self.items[i], {})} for i in page]
            return {"node": {"items": {"pageInfo": {"hasNextPage": len(live) > size,
                                                    "endCursor": page[-1] if page else v.get("after")},
                                       "nodes": nodes}}}
        return {"node": {"views": {"nodes": [
                    {**x, "fields": {"nodes": [{"name": n} for n in x["fields"]]}} for x in self.views]},
                         "fields": {"nodes": [
            {"id": fid, "name": f["name"], "dataType": f["type"],
             **({"options": [{"id": oid, "name": n} for n, oid in f["options"].items()]}
                if f["type"] == "SINGLE_SELECT" else {})} for fid, f in self.fields.items()]}}}

    def resource(self, v):
        return {"resource": {"id": "PR9"} if "/pull/" in v["url"] else None}

    def search(self, v):
        """GitHub's issue search, by words: every issue of the repository whose body holds the quoted
        words, in any position and as the start of a longer word too, as GitHub's matching does."""
        self.searches.append(v["q"])
        repo = re.search(r"repo:(\S+)", v["q"]).group(1)
        words = re.search(r'"([^"]*)"', v["q"]).group(1)
        names = {i: n for n, i in self.labels.items()}
        nodes = [{"id": nid, "number": i["number"], "url": f"https://github.com/{i.get('repo', 'o/r')}/issues/{i['number']}",
                  "title": i["title"], "body": i["body"], "closed": i["closed"],
                  "repository": {"nameWithOwner": i.get("repo", "o/r")},
                  "parent": {"id": self.parents[nid]} if nid in self.parents else None,
                  "labels": {"nodes": [{"name": names[x]} for x in self.labelled.get(nid, [])]}}
                 for nid, i in self.issues.items()
                 if words in i["body"] and nid not in self.unindexed
                 and (not self.honour_repo or i.get("repo", "o/r") == repo)]
        return {"search": {"issueCount": len(nodes), "nodes": nodes}}

    # labels and views
    def createLabel(self, v):
        if self.label_race:
            self.label_race = False
            self.labels[v["name"]] = self._id("L")
            raise LabelTaken
        self.labels[v["name"]] = self._id("L")
        return {"createLabel": {"label": {"id": self.labels[v["name"]]}}}

    def addLabelsToLabelable(self, v):
        self.labelled.setdefault(v["node"], []).extend(v["labels"])
        return {"addLabelsToLabelable": {"clientMutationId": None}}

    def addSubIssue(self, v):
        self.parents[v["child"]] = v["parent"]
        return {"addSubIssue": {"issue": {"id": v["child"]}}}

    def createProjectV2View(self, v):
        vid = self._id("V")
        self.views.append({"id": vid, "name": v["name"], "layout": v["layout"], "filter": "", "fields": []})
        return {"createProjectV2View": {"projectV2View": {"id": vid}}}

    def updateProjectV2View(self, v):
        view = next(x for x in self.views if x["id"] == v["id"])
        names = {fid: f["name"] for fid, f in self.fields.items()}
        view.update(layout=v["layout"], filter=v.get("filter") or "")
        if v.get("config"):
            view["fields"] = [names[i] for i in v["config"]["visibleFieldIds"]]
        return {"updateProjectV2View": {"projectV2View": {"id": v["id"]}}}

    def deleteProjectV2View(self, v):
        if len(self.views) == 1:
            raise AssertionError("a project keeps at least one view")
        self.views = [x for x in self.views if x["id"] != v["id"]]
        return {"deleteProjectV2View": {"clientMutationId": None}}

    # mutations
    def createProjectV2(self, v):
        self.project = {"id": "P1", "number": 3, "title": v["title"], "url": "https://github.com/users/o/projects/3"}
        return {"createProjectV2": {"projectV2": self.project}}

    def createProjectV2Field(self, v):
        fid = self._id("F")
        self.fields[fid] = {"name": v["name"], "type": v["kind"],
                            "options": {o["name"]: self._id("O") for o in v.get("options") or []}}
        return {"createProjectV2Field": {"projectV2Field": {"id": fid}}}

    def updateProjectV2Field(self, v):
        f = self.fields[v["field"]]
        f["options"] = {o["name"]: o.get("id") or self._id("O") for o in v["options"]}
        return {"updateProjectV2Field": {"projectV2Field": {"id": v["field"]}}}

    def createIssue(self, v):
        nid = self._id("I")
        number = len(self.issues) + 1
        self.issues[nid] = {"title": v["title"], "body": v["body"], "closed": False, "closedAt": None,
                            "number": number, "values": {}}
        return {"createIssue": {"issue": {"id": nid, "number": number, "url": f"https://github.com/o/r/issues/{number}"}}}

    def updateIssue(self, v):
        self.issues[v["id"]].update(title=v["title"], body=v["body"])
        return {"updateIssue": {"issue": {"id": v["id"]}}}

    def closeIssue(self, v):
        self.issues[v["id"]].update(closed=True, closedAt="2026-01-01T00:00:00Z")
        return {"closeIssue": {"issue": {"id": v["id"]}}}

    def reopenIssue(self, v):
        self.issues[v["id"]].update(closed=False, closedAt=None)
        return {"reopenIssue": {"issue": {"id": v["id"]}}}

    def addSubIssue(self, v):
        self.parents[v["child"]] = v["parent"]
        return {"addSubIssue": {"issue": {"id": v["parent"]}}}

    def removeSubIssue(self, v):
        self.parents.pop(v["child"], None)
        return {"removeSubIssue": {"issue": {"id": v["parent"]}}}

    def addProjectV2ItemById(self, v):
        for i, c in self.items.items():
            if c == v["content"]:
                raise AlreadyThere(i)
        iid = self._id("T")
        self.items[iid] = v["content"]
        return {"addProjectV2ItemById": {"item": {"id": iid}}}

    def updateProjectV2ItemFieldValue(self, v):
        self.issues.get(self.items[v["item"]], {}).setdefault("values", {})[v["field"]] = v["value"]
        return {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": v["item"]}}}

    def clearProjectV2ItemFieldValue(self, v):
        self.issues.get(self.items[v["item"]], {}).get("values", {}).pop(v["field"], None)
        return {"clearProjectV2ItemFieldValue": {"projectV2Item": {"id": v["item"]}}}

    def updateProjectV2(self, v):
        self.project.update({k: v[k] for k in ("public", "shortDescription") if k in v})
        return {"updateProjectV2": {"projectV2": {"id": v["id"]}}}

    def deleteProjectV2Item(self, v):
        if v["item"] not in self.items:
            raise NotFound(v["item"])
        self.items.pop(v["item"])
        return {"deleteProjectV2Item": {"deletedItemId": v["item"]}}

    def issue(self, v):
        """node(id:) read as an issue: its type, and for an issue its number, body and repository."""
        if v["id"] in self.issues:
            i = self.issues[v["id"]]
            return {"issue": {"__typename": "Issue", "number": i["number"], "body": i["body"],
                              "repository": {"nameWithOwner": i.get("repo", "o/r")}}}
        if v["id"] in self.pulls:
            return {"issue": {"__typename": "PullRequest"}}
        raise NotFound(v["id"])

    def deleteIssue(self, v):
        if self.deny_delete:
            raise PermissionError("Viewer does not have permission to delete this issue")
        if v["id"] not in self.issues:
            raise NotFound(v["id"])
        self.issues.pop(v["id"])
        for item in [i for i, c in self.items.items() if c == v["id"]]:
            self.items.pop(item)                   # GitHub takes a deleted issue off every project
        return {"deleteIssue": {"clientMutationId": None}}


def board(gh, **kw):
    kw.setdefault("selects", {"State": ["Open", "Done"], "Owner": ["alpha"]})
    kw.setdefault("texts", ("Topic",))
    kw.setdefault("pause", 0)
    return Board("o/r", "Work", gh=gh, **kw)


def test_ensure_makes_the_project_and_its_fields_once():
    gh = FakeGitHub()
    b = board(gh)
    assert b.ensure()["id"] == "P1"
    assert sorted(f["name"] for f in gh.fields.values()) == ["Owner", "State", "Topic"]
    assert gh.ops.count("createProjectV2") == 1
    again = board(gh)
    again.ensure()
    assert gh.ops.count("createProjectV2") == 1 and gh.ops.count("createProjectV2Field") == 3


def test_ensure_uses_an_existing_project_and_field():
    gh = FakeGitHub(project=True)
    gh.fields["F0"] = {"name": "State", "type": "SINGLE_SELECT", "options": {"Open": "O0"}}
    b = board(gh)
    b.ensure()
    assert "createProjectV2" not in gh.ops
    assert gh.ops.count("createProjectV2Field") == 2       # Owner and Topic only


def test_put_creates_the_issue_with_its_marker_item_and_fields():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    had = b.put("k1", title="Do it", body="the text", fields={"State": "Open", "Topic": "backups"})
    issue = gh.issues[had["node"]]
    assert issue["body"].startswith("<!-- board-key: k1 -->\n") and issue["body"].endswith("the text")
    assert had["number"] == 1 and had["item"] in gh.items
    assert had["fields"] == {"State": "Open", "Topic": "backups"}
    assert {"text": "backups"} in issue["values"].values()


def test_a_body_longer_than_github_takes_is_cut_with_its_marker_and_a_note():
    # GitHub refuses an issue body over 65,536 characters, and the refusal ended the whole pass
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    lines = [f"line {n} of a long text" for n in range(4000)]
    text = "\n".join(lines)
    had = b.put("k1", title="Long", body=text)
    body = gh.issues[had["node"]]["body"]
    assert len(body.encode("utf-8")) <= 65536, len(body.encode("utf-8"))
    assert body.startswith("<!-- board-key: k1 -->\n")
    kept, note = body.rsplit("\n\n(", 1)
    full = "<!-- board-key: k1 -->\n" + text
    left = len(full) - len(kept)
    assert note == f"{left:,} characters left out here, because GitHub keeps at most 65,536 in an issue body.)", note
    assert full.startswith(kept) and kept.endswith(lines[kept.count("\n") - 1]), kept[-40:]
    before = b.writes
    assert b.put("k1", title="Long", body=text, had=had) == had and b.writes == before


def test_a_cut_counts_bytes_and_never_splits_a_character():
    text = "\u03b1" * 40000                      # 40,000 characters, 80,000 bytes in UTF-8
    cut = project_board.fit_body(text)
    assert len(cut.encode("utf-8")) <= 65536 and "\ufffd" not in cut
    assert project_board.fit_body("short") == "short"
    exact = "x" * 65536
    assert project_board.fit_body(exact) == exact


def test_put_with_nothing_changed_writes_nothing():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    had = b.put("k1", title="Do it", body="x", fields={"State": "Open"})
    before = b.writes
    again = b.put("k1", title="Do it", body="x", fields={"State": "Open"}, had=had)
    assert b.writes == before and again == had


def test_put_writes_only_the_changes():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    had = b.put("k1", title="Do it", body="x", fields={"State": "Open", "Topic": "a"})
    gh.ops.clear()
    had = b.put("k1", title="Do it now", body="x", closed=True, fields={"State": "Done", "Topic": "a"}, had=had)
    assert gh.ops == ["updateIssue", "closeIssue", "updateProjectV2ItemFieldValue"]
    assert gh.issues[had["node"]]["closed"] and had["closed"]
    gh.ops.clear()
    b.put("k1", title="Do it now", body="x", closed=False, fields={"State": "Done", "Topic": "a"}, had=had)
    assert gh.ops == ["reopenIssue"]


def test_a_new_select_value_is_added_keeping_the_old_options():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    old = dict(b.fields["Owner"]["options"])
    b.put("k1", title="t", body="b", fields={"Owner": "beta"})
    owner = next(f for f in gh.fields.values() if f["name"] == "Owner")
    assert owner["options"]["alpha"] == old["alpha"] and "beta" in owner["options"]


def test_an_empty_value_clears_the_field():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    had = b.put("k1", title="t", body="b", fields={"Topic": "a"})
    gh.ops.clear()
    b.put("k1", title="t", body="b", fields={"Topic": ""}, had=had)
    assert gh.ops == ["clearProjectV2ItemFieldValue"]


def test_parent_is_set_moved_and_removed():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    p1 = b.put("goal-1", title="Goal", body="")
    p2 = b.put("goal-2", title="Goal two", body="")
    child = b.put("k1", title="t", body="b", parent=p1["node"])
    assert gh.parents[child["node"]] == p1["node"]
    child = b.put("k1", title="t", body="b", parent=p2["node"], had=child)
    assert gh.parents[child["node"]] == p2["node"]
    child = b.put("k1", title="t", body="b", parent=None, had=child)
    assert child["node"] not in gh.parents


def test_budget_stops_before_a_record_it_cannot_finish():
    gh = FakeGitHub()
    b = board(gh, budget=project_board.PUT_WRITES + 3)
    b.ensure()                                     # project and three fields: four writes
    with pytest.raises(OutOfBudget):
        b.put("k1", title="t", body="b")
    assert not gh.issues


def test_a_failure_part_way_keeps_what_was_written():
    gh = FakeGitHub(fail="addProjectV2ItemById")
    b = board(gh)
    b.ensure()
    with pytest.raises(BoardError) as e:
        b.put("k1", title="t", body="b")
    assert e.value.had["node"] in gh.issues and not e.value.had.get("item")
    gh.fail = None
    gh.ops.clear()
    b.put("k1", title="t", body="b", had=e.value.had)
    assert "createIssue" not in gh.ops and gh.ops == ["addProjectV2ItemById"]


def test_a_record_whose_state_was_never_kept_takes_its_issue_back():
    # the caller made the issue, then stopped before it wrote `had` down (a lost database connection)
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    first = b.put("k1", title="t", body="b")
    gh.ops.clear()
    again = b.put("k1", title="t", body="b", had=None)
    assert len(gh.issues) == 1 and "createIssue" not in gh.ops
    assert again["node"] == first["node"] and again["number"] == first["number"] and again["item"] == first["item"]
    assert gh.ops == ["search", "addProjectV2ItemById", "node"]      # the item is found, not added twice
    assert gh.searches[-1] == 'repo:o/r is:issue in:body "board-key: k1"'


def test_a_taken_back_issue_is_brought_to_what_the_record_says():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    goal = b.put("goal", title="Goal", body="")
    first = b.put("k1", title="t", body="b", parent=goal["node"], labels=["kind:bug"])
    gh.ops.clear()
    again = b.put("k1", title="t two", body="b two", closed=True, parent=None, labels=["kind:bug"], had=None)
    issue = gh.issues[first["node"]]
    assert len(gh.issues) == 2 and issue["title"] == "t two" and issue["body"].endswith("b two") and issue["closed"]
    assert first["node"] not in gh.parents and again["parent"] is None
    assert gh.ops[:4] == ["search", "updateIssue", "closeIssue", "removeSubIssue"]
    assert "addLabelsToLabelable" not in gh.ops and again["labels"] == ["kind:bug"]


def test_only_the_exact_marker_is_taken():
    # the search finds k10's issue for the words "board-key: k1"; it is not k1's
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    k10 = b.put("k10", title="t", body="mentions board-key: k1 in its text")
    gh.ops.clear()
    k1 = b.put("k1", title="t", body="b")
    assert gh.ops[:2] == ["search", "createIssue"] and k1["node"] != k10["node"] and len(gh.issues) == 2


def test_an_issue_of_another_repository_is_not_taken():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    made = b.put("k1", title="t", body="b")
    gh.issues[made["node"]]["repo"] = "o/elsewhere"
    gh.honour_repo = False
    gh.ops.clear()
    again = b.put("k1", title="t", body="b", had=None)
    assert "createIssue" in gh.ops and again["node"] != made["node"]


def test_of_two_issues_with_one_marker_the_lowest_number_is_taken():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    one = b.put("k1", title="t", body="b")
    two = b.put("k1", title="t", body="b")      # made twice before find existed: no had passed
    gh.createIssue({"title": "t", "body": gh.issues[one["node"]]["body"]})
    gh.ops.clear()
    again = b.put("k1", title="t", body="b", had=None)
    assert two["node"] == one["node"]            # put itself now takes it back rather than making a twin
    assert again["number"] == 1 and "createIssue" not in gh.ops


def test_an_issue_the_search_does_not_see_yet_is_made_again():
    # the limit: GitHub's search finds an issue only once it has indexed it
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    made = b.put("k1", title="t", body="b")
    gh.unindexed.add(made["node"])
    gh.ops.clear()
    b.put("k1", title="t", body="b", had=None)
    assert "createIssue" in gh.ops and len(gh.issues) == 2


def test_a_search_github_refused_makes_no_issue():
    gh = FakeGitHub(fail="search")
    b = board(gh)
    b.ensure()
    with pytest.raises(BoardError) as e:
        b.put("k1", title="t", body="b")
    assert not gh.issues and not e.value.had.get("node")


def test_find_reads_and_writes_nothing_else():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    made = b.put("k1", title="t", body="b", labels=["kind:docs"])
    writes, ops = b.writes, len(gh.ops)
    got = b.find("k1")
    assert got == {"node": made["node"], "number": made["number"], "url": made["url"], "title": "t",
                   "body": made["body"], "closed": False, "parent": None, "labels": ["kind:docs"]}
    assert b.writes == writes and gh.ops[ops:] == ["search"]
    assert b.find("k2") is None


def test_rate_limit_is_its_own_error():
    def gh(args, stdin=None):
        return run(1, json.dumps({"errors": [{"message": "You have exceeded a secondary rate limit"}]}))
    with pytest.raises(RateLimited):
        board(gh).ensure()


REFUSED = ('Post "https://api.github.com/graphql": http2: Transport: cannot retry err [stream error: stream ID 1; '
           'REFUSED_STREAM; received from peer] after Request.Body was written; define Request.GetBody to avoid this error')


def test_a_refused_stream_is_sent_again():
    gh, waits, refusals = FakeGitHub(), [], [1]

    def flaky(args, stdin=None):
        if refusals:
            refusals.pop()
            return run(1, "", REFUSED)
        return gh(args, stdin)
    b = board(flaky, sleep=waits.append)
    project = b.ensure()
    # one wait for the refusal (the rest are the writes' own pause, 0 here)
    assert project["number"] and [w for w in waits if w] == [project_board.REFUSED_WAIT]
    assert gh.ops[0] == "repository"          # the refused query reached GitHub once, the second time


def test_a_stream_refused_every_time_is_an_error_after_the_last_try():
    calls, waits = [], []

    def gh(args, stdin=None):
        calls.append(args)
        return run(1, "", REFUSED)
    with pytest.raises(BoardError, match="REFUSED_STREAM"):
        board(gh, sleep=waits.append).ensure()
    assert len(calls) == project_board.REFUSED_TRIES
    assert waits == [project_board.REFUSED_WAIT * n for n in range(1, project_board.REFUSED_TRIES)]


UNSERVED = ("gh: No server is currently available to service your request. Sorry about that. Please try "
            "resubmitting your request and contact us if the problem persists. (HTTP 503)")


def failing(*errors, then=None):
    """A gh that fails with each of `errors` in turn and then answers `then` (an empty reply)."""
    calls, left = [], list(errors)

    def gh(args, stdin=None):
        calls.append(stdin)
        if left:
            return run(1, "", left.pop(0))
        return then(args, stdin) if then else run(0, json.dumps({"data": {}}))
    return gh, calls


def test_a_read_github_did_not_answer_is_sent_again():
    gh, waits = FakeGitHub(), []
    flaky, calls = failing("gh: HTTP 504", UNSERVED, then=gh)
    project = board(flaky, sleep=waits.append).ensure()
    assert project["number"] and [w for w in waits if w] == [project_board.REFUSED_WAIT,
                                                            project_board.REFUSED_WAIT * 2]
    assert gh.ops[0] == "repository"          # the third try reached GitHub
    assert calls[0] == calls[1] == calls[2]


def test_a_read_github_never_answers_is_an_error_after_the_last_try():
    gh, calls = failing(*["HTTP 502: Bad Gateway"] * project_board.REFUSED_TRIES)
    with pytest.raises(BoardError, match="502"):
        board(gh, sleep=lambda s: None).ensure()
    assert len(calls) == project_board.REFUSED_TRIES


@pytest.mark.parametrize("error", ["HTTP 502: Bad Gateway", "gh: HTTP 504"])
def test_a_write_is_not_sent_again_after_a_gateway_error(error):
    # GitHub may have made it before the gateway gave up, and a second createIssue is a second issue
    gh, calls = failing(error)
    with pytest.raises(BoardError, match=error.split(":")[-1].strip()):
        board(gh, sleep=lambda s: None).graphql("mutation { x }", write=True)
    assert len(calls) == 1


def test_a_write_no_server_took_is_sent_again():
    gh, calls = failing(UNSERVED)
    assert board(gh, sleep=lambda s: None).graphql("mutation { x }", write=True) == {}
    assert len(calls) == 2


#: ⭐ THE FAILURES THAT ACTUALLY ARRIVE, as gh and GitHub write them. Taken from one log of a sync
#: that runs every five minutes, where 12 of 21 failures of one call site were these and none was
#: sent again, so each ended that whole pass. The addresses are example ones.
DROPPED = [
    'Post "https://api.github.com/graphql": dial tcp 198.51.100.7:443: i/o timeout',
    'Post "https://api.github.com/graphql": dial tcp 198.51.100.7:443: connect: operation timed out',
    'Post "https://api.github.com/graphql": read tcp 192.0.2.5:53384->198.51.100.7:443: read: '
    'operation timed out',
    'Post "https://api.github.com/graphql": net/http: TLS handshake timeout',
    "unexpected end of JSON input",
    "Something went wrong while executing your query on 2026-11-24T23:02:00Z. Please include "
    "`AAAA:BBBB:CCCC:DDDD:EEEEEEEE` when reporting this issue.",
]


@pytest.mark.parametrize("error", DROPPED)
def test_a_read_the_network_dropped_is_sent_again(error):
    # none of these carries an HTTP status, which is all the retry used to read
    gh = FakeGitHub()
    flaky, calls = failing(error, then=gh)
    assert board(flaky, sleep=lambda s: None).ensure()["number"]
    assert calls[0] == calls[1], "the same request is sent again, and the pass goes on"


@pytest.mark.parametrize("error", DROPPED)
def test_a_write_the_network_dropped_is_not_sent_again(error):
    # a timeout says nothing about whether the mutation reached GitHub, and a second createIssue is
    # a second issue
    gh, calls = failing(error)
    with pytest.raises(BoardError):
        board(gh, sleep=lambda s: None).graphql("mutation { x }", write=True)
    assert len(calls) == 1


def test_a_credential_is_still_never_sent_again():
    # the one failure of that log the retry rightly leaves alone, since asking twice with the same
    # token answers the same way
    gh, calls = failing("gh: Bad credentials (HTTP 401)")
    with pytest.raises(BoardError, match="Bad credentials"):
        board(gh, sleep=lambda s: None).ensure()
    assert len(calls) == 1


def test_any_other_failure_is_not_sent_again():
    gh, calls = failing("HTTP 401: Bad credentials", "HTTP 500: x")
    with pytest.raises(BoardError, match="401"):
        board(gh, sleep=lambda s: None).ensure()
    assert len(calls) == 1


def test_writes_wait_between_each_other():
    gh, waits = FakeGitHub(), []
    b = board(gh, pause=1.5, sleep=waits.append)
    b.ensure()
    assert waits == [1.5] * (b.writes - 1)


def test_prune_takes_off_only_items_closed_long_enough():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    old = b.put("old", title="t", body="b", closed=True)
    new = b.put("new", title="t", body="b", closed=True)
    gh.issues[new["node"]]["closedAt"] = "2026-03-10T00:00:00Z"
    still = b.put("open", title="t", body="b")
    removed = b.prune(days=14, now=datetime(2026, 3, 12, tzinfo=timezone.utc))
    assert removed == 1
    assert old["item"] not in gh.items and new["item"] in gh.items and still["item"] in gh.items
    assert old["node"] in gh.issues                # the issue itself stays


def test_pull_request_by_url():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    assert b.add_pull_request("https://github.com/o/r/pull/4") in gh.items
    assert b.add_pull_request("https://github.com/o/r/issues/4") is None


def test_ignore_notifications():
    gh = FakeGitHub()
    board(gh).ignore_notifications()
    assert gh.ignored and gh.calls[-1][-2:] == ["-F", "ignored=true"]


def test_an_issue_a_workflow_already_added_is_found_not_added_twice():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    parent = b.put("goal", title="Goal", body="")
    # the project's workflow adds every new sub-issue of an issue it holds
    original = gh.addSubIssue

    def add_and_auto_add(v):
        out = original(v)
        gh.items["T-auto"] = v["child"]
        return out
    gh.addSubIssue = add_and_auto_add
    child = b.put("k1", title="t", body="b", parent=parent["node"], fields={"State": "Open"})
    assert child["item"] == "T-auto"
    assert list(gh.items.values()).count(child["node"]) == 1


def test_visibility_and_description_are_set_only_when_they_differ():
    gh = FakeGitHub()
    b = board(gh, public=True, description="Issues of the tools")
    b.ensure()
    assert gh.project["public"] is True and gh.project["shortDescription"] == "Issues of the tools"
    assert gh.ops.count("updateProjectV2") == 1
    board(gh, public=True, description="Issues of the tools").ensure()
    assert gh.ops.count("updateProjectV2") == 1          # already so: no write
    board(gh).ensure()
    assert gh.ops.count("updateProjectV2") == 1          # None leaves both as they are
    board(gh, public=False).ensure()
    assert gh.project["public"] is False and gh.ops.count("updateProjectV2") == 2


def board_with_fields(gh):
    b = Board("o/r", "Work", selects={"State": ["Open"]}, texts=("Topic",), gh=gh, sleep=lambda _: None)
    b.ensure()
    return b


def test_a_missing_label_is_made_and_one_that_exists_is_found():
    gh = FakeGitHub(project=True)
    b = board_with_fields(gh)
    gh.labels["kind:bug"] = "L-old"
    b.set_labels("I1", ["kind:bug", "area:hooks"], repo="o/other")
    assert gh.ops.count("createLabel") == 1 and "area:hooks" in gh.labels
    assert gh.labelled["I1"] == ["L-old", gh.labels["area:hooks"]]
    made = gh.ops.count("repository")
    b.set_labels("I2", ["kind:bug"], repo="o/other")
    assert gh.ops.count("repository") == made, "a label read once is not read again"


def test_a_label_another_writer_made_first_is_used():
    gh = FakeGitHub(project=True)
    b = board_with_fields(gh)
    gh.label_race = True
    assert b.label_id("kind:ci") == gh.labels["kind:ci"]


def test_put_adds_only_the_labels_had_does_not_list_and_takes_none_off():
    gh = FakeGitHub()
    b = board_with_fields(gh)
    had = b.put("k", title="T", body="B", labels=["kind:bug"])
    assert had["labels"] == ["kind:bug"] and gh.ops.count("addLabelsToLabelable") == 1
    same = b.put("k", title="T", body="B", labels=["kind:bug"], had=had)
    assert gh.ops.count("addLabelsToLabelable") == 1 and same["labels"] == ["kind:bug"]
    more = b.put("k", title="T", body="B", labels=["area:x"], had=same)
    assert more["labels"] == ["kind:bug", "area:x"] and "removeLabelsFromLabelable" not in gh.ops


def test_attach_puts_an_issue_under_a_parent():
    gh = FakeGitHub(project=True)
    b = board_with_fields(gh)
    b.attach("I-parent", "I-child")
    assert gh.parents["I-child"] == "I-parent"


WANTED = [{"name": "Goals", "layout": "TABLE_LAYOUT", "filter": "label:goal", "fields": ["State", "Topic"]},
          {"name": "All", "layout": "BOARD_LAYOUT"}]


def view_board():
    gh = FakeGitHub(project=True)
    b = board_with_fields(gh)
    gh.views = [{"id": "V-a", "name": "View 1", "layout": "TABLE_LAYOUT", "filter": "", "fields": []},
                {"id": "V-b", "name": "Theirs", "layout": "TABLE_LAYOUT", "filter": "", "fields": []}]
    return gh, b


def test_views_come_in_order_with_their_filter_and_fields_and_only_named_ones_go():
    gh, b = view_board()
    did = b.ensure_views(WANTED, remove=("View 1",))
    assert [v["name"] for v in gh.views] == ["Theirs", "Goals", "All"]
    goals = gh.views[1]
    assert goals["filter"] == "label:goal" and goals["fields"] == ["State", "Topic"] and goals["layout"] == "TABLE_LAYOUT"
    assert did == ["made Goals", "made All", "removed View 1"]


def test_views_become_first_when_nothing_of_a_person_is_in_the_way():
    gh, b = view_board()
    gh.views = gh.views[:1]
    b.ensure_views(WANTED, remove=("View 1",))
    assert [v["name"] for v in gh.views] == ["Goals", "All"], "a view is made before any is removed"


def test_views_that_already_match_make_no_write():
    gh, b = view_board()
    gh.views = gh.views[:1]
    b.ensure_views(WANTED, remove=("View 1",))
    gh.views[0]["fields"].reverse()     # GitHub answers in the project's own field order
    writes = b.writes
    assert b.ensure_views(WANTED, remove=("View 1",)) == [] and b.writes == writes


def test_a_view_that_drifted_is_changed_in_place():
    gh, b = view_board()
    gh.views = gh.views[:1]
    b.ensure_views(WANTED, remove=("View 1",))
    gh.views[0]["filter"] = "someone changed it"
    assert b.ensure_views(WANTED) == ["changed Goals"] and gh.views[0]["filter"] == "label:goal"


def test_a_view_naming_a_field_the_project_lacks_is_refused():
    gh, b = view_board()
    with pytest.raises(BoardError, match="no field"):
        b.ensure_views([{"name": "X", "layout": "TABLE_LAYOUT", "fields": ["Nope"]}])


def test_seconds_bound_stops_writes_once_spent():
    gh = FakeGitHub()
    now = [0.0]
    b = board(gh, seconds=90, clock=lambda: now[0])
    b.ensure()                                     # inside the bound: the project and its fields are made
    b.put("k1", title="t", body="b")
    now[0] = 91.0
    with pytest.raises(OutOfBudget):
        b.put("k2", title="t", body="b")
    assert len(gh.issues) == 1                     # nothing of the second record was written
    with pytest.raises(OutOfBudget):
        b.graphql("mutation { x }", write=True)


def test_restart_clock_counts_the_seconds_from_then():
    gh = FakeGitHub()
    now = [0.0]
    b = board(gh, seconds=90, clock=lambda: now[0])
    now[0] = 120.0                                 # reads or a wait before the work, past the bound
    b.restart_clock()
    b.ensure()
    b.put("k1", title="t", body="b")               # the work starts with the whole bound
    now[0] = 211.0
    with pytest.raises(OutOfBudget):
        b.put("k2", title="t", body="b")
    assert len(gh.issues) == 1


def test_seconds_bound_never_stops_a_record_part_way():
    gh = FakeGitHub()
    now = [0.0]
    b = board(gh, seconds=90, clock=lambda: now[0])
    b.ensure()
    now[0] = 89.0                                  # the record starts inside the bound ...
    gh_put = gh.createIssue

    def slow_create(v):
        now[0] = 200.0                             # ... and the bound passes while it is being written
        return gh_put(v)
    gh.createIssue = slow_create
    had = b.put("k1", title="t", body="b", fields={"State": "Open"})
    assert had.get("item") and had["fields"] == {"State": "Open"}   # it is finished all the same


def test_prune_stops_quietly_when_the_seconds_are_spent():
    gh = FakeGitHub()
    now = [0.0]
    b = board(gh, seconds=90, clock=lambda: now[0])
    b.ensure()
    old = b.put("old", title="t", body="b", closed=True)
    now[0] = 95.0
    assert b.prune(days=14, now=datetime(2026, 3, 12, tzinfo=timezone.utc)) == 0
    assert old["item"] in gh.items                 # left for the next run


def test_no_seconds_means_no_time_bound():
    gh = FakeGitHub()
    now = [0.0]
    b = board(gh, clock=lambda: now[0])
    b.ensure()
    now[0] = 10_000.0
    assert b.put("k1", title="t", body="b")["item"]


def paged_board(page_size=2, read_s=50.0, seconds=90):
    """A project in pages of two whose every page read takes read_s seconds of the Board's clock."""
    gh = FakeGitHub()
    now = [0.0]
    b = board(gh, seconds=seconds, clock=lambda: now[0])
    b.ensure()
    gh.page_size = page_size

    def read():
        now[0] += read_s
    gh.on_list = read
    return gh, b, now


MARCH = datetime(2026, 3, 12, tzinfo=timezone.utc)


def test_prune_stops_before_a_page_once_the_seconds_are_spent_and_resumes_there():
    gh, b, now = paged_board()
    o1, o2 = b.put("o1", title="t", body="b", closed=True), b.put("o2", title="t", body="b", closed=True)
    x1 = b.put("x1", title="t", body="b")
    o3 = b.put("o3", title="t", body="b", closed=True)
    x2 = b.put("x2", title="t", body="b")
    now[0] = 0.0
    b.restart_clock()
    # page one (o1 o2) is read at 0 s and both are taken off; page two is read at 50 s (x1 o3) and its
    # write comes at 100 s, past the 90 s bound, so the listing stops with o3 still on the project
    assert b.prune(days=14, now=MARCH) == 2
    assert o1["item"] not in gh.items and o2["item"] not in gh.items and o3["item"] in gh.items
    assert b.prune_complete is False and b.prune_after == o2["item"]   # page two again, for o3
    b.restart_clock()
    assert b.prune(days=14, now=MARCH, after=b.prune_after) == 1
    assert o3["item"] not in gh.items and x1["item"] in gh.items and x2["item"] in gh.items
    assert b.prune_complete is True and b.prune_after is None


def test_prune_reads_no_page_past_the_bound():
    gh, b, now = paged_board(read_s=100.0)
    for k in ("x1", "x2", "x3", "x4", "x5"):
        b.put(k, title="t", body="b")
    now[0] = 0.0
    b.restart_clock()
    reads = []
    gh.on_list = lambda: (reads.append(1), now.__setitem__(0, now[0] + 100.0))
    assert b.prune(days=14, now=MARCH) == 0
    assert len(reads) == 1                         # one page read at 0 s; the second would begin at 100 s
    assert b.prune_complete is False and b.prune_after is not None


def test_a_listing_read_to_its_end_says_so():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    b.put("x1", title="t", body="b")
    b.prune(days=14, now=MARCH)
    assert b.prune_complete is True and b.prune_after is None


def test_remove_takes_off_the_named_items_and_counts_a_gone_one_as_taken_off():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    a, c = b.put("a", title="t", body="b"), b.put("c", title="t", body="b")
    keep = b.put("k", title="t", body="b")
    before = len(gh.ops)
    assert b.remove([a["item"], "T-gone", c["item"]]) == [a["item"], "T-gone", c["item"]]
    assert a["item"] not in gh.items and c["item"] not in gh.items and keep["item"] in gh.items
    assert a["node"] in gh.issues                  # the issue itself stays
    assert gh.ops[before:] == ["deleteProjectV2Item"] * 3   # one write each, and no listing


def test_remove_stops_quietly_at_the_bound_and_says_what_it_did():
    gh = FakeGitHub()
    now = [0.0]
    b = board(gh, seconds=90, clock=lambda: now[0])
    b.ensure()
    a, c = b.put("a", title="t", body="b"), b.put("c", title="t", body="b")
    assert b.remove([a["item"]]) == [a["item"]]
    now[0] = 91.0
    assert b.remove([c["item"]]) == []
    assert c["item"] in gh.items                   # left for the next run


def test_remove_lets_any_other_refusal_through():
    gh = FakeGitHub(project=True, fail="deleteProjectV2Item")
    b = board(gh)
    b.ensure()
    with pytest.raises(BoardError, match="refused"):
        b.remove(["T1"])


# -- delete: an issue goes for good only when the Board can prove it wrote it for that key ---------

def test_delete_reads_each_issue_then_deletes_it_and_it_leaves_the_project():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    a, c = b.put("a", title="t", body="b"), b.put("c", title="t", body="b")
    keep = b.put("k", title="t", body="b")
    before = len(gh.ops)
    out = b.delete([("a", a), ("c", c)])
    assert [(x["key"], x["number"], x["outcome"]) for x in out] == [("a", a["number"], "deleted"),
                                                                       ("c", c["number"], "deleted")]
    assert a["node"] not in gh.issues and c["node"] not in gh.issues and keep["node"] in gh.issues
    assert a["item"] not in gh.items and keep["item"] in gh.items
    assert gh.ops[before:] == ["issue", "deleteIssue"] * 2    # a read before every write, one write each


def test_delete_refuses_an_issue_written_for_a_key_that_only_starts_the_same():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    k10 = b.put("k10", title="t", body="b")
    before = len(gh.ops)
    out = b.delete([("k1", k10)])                  # the state of k10 kept against k1 by mistake
    assert out[0]["outcome"] == "refused" and "marker" in out[0]["why"]
    assert k10["node"] in gh.issues and "deleteIssue" not in gh.ops[before:]


def test_delete_refuses_an_issue_whose_marker_line_a_person_removed():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    a = b.put("a", title="t", body="b")
    gh.issues[a["node"]]["body"] = "Rewritten by hand, and the issue is theirs now."
    assert b.delete([("a", a)])[0]["outcome"] == "refused"
    assert a["node"] in gh.issues and "deleteIssue" not in gh.ops


def test_delete_refuses_an_issue_now_in_another_repository():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    a = b.put("a", title="t", body="b")
    gh.issues[a["node"]]["repo"] = "o/elsewhere"   # moved, and its node id kept
    out = b.delete([("a", a)])
    assert out[0]["outcome"] == "refused" and "o/elsewhere" in out[0]["why"]
    assert a["node"] in gh.issues


def test_delete_refuses_when_the_number_is_not_the_one_kept():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    a = b.put("a", title="t", body="b")
    out = b.delete([("a", {**a, "number": a["number"] + 1})])
    assert out[0]["outcome"] == "refused" and f"#{a['number']}" in out[0]["why"]
    assert a["node"] in gh.issues


def test_delete_refuses_a_pull_request_and_a_state_with_no_node():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    gh.pulls.add("PR7")
    before = len(gh.ops)
    out = b.delete([("p", {"node": "PR7", "number": 7}), ("n", {}), ("m", None)])
    assert [x["outcome"] for x in out] == ["refused", "refused", "refused"]
    assert "PullRequest" in out[0]["why"]
    assert gh.ops[before:] == ["issue"]            # nothing kept, nothing read


def test_delete_counts_an_issue_github_no_longer_knows_as_gone_with_no_write():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    out = b.delete([("a", {"node": "I-gone", "number": 4})])
    assert out == [{"key": "a", "number": 4, "outcome": "gone", "why": "GitHub no longer knows this node"}]
    assert "deleteIssue" not in gh.ops


def test_delete_stops_quietly_at_the_write_budget_and_leaves_the_rest():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    had = [(k, b.put(k, title="t", body="b")) for k in ("a", "c", "d")]
    b.budget = b.writes + 2
    out = b.delete(had)
    assert [x["key"] for x in out] == ["a", "c"]
    assert had[2][1]["node"] in gh.issues and gh.ops[-1] == "deleteIssue"   # no read past the budget


def test_delete_stops_quietly_at_the_seconds_bound():
    gh = FakeGitHub()
    now = [0.0]
    b = board(gh, seconds=90, clock=lambda: now[0])
    b.ensure()
    a, c = b.put("a", title="t", body="b"), b.put("c", title="t", body="b")
    assert [x["outcome"] for x in b.delete([("a", a)])] == ["deleted"]
    now[0] = 91.0
    assert b.delete([("c", c)]) == []
    assert c["node"] in gh.issues                  # left for the next run


def test_delete_lets_a_refused_delete_through_so_a_run_without_rights_stops_at_once():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    a = b.put("a", title="t", body="b")
    gh.deny_delete = True
    with pytest.raises(BoardError, match="permission") as refused:
        b.delete([("a", a)])
    assert a["node"] in gh.issues and refused.value.done == []


@pytest.mark.parametrize("stops", ["issue", "deleteIssue"])
def test_a_refusal_in_the_middle_of_a_delete_carries_what_was_done_before_it(stops):
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    a, c, d = (b.put(k, title="t", body="b") for k in ("a", "c", "d"))
    asked, whole = [], b.graphql

    def graphql(query, *args, **more):
        op = "deleteIssue" if "deleteIssue" in query else "issue"
        asked.append(op)
        if op == stops and asked.count(op) == 3:           # the third issue, at its read or at its deletion
            raise BoardError("gh: HTTP 502")
        return whole(query, *args, **more)
    b.graphql = graphql
    with pytest.raises(BoardError, match="502") as refused:
        b.delete([("a", a), ("x", {"node": "I-gone", "number": 4}), ("c", c), ("d", d)][: 4 if stops == "deleteIssue" else 3])
    done = [(x["key"], x["outcome"]) for x in refused.value.done]
    assert done == [("a", "deleted"), ("x", "gone")] + ([("c", "deleted")] if stops == "deleteIssue" else [])
    assert a["node"] not in gh.issues and d["node"] in gh.issues     # what `done` says is what GitHub holds


def test_not_written_here_names_each_reason_and_passes_only_the_exact_issue():
    from claude_ops.project_board import MARKER, not_written_here
    ok = {"__typename": "Issue", "number": 3, "body": MARKER.format(key="k1") + "\ntext",
          "repository": {"nameWithOwner": "O/R"}}
    assert not_written_here("k1", 3, "o/r", ok) is None          # the owner's case is GitHub's own
    assert "marker" in not_written_here("k10", 3, "o/r", ok)
    assert "marker" in not_written_here("k1", 3, "o/r", {**ok, "body": "x\n" + MARKER.format(key="k1")})
    assert "#3" in not_written_here("k1", 4, "o/r", ok)
    assert not_written_here("k1", 3, "o/x", ok) == "the issue is in O/R, not o/x"
    assert "not an issue" in not_written_here("k1", 3, "o/r", {"__typename": "PullRequest"})



# -- marked: the issues the Board wrote, read from GitHub rather than from the caller's record ----------

def test_marked_lists_each_issue_the_board_wrote_newest_first_with_its_key():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    a, c = b.put("a", title="t", body="b"), b.put("topic:c", title="t", body="b")
    assert list(b.marked()) == [{"key": "topic:c", "node": c["node"], "number": c["number"]},
                                {"key": "a", "node": a["node"], "number": a["number"]}]


def test_marked_leaves_out_an_issue_whose_first_line_is_not_a_marker_line():
    from claude_ops.project_board import MARKER
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    a = b.put("a", title="t", body="b")
    for body in ("A person's own issue.", "text\n" + MARKER.format(key="late"), "<!-- board-keys: x -->",
                 "<!-- board-key:  -->", "<!-- board-key: x --> and more"):
        gh.issues[gh._id("I")] = {"title": "t", "body": body, "closed": False, "number": len(gh.issues) + 1}
    assert [m["key"] for m in b.marked()] == ["a"] and a["node"] in gh.issues


def test_marked_reads_page_by_page_and_only_as_far_as_the_caller_goes():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    for k in "abcde":
        b.put(k, title="t", body="b")
    before = len(gh.ops)
    assert [m["key"] for m in b.marked(page=2)] == list("edcba")
    assert gh.ops[before:] == ["repository"] * 3
    before = len(gh.ops)
    first = next(iter(b.marked(page=2)))
    assert first["key"] == "e" and gh.ops[before:] == ["repository"]


def test_marked_writes_nothing_and_uses_none_of_the_write_budget():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    b.put("a", title="t", body="b")
    writes, before = b.writes, len(gh.ops)
    list(b.marked())
    assert b.writes == writes and set(gh.ops[before:]) == {"repository"}


def test_marked_raises_at_the_seconds_bound_rather_than_ending_short():
    gh = FakeGitHub()
    now = [0.0]
    b = board(gh, seconds=90, clock=lambda: now[0])
    b.ensure()
    for k in "abc":
        b.put(k, title="t", body="b")
    listing = b.marked(page=2)
    assert next(listing)["key"] == "c"
    now[0] = 91.0
    assert next(listing)["key"] == "b"             # the page already read is given whole
    with pytest.raises(OutOfBudget):
        next(listing)                              # and the next page is not read, and says so


def test_marked_says_so_when_github_shows_no_repository():
    gh = FakeGitHub()
    b = board(gh)
    gh.hidden = True
    with pytest.raises(BoardError, match="no repository o/r"):
        list(b.marked())


def test_an_issue_marked_finds_can_be_deleted_when_the_caller_kept_nothing_of_it():
    gh = FakeGitHub()
    b = board(gh)
    b.ensure()
    lost, kept = b.put("lost", title="t", body="b"), b.put("kept", title="t", body="b")
    out = b.delete([(m["key"], m) for m in b.marked() if m["key"] == "lost"])
    assert [x["outcome"] for x in out] == ["deleted"]
    assert lost["node"] not in gh.issues and kept["node"] in gh.issues


def test_marker_key_reads_back_the_key_body_with_marker_wrote():
    from claude_ops.project_board import body_with_marker, marker_key
    for key in ("a", "topic:x", "goal://g/1", "3f1c2a7e-0d0e-4f10-8111-422233334444"):
        assert marker_key(body_with_marker(key, "text")) == key
        assert marker_key(body_with_marker(key, "x" * 70000)) == key     # a cut body keeps its first line
    for body in (None, "", "text", "<!-- board-key: -->", " <!-- board-key: k --> x"):
        assert marker_key(body) is None


ANONYMOUS = ("gh: API rate limit exceeded for 192.0.2.1. (But here's the good news: Authenticated "
             "requests get a higher rate limit. Check out the documentation for more details.) (HTTP 403)")


@pytest.mark.parametrize("write", [False, True])
def test_a_call_that_lost_its_login_once_is_sent_again(write):
    """GitHub refused it before it did anything, so a write is as safe to send again as a read."""
    gh, calls = failing(ANONYMOUS)
    assert Board(repo="o/r", title="Work", gh=gh, sleep=lambda s: None).graphql("mutation { a }", write=write) == {}
    assert len(calls) == 2 and calls[0] == calls[1]


def test_anonymous_rate_limit_is_reported_as_a_missing_credential():
    """A rate limit that offers a higher one is the reply to a request with no credential.

    The two need opposite responses. A credentialed caller that runs out waits and retries; an
    anonymous one waits for nothing, because the allowance it hit belongs to its address and is
    shared with everything else calling from there.
    """
    gh, calls = failing(*[ANONYMOUS] * project_board.REFUSED_TRIES)
    board = Board(repo="o/r", title="Work", gh=gh, sleep=lambda s: None)
    with pytest.raises(NotAuthenticated) as raised:
        board.graphql("query { viewer { login } }")
    assert len(calls) == project_board.REFUSED_TRIES
    assert "192.0.2.1" in str(raised.value), "the refusal keeps GitHub's own words, address included"


def test_a_credentialed_rate_limit_is_still_a_rate_limit():
    """The new case must not swallow the old one, which is the way this kind of split goes wrong."""
    def gh(args, stdin=None):
        return run(1, json.dumps({"errors": [{"message": "API rate limit exceeded for user ID 1234"}]}))

    board = Board(repo="o/r", title="Work", gh=gh)
    with pytest.raises(RateLimited):
        board.graphql("query { viewer { login } }")


def test_a_missing_credential_is_still_a_board_error():
    """Anything already catching BoardError keeps catching this, so no caller loses its handling."""
    assert issubclass(NotAuthenticated, BoardError)
    assert not issubclass(NotAuthenticated, RateLimited), \
        "and it is NOT a RateLimited, because a caller that waits on one would wait for nothing"
