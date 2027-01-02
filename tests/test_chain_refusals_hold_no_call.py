"""Whatever a check of the chain refuses, the line the chain keeps of it holds nothing of the call. Each check that can
refuse is given a call it refuses, with an invented word in it: one that no sentence has, and one of plain letters, as a name can be."""
import datetime as dt
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from claude_ops import hooks
from claude_ops.hooks import chain

WORDS = ["INVENTED-word-77", "zyzzyva"]
#: a link to an invented session, put together here so that no file holds one
LINK = "https://claude" + ".ai/code/" + "session_" + "-".join(("0d0e0f10", "1111", "4222", "8333", "000000000001"))


def bash(command, cwd="/"):
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


def write(path, content):
    return {"tool_name": "Write", "tool_input": {"file_path": str(path), "content": content}, "cwd": "/"}


def tool(text):
    return {"tool_name": "mcp__notes__add", "tool_input": {"text": text}, "cwd": "/"}


def git(folder, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=folder, check=True,
                   capture_output=True)


def repo(tmp, slug="example-org/service"):
    git(tmp, "init", "-q", "work")
    git(tmp / "work", "remote", "add", "origin", f"https://github.com/{slug}.git")
    return tmp / "work"


def conflict_markers(tmp, w):
    r = repo(tmp)
    (r / f"{w}.txt").write_text(f"<<<<<<< HEAD\n{w}\n=======\nb\n>>>>>>> x\n")
    return bash(f"git add {w}.txt", r), None


def guide_files(tmp, w):
    guide = tmp / ".claude" / "skills" / w / "SKILL.md"
    guide.parent.mkdir(parents=True)
    guide.write_text(f"# {w}\n\nUse one axis.\n")
    return {"tool_name": "Skill", "tool_input": {"skill": w}, "cwd": str(tmp)}, None


def held_worktrees(tmp, w):
    r = repo(tmp)
    git(r, "checkout", "-q", "-b", w)
    git(r, "commit", "-q", "--allow-empty", "-m", "a")
    git(r, "worktree", "add", "-q", "-b", "x", str(tmp / w))
    held = tmp / "holders"
    held.mkdir()
    (held / str(os.getpid())).write_text(f"{(tmp / w).resolve()}\n")
    return bash("git rebase main", tmp / w), {"holders": str(held)}


def kept_out(tmp, w):
    rule = {"files": [str(tmp.resolve() / "*.md")], "text": f"({w})", "message": "Say what it does."}
    return write(tmp.resolve() / "n.md", f"run {w} nightly"), {"rules": [rule]}


def no_restore(tmp, w):
    (tmp / "NOTES.md").write_text("by hand\n")
    return bash(f"sometool init {w}"), {"rules": [{"command": "sometool init", "files": [str(tmp / "NOTES.md")]}]}


def public_voice(tmp, w):
    cache = tmp / "visibility.json"
    r = repo(tmp)
    return write(r / f"{w}.md", f"a {w} b"), {"terms": [w], "visibility_cache": str(cache)}


def stale(tmp, w):
    return write(tmp / f"{w}.sh", f'#!/bin/sh\nmake; echo "$(date) {w} $?"\n'), None


MAIL = {"subject": "s", "body": "b"}


def soon():
    """A time a little ahead, made when it is used: a whole run takes longer than it is ahead."""
    return (dt.datetime.now() + dt.timedelta(minutes=5)).strftime("%H:%M")


NOTES = {"tools": {"mcp__notes__add": ["text"]}}


def flows(tmp, w):
    rule = {"moment": {"command": w}, "say": "Use the other command.", "mode": "holds"}
    return bash(f"sometool {w}"), {"log": str(tmp / "flows.jsonl"), "flows": {"a": rule}}


