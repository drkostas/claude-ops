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
Without `words` nothing is held, and neither is a body, a repository or a branch that cannot be read from here.
"""
from __future__ import annotations

import fnmatch
import os
import re

from claude_ops import github_remote
from claude_ops.hooks import commandline, flows, merge_gate
from claude_ops.hooks.git_flows import ask

PR_TOOL = re.compile(r"mcp__[^_]*github[^_]*__(create|update)_pull_request")
#: a body that only names a variable or an output, whose text the line does not show
UNREAD = re.compile(r"\s*\$\{?\w+\}?\s*|.*\$\(.*", re.S)
COMMENT = re.compile(r"<!--.*?-->", re.S)


def squash(call: flows.Call):
    """A merge that squashes, in any of the ways to ask for it."""
    moment = held = False
    if merge_gate.MCP_MERGE.match(call.tool):
        moment, held = True, call.input.get("merge_method") == "squash"
    for cmd, _here in call.steps() if "merge" in call.command else []:
        words = merge_gate.as_program(cmd["words"])
        program = os.path.basename(words[0])
        if "--help" in words or "-h" in words:
            continue
        if program == "gh" and "merge" in words[1:5]:
            words, _repo = commandline._gh_words(words)
            if words[1:3] != ["pr", "merge"]:
                continue
            moment, rest = True, iter(words[3:])
            for w in rest:
                if w in merge_gate.VALUE_OPTIONS["gh"]:
                    next(rest, None)
                elif w == "--squash" or re.fullmatch(r"-[dmr]*s[dmrs]*", w):
                    held = True
        elif program == "gh" and words[1:2] == ["api"] and any(merge_gate.MERGE_PATH.search(w) for w in words):
            moment, held = True, held or any(re.fullmatch(r"(?:-[fF]|--(?:raw-)?field=)?merge_method=squash", w) for w in words)
        elif program == "claude-ops" and words[1:2] == ["merge"]:
            moment, held = True, held or merge_gate.option(words, "--method") == "squash"
    if held:
        return flows.Hold("A squash makes one new commit, so a check that follows the parents of a merge finds no earlier run, "
                          "and branches built on this one conflict. Merge with --merge.")
    return flows.Pass() if moment else None


def _slug_of(folder: str) -> str:
    return (github_remote.slug(ask(folder, "remote", "get-url", "origin")) or "").lower()


def _asks(call: flows.Call) -> list[dict]:
    """Each pull request the call opens or gives a new body: its body (None when nobody can read it here), its
    repository, its folder, and its base and head."""
    tool = PR_TOOL.match(call.tool)
    if tool:
        given = call.input
        if tool.group(1) == "update" and given.get("body") is None:
            return []
        return [{"new": tool.group(1) == "create", "body": str(given.get("body") or ""), "folder": call.cwd,
                 "slug": f"{given.get('owner')}/{given.get('repo')}".lower(), "base": given.get("base"), "head": given.get("head")}]
    if not re.search(r"\bpr\b[\s\S]*\b(?:create|new|edit)\b", call.command):
        return []
    found, sent = [], None
    for cmd, here in call.steps():
        words, repo = commandline._gh_words(cmd["words"])
        if os.path.basename(words[0]) != "gh" or words[1:2] != ["pr"] or words[2:3] not in (["create"], ["edit"]) \
                or "--help" in words:
            continue
        has = any(w.split("=")[0] in ("-b", "--body", "-F", "--body-file") for w in words)
        if words[2] == "edit" and not has:
            continue
        sent = commandline.published_from(call.command, call.cwd) if sent is None else sent
        target = commandline._gh_target(words, here, cmd["env"], repo, cmd["names"])
        titles = {merge_gate.option(words, "-t", "--title")}
        texts = [(t, source) for where, to, t, source in sent if where == "the gh pr text" and to == target and t not in titles]
        unread = not texts or any(isinstance(s, commandline.Unread) or UNREAD.fullmatch(t) for t, s in texts)
        slug = "" if target.startswith(commandline.UNREAD_TARGET) else target[5:].lower() if target.startswith("slug:") else None
        found.append({"new": words[2] == "create", "body": None if unread else "\n".join(t for t, _ in texts), "folder": here,
                      "slug": slug, "base": merge_gate.option(words, "-B", "--base"), "head": merge_gate.option(words, "-H", "--head")})
    return found


def _changes(pr: dict, patterns: list[str]) -> bool:
    """Whether the branch of a new pull request changes a file that matches, as the folder's own git knows it."""
    if not pr["new"] or (pr["slug"] and _slug_of(pr["folder"]) != pr["slug"]):
        return False
    bases = [f"origin/{pr['base']}"] if pr["base"] else ["origin/HEAD", "origin/main", "origin/master"]
    head = str(pr["head"] or "HEAD").split(":")[-1]
    for base in bases:
        names = ask(pr["folder"], "-c", "core.quotePath=false", "diff", "--name-only", f"{base}...{head}", "--")
        if names:
            return any(fnmatch.fnmatch(n, p) for n in names.splitlines() for p in patterns)
    return False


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
        if missing:
            return flows.Hold(f"The body of this pull request lacks: {', '.join(missing)}. {call.settings.get('say', '')}".strip())
    return flows.Pass() if moment else None