CASES = {
    "flows": flows,
    "clock_ahead": lambda tmp, w: (tool(f"{w} read at {soon()} {w}"), NOTES),
    "rule_at_act": lambda tmp, w: ((tmp / "rules.json").write_text(json.dumps({"a": "Read it once more."})),
                                   ({**bash(f"notify {w}"), "session_id": "s-1"},
                                    {"rules": "rules.json", "moments": [{"name": "message", "bare": "^notify", "rules": ["a"]}]}))[1],
    "conflict_markers": conflict_markers,
    "guarded_labels": lambda tmp, w: (bash(f"gh pr edit 12 -R example-org/{w} --add-label {w}"),
                                      {"rules": [{"labels": [w], "message": "Ask."}]}),
    "guide_files": guide_files,
    "held_worktrees": held_worktrees,
    "helper_acts": lambda tmp, w: ({**bash(f"notify {w}"), "agent_id": "a1", "agent_type": w}, {"acts": [{"what": "sends a message", "commands": ["^notify"]}]}),
    "ignores_stdin": lambda tmp, w: (bash(f"echo {w} | rtk proxy grep {w}"), None),
    "held_devices": lambda tmp, w: (bash(f"adb -s 192.0.2.10:5555 shell am start -d {w}"),
                                    {"devices": [{"name": "the phone", "serials": ["192.0.2.10:5555"]}]}),
    "kept_out": kept_out,
    "mail_guard": lambda tmp, w: ({"tool_name": "mcp__mail__send", "tool_input": {**MAIL, "account": w, "to": f"{w}@example.net"}},
                                  {"mode": "enforce", "send_tools": ["mcp__mail__send"], "draft_tools": [], "rules": [],
                                   "approvals": str(tmp), "log": str(tmp / "log")}),
    "merge_gate": lambda tmp, w: (bash(f"gh pr merge 3 -R example-org/{w}"), {"repositories": [f"example-org/{w}"]}),
    "no_restore": no_restore,
    "no_session_links": lambda tmp, w: (bash(f"git commit -m '{w} {LINK}'"), None),
    "no_way_back": lambda tmp, w: (bash(f"dropdb {w}"), {"databases": [{"names": [w], "way": "Try it on a copy."}]}),
    "plain_voice": lambda tmp, w: (bash(f"gh pr comment 1 --body 'One {w} two.'"),
                                   {"patterns": [{"regex": w, "why": "a word"}]}),
    "protected_checkouts": lambda tmp, w: (write(f"/x/{w}-live/a", w), {"patterns": ["-live(/|$)"]}),
    "public_voice": public_voice,
    "quoted_globs": lambda tmp, w: (bash(f"find . -name *{w}"), None),
    "refused_tools": lambda tmp, w: (tool(w), {"refuse": [{"tools": "mcp__notes__add", "message": "Use another."}]}),
    "relative_time": lambda tmp, w: (tool(f"{w} ran today {w}"), NOTES),
    "stale_status": stale,
    "stray_refs": lambda tmp, w: (bash(f"git fetch origin refs/pull/7/head:refs/remotes/{w}/7", repo(tmp)), None),
    "unexplained_words": lambda tmp, w: (tool(f"The {w} stopped."), {**NOTES, "glossary": {w: f"a {w} of its own"}}),
    "unwritten_reads": lambda tmp, w: (bash(f"sometool --no-record {w} && cat LAST_{w}"), {"pairs": [
        {"program": "sometool", "flag": "--no-record", "reads": [f"LAST_{w}"]}]}),
    "wide_kill": lambda tmp, w: (bash(f"pkill -u {w}"), {}),
}


def test_every_check_that_can_refuse_is_here():
    folder = Path(hooks.__file__).parent
    says = {f.stem for f in folder.glob("*.py") if re.search(r"""print\((UUID\.sub\(REDACTED, )?f?["']Blocked:""", f.read_text())}
    assert says - {"chain"} == set(CASES)


@pytest.fixture
def noon(monkeypatch):
    """A zone where it is about noon now, because a time ahead of the clock stands on the same day there."""
    monkeypatch.setenv("TZ", f"NOON{dt.datetime.now(dt.timezone.utc).hour - 12:+d}")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("word", WORDS)
@pytest.mark.parametrize("name", sorted(CASES))
def test_no_line_of_a_refusal_holds_a_part_of_the_call(name, word, tmp_path, monkeypatch, noon):
    if name == "public_voice":
        from claude_ops.hooks import public_voice as pv
        monkeypatch.setattr(pv, "repo_visibility", lambda slug: "PUBLIC")
    payload, config = CASES[name](tmp_path, word)
    step = {"module": f"claude_ops.hooks.{name}"}
    if config is not None:
        (tmp_path / "config.json").write_text(json.dumps(config))
        step["args"] = ["--config", str(tmp_path / "config.json")]
    state = tmp_path / "state"
    done = chain.chain(json.dumps(payload), [step], str(state))
    lines = chain.refusals(str(state))
    assert [(r["step"], r["kind"]) for r in lines] == [(step["module"], "judged")], done
    assert word.lower() not in (state / chain.REFUSED).read_text().lower(), lines
