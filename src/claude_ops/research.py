"""Keep a research that many helpers do as a tree, in plain files.

A research that is too large for one helper is cut into paths. One helper takes each path and answers one question. It
comes back with an answer and with leads, which are new questions. A lead becomes a path of the next layer, joins one
that is there, or is dropped. Kept by hand, such a tree soon says less than what happened. The costs are copied from a
notice, a dropped lead leaves no reason, and nobody else can go on with it once the session has ended.

This keeps the tree in a folder:

    research.jsonl     one line for each thing the session said, only ever added to
    tree.md            the same as a table that a person reads, written again after each change
    notes/<path>.md    the whole answer of each helper

The session says only what nobody else knows. That is the question, where it came from, what became of each lead and why.
When a helper ran, on which model, with how many steps and tokens and how it ended are read from the transcript that
Claude Code writes for it. Claude Code deletes old transcripts, so `end` writes those figures down once, beside the note.

    claude-ops research new FOLDER "the question" --decides "what depends on it" [--layers 2]
    claude-ops research path FOLDER ID "its question" [--view Scout] [--parents 1,3] [--leads L2,L5]
    claude-ops research helper FOLDER ID AGENT_ID     # the id the Agent tool gives back
    claude-ops research end FOLDER ID "one sentence"  # saves the note and the figures
    claude-ops research lead FOLDER ID "a new question"
    claude-ops research drop FOLDER LEAD "why"        # or: join FOLDER LEAD PATH "why"
    claude-ops research cut FOLDER ID "why"           # or: back FOLDER ID "why", to take it up again
    claude-ops research show FOLDER [--json]

`research.read(folder)` gives a program the same as `show --json`.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from . import paths

LOG, TREE, NOTES = "research.jsonl", "tree.md", "notes"
#: the first line of a tree.md this module wrote. Another tree.md is somebody's own file and is never written over
MARK = "<!-- written by claude-ops research, change research.jsonl through the command -->"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,19}")
AGENT = re.compile(r"[A-Za-z0-9_-]{6,80}")
#: a pause longer than this between two lines of a transcript is no work (the machine slept, a limit was reached)
PAUSE_S = 600
#: a helper that has not ended and wrote nothing for this long is called silent, because nobody can say if it still runs
SILENT_S = 1800


#: the tool through which a helper that must answer in a fixed form hands in its answer. Its transcript ends with the
#: tool's result, and no message says that the turn ended
FORM = "StructuredOutput"


class Refused(Exception):
    """What was asked does not fit the tree. The text says why."""


def _text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "\n".join(c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text")


def _parts(message: dict, kind: str) -> list[dict]:
    content = message.get("content")
    return [c for c in content if isinstance(c, dict) and c.get("type") == kind] if isinstance(content, list) else []


def find(agents: set[str], root: Path) -> dict[str, Path]:
    """The transcripts of these helpers under `root`, in one walk over the sessions' folders that ends when all are
    found. A helper whose transcript is not there is left out (Claude Code deletes old ones)."""
    wanted, found = {f"agent-{a}.jsonl": a for a in agents}, {}
    if not wanted:
        return found
    for folder in root.glob("*/*/subagents"):
        # a helper that a workflow started writes one folder deeper
        for d in (folder, *folder.glob("workflows/*")):
            with contextlib.suppress(OSError):
                for name in wanted.keys() & set(os.listdir(d)):
                    found[wanted[name]] = d / name
        if len(found) == len(wanted):
            break
    return found


class _Helpers:
    """The transcripts of a tree's helpers for the time of one command. The disk is walked once at most, and not at all
    when each transcript is still where its line in research.jsonl says. Each one is read once."""

    def __init__(self, root: Path | None, now: float | None):
        self.root, self.now = Path(root) if root is not None else paths.PROJECTS, now
        self.where: dict[str, Path | None] = {}
        self.read: dict[str, dict] = {}

    def look_for(self, helpers: dict[str, str | None]) -> None:
        """Find these helpers, {id: where its transcript was, under the root, or None}."""
        for agent, rel in helpers.items():
            if agent not in self.where and rel and (self.root / rel).is_file():
                self.where[agent] = self.root / rel
        missing = {a for a in helpers if a not in self.where}
        self.where |= dict.fromkeys(missing) | find(missing, self.root)

    def rel(self, agent: str) -> str | None:
        at = self.where.get(agent)
        return str(at.relative_to(self.root)) if at else None

    def did(self, agent: str) -> dict | None:
        at = self.where.get(agent)
        if at is None:
            return None
        if agent not in self.read:
            self.read[agent] = measure(at, self.now)
        return self.read[agent]


def measure(path: Path, now: float | None = None) -> dict:
    """What one helper did, from its transcript: {"state", "model", "began", "last", "minutes", "steps", "new_tokens",
    "cached_tokens", "answer"}. `state` is finished, running, silent, stopped or failed. `new_tokens` were read for the
    first time or written, and `cached_tokens` were read again from the cache, which costs far less. A line that cannot
    be read is passed over, because the last one may be half written."""
    at, use, steps, handed_in = [], {}, set(), {}
    model, state, answer, last_id = None, "running", "", None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            with contextlib.suppress(KeyError, ValueError, AttributeError):
                at.append(datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp())
            message = d.get("message") if isinstance(d.get("message"), dict) else {}
            if d.get("type") == "user":
                state = "stopped" if _text(message).startswith("[Request interrupted by user") else "running"
                taken = [handed_in[c["tool_use_id"]] for c in _parts(message, "tool_result")
                         if c.get("tool_use_id") in handed_in and not c.get("is_error")]
                if taken:
                    state, answer = "finished", "```json\n" + json.dumps(taken[-1], ensure_ascii=False, indent=1) + "\n```"
            elif d.get("type") == "assistant" and d.get("isApiErrorMessage"):
                state = "failed"
            elif d.get("type") == "assistant":
                # one message is written as several lines, one for each part, and each repeats the same usage
                if message.get("id") != last_id:
                    last_id, answer = message.get("id"), ""
                answer += _text(message)
                model, use[last_id] = message.get("model") or model, message.get("usage") or {}
                called = _parts(message, "tool_use")
                steps |= {c.get("id") for c in called}
                handed_in |= {c.get("id"): c.get("input") for c in called if c.get("name") == FORM}
                state = "finished" if message.get("stop_reason") in ("end_turn", "stop_sequence") else "running"
    if state == "running" and (now if now is not None else time.time()) - (at[-1] if at else path.stat().st_mtime) > SILENT_S:
        state = "silent"

    def total(*names: str) -> int:
        return sum(u.get(n) or 0 for u in use.values() for n in names)

    return {"state": state, "model": model, "began": at[0] if at else None, "last": at[-1] if at else None,
            "minutes": round(sum(b - a for a, b in zip(at, at[1:]) if 0 <= b - a <= PAUSE_S) / 60, 1), "steps": len(steps),
            "new_tokens": total("input_tokens", "cache_creation_input_tokens", "output_tokens"),
            "cached_tokens": total("cache_read_input_tokens"), "answer": answer.strip() if state == "finished" else ""}


def _lines(folder: Path) -> list[dict]:
    try:
        raw = (folder / LOG).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise Refused(f"{folder} holds no research, start one with new") from None
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def fold(lines: list[dict]) -> dict:
    """Pure. The tree that the lines of research.jsonl make, with nothing measured in it yet."""
    tree: dict = {"question": None, "decides": None, "layers": None, "began": None, "paths": {}, "leads": {}}
    for x in lines:
        do, p = x["do"], tree["paths"].get(x.get("id"))
        if do == "new":
            tree |= {"question": x["question"], "decides": x["decides"], "layers": x["layers"], "began": x["at"]}
        elif do == "path":
            parents = x["parents"]
            tree["paths"][x["id"]] = {
                "question": x["question"], "view": x["view"], "parents": parents, "leads": x["leads"], "at": x["at"],
                "layer": 1 + max((tree["paths"][q]["layer"] for q in parents), default=0),
                "helpers": {}, "cut": None, "said": None, "note": None, "measured": None}
            for lead in x["leads"]:
                tree["leads"][lead] |= {"became": "path", "path": x["id"]}
        elif do == "helper":
            p["helpers"][x["agent"]] = x["file"]
            p |= {"said": None, "note": None, "measured": None}
        elif do == "end":
            p |= {"said": x["said"], "note": x["note"], "measured": x["measured"]}
        elif do in ("cut", "back"):
            p["cut"] = x["why"] if do == "cut" else None
        elif do == "lead":
            tree["leads"][x["lead"]] = {"path_from": x["id"], "question": x["question"], "became": None, "path": None, "why": None}
        elif do in ("drop", "join"):
            tree["leads"][x["lead"]] |= {"became": "dropped" if do == "drop" else "joined", "path": x.get("id"), "why": x["why"]}
    return tree


def _figures(p: dict, helpers: _Helpers) -> dict:
    """What the helpers of one path did together. The state is that of the last one."""
    if p["measured"]:
        return p["measured"]
    if not p["helpers"]:
        return {"state": "waiting"}
    each = [helpers.did(a) for a in p["helpers"]]
    known = [e for e in each if e]
    if not known:
        return {"state": "unknown"}
    out = {k: v for k, v in known[-1].items() if k != "answer"}
    out["began"] = min((e["began"] for e in known if e["began"]), default=None)
    out |= {k: round(sum(e[k] for e in known), 1) for k in ("minutes", "steps", "new_tokens", "cached_tokens")}
    return out if each[-1] else out | {"state": "unknown"}


def _measured(tree: dict, helpers: _Helpers) -> dict:
    helpers.look_for({a: rel for p in tree["paths"].values() if not p["measured"] for a, rel in p["helpers"].items()})
    for p in tree["paths"].values():
        p["did"] = _figures(p, helpers)
    tree["open_leads"] = [k for k, v in tree["leads"].items() if v["became"] is None]
    return tree


def read(folder: Path | str, root: Path | None = None, now: float | None = None) -> dict:
    """The whole tree, with the figures of each path under "did". A path that was cut while its helper runs says so in
    both places ("cut" and "did"), because cutting a path does not stop anybody."""
    return _measured(fold(_lines(Path(folder))), _Helpers(root, now))


def _cell(text: object) -> str:
    return " ".join(str(text or "").split()).replace("|", "\\|")


def state_words(p: dict) -> str:
    """The state of one path in words a person reads."""
    state = p["did"]["state"]
    if p["cut"] is not None:
        return "cut, and its helper still runs" if state == "running" else "cut"
    if p["note"]:
        return "done"
    return {"finished": "finished, its note is not saved yet", "silent": "silent for half an hour or more",
            "unknown": "unknown, its transcript is gone"}.get(state, state)


def words(tree: dict) -> str:
    """tree.md, for a person."""
    def when(t: float | None) -> str:
        return f"{datetime.fromtimestamp(t):%d %b %H:%M}" if t else ""

    out = [MARK, "", f"# {_cell(tree['question'])}", "", f"What depends on it. {_cell(tree['decides'])}", ""]
    if tree["layers"]:
        out += [f"Layers planned: {tree['layers']}", ""]
    out += ["| Path | Question | Comes from | Model | Began | Minutes | Steps | New tokens | State | What it brought |",
            "|---|---|---|---|---|---|---|---|---|---|"]
    for key, p in tree["paths"].items():
        did = p["did"]
        asks = f"{p['view']}. {p['question']}" if p["view"] else p["question"]
        brought = _cell(p["said"]) + (f" [note]({p['note']})" if p["note"] else "")
        out.append("| " + " | ".join([
            key, _cell(asks), ", ".join(p["parents"] + p["leads"]) or "the question", _cell(did.get("model")),
            when(did.get("began")), str(did.get("minutes", "")), str(did.get("steps", "")),
            f"{did['new_tokens']:,}" if "new_tokens" in did else "",
            state_words(p) + (f" ({_cell(p['cut'])})" if p["cut"] else ""), brought.strip()]) + " |")
    if tree["leads"]:
        out += ["", "| Lead | From | New question | What became of it | Why |", "|---|---|---|---|---|"]
        for key, x in tree["leads"].items():
            became = {None: "**open**", "path": f"path {x['path']}", "joined": f"joined path {x['path']}", "dropped": "dropped"}[x["became"]]
            out.append(f"| {key} | {x['path_from']} | {_cell(x['question'])} | {became} | {_cell(x['why'])} |")
    return "\n".join(out) + "\n"


def _need(text: str | None, what: str) -> str:
    if not (text or "").strip():
        raise Refused(f"say {what}")
    return " ".join(text.split())


def _known(tree: dict, kind: str, keys: list[str]) -> list[str]:
    missing = [k for k in keys if k not in tree[kind]]
    if missing:
        raise Refused(f"no {'path' if kind == 'paths' else 'lead'} {', '.join(missing)} in this research")
    return keys


def _write(target: Path, text: str) -> None:
    tmp = target.with_name(f".{target.name}.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(target)


def say(folder: Path | str, do: str, root: Path | None = None, now: float | None = None, **x) -> dict:
    """Add one line to the research in `folder` and write tree.md again. Returns the line. Raises Refused, and then
    nothing was written. One caller at a time, because helpers and sessions may write to the same tree."""
    folder, now = Path(folder), now if now is not None else time.time()
    if do == "new":
        folder.mkdir(parents=True, exist_ok=True)
    elif not (folder / LOG).exists():
        raise Refused(f"{folder} holds no research, start one with new")
    tree_md = folder / TREE
    with open(folder / ".research.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if tree_md.exists() and not tree_md.read_text(encoding="utf-8").startswith(MARK):
            raise Refused(f"{tree_md} was written by somebody else, use another folder")
        if do == "new":
            if (folder / LOG).exists():
                raise Refused(f"{folder} holds a research already")
            lines = []
        else:
            lines = _lines(folder)
        helpers = _Helpers(root, now)
        line = {"at": now, "do": do, **_checked(folder, do, fold(lines), x, helpers)}
        with open(folder / LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
        _write(tree_md, words(_measured(fold([*lines, line]), helpers)))
    return line


def _checked(folder: Path, do: str, tree: dict, x: dict, helpers: _Helpers) -> dict:
    """The fields of one line, or Refused."""
    if do == "new":
        layers = x.get("layers")
        if layers is not None and layers < 1:
            raise Refused("a research has at least one layer")
        return {"question": _need(x.get("question"), "the question"), "layers": layers,
                "decides": _need(x.get("decides"), "what depends on the answer")}
    if do in ("drop", "join"):
        lead = _known(tree, "leads", [x["lead"]])[0]
        if tree["leads"][lead]["became"]:
            raise Refused(f"it is decided already what became of lead {lead}")
        out = {"lead": lead, "why": _need(x.get("why"), "why")}
        return out | ({"id": _known(tree, "paths", [x["id"]])[0]} if do == "join" else {})
    key = x["id"]
    if do == "path":
        if not ID.fullmatch(key):
            raise Refused(f"{key!r} is no name for a path, use letters, digits and dashes")
        if key.lower() in {k.lower() for k in tree["paths"]}:
            raise Refused(f"path {key} is there already")
        leads = _known(tree, "leads", list(x.get("leads") or []))
        taken = [k for k in leads if tree["leads"][k]["became"]]
        if taken:
            raise Refused(f"it is decided already what became of lead {', '.join(taken)}")
        # a path that takes up a lead also comes from the path that brought it
        parents = _known(tree, "paths", list(x.get("parents") or [])) + [tree["leads"][k]["path_from"] for k in leads]
        return {"id": key, "question": _need(x.get("question"), "the question of the path"),
                "view": " ".join((x.get("view") or "").split()) or None, "parents": list(dict.fromkeys(parents)), "leads": leads}
    path = tree["paths"][_known(tree, "paths", [key])[0]]
    if do == "helper":
        if not AGENT.fullmatch(x["agent"]):
            raise Refused(f"{x['agent']!r} is not the id of a helper")
        owner = next((k for k, p in tree["paths"].items() if x["agent"] in p["helpers"]), None)
        if owner:
            raise Refused(f"this helper has path {owner} already")
        # with every other helper that the table needs, so that one walk finds them all
        helpers.look_for({a: rel for p in tree["paths"].values() if not p["measured"] for a, rel in p["helpers"].items()}
                         | {x["agent"]: None})
        return {"id": key, "agent": x["agent"], "file": helpers.rel(x["agent"])}
    if do == "lead":
        return {"id": key, "lead": f"L{len(tree['leads']) + 1}", "question": _need(x.get("question"), "the new question")}
    if do in ("cut", "back"):
        if (path["cut"] is not None) == (do == "cut"):
            raise Refused(f"path {key} is {'cut already' if do == 'cut' else 'not cut'}")
        return {"id": key, "why": _need(x.get("why"), "why")}
    if do == "end":
        said = _need(x.get("said"), "in one sentence what it brought")
        path["measured"] = None          # a path that ended before is measured again
        _measured(tree, helpers)
        did = path["did"]
        if did["state"] != "finished":
            raise Refused(f"path {key} has no finished answer, its state is {did['state']}")
        answer = helpers.did(list(path["helpers"])[-1])["answer"]
        if not answer:
            raise Refused(f"the helper of path {key} ended without a text")
        (folder / NOTES).mkdir(exist_ok=True)
        _write(folder / NOTES / f"{key}.md", f"# {path['question']}\n\n{answer}\n")
        return {"id": key, "said": said, "note": f"{NOTES}/{key}.md", "measured": did}
    raise Refused(f"{do} is no command")


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="claude-ops research", description="Keep a research that many helpers do as a tree, in plain files.")
    sub = ap.add_subparsers(dest="do", required=True)

    def command(name: str, said: str, *args: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=said, description=said)
        for a in ("folder", *args):
            p.add_argument(a)
        return p

    def names(text: str) -> list[str]:
        return [t.strip() for t in text.split(",") if t.strip()]

    p = command("new", "start a research in a folder", "question")
    p.add_argument("--decides", required=True, help="what depends on the answer")
    p.add_argument("--layers", type=int, help="how many layers are planned")
    p = command("path", "add a path, which is one question for one helper", "id", "question")
    p.add_argument("--view", help="the point of view, for example Doubter")
    p.add_argument("--parents", type=names, default=[], help="paths it builds on, separated by commas")
    p.add_argument("--leads", type=names, default=[], help="leads it takes up, separated by commas")
    command("helper", "say which helper has the path, by the id the Agent tool gave", "id", "agent")
    command("end", "save the helper's answer as the note, with its figures", "id", "said")
    command("lead", "write down a new question that a path brought", "id", "question")
    command("drop", "drop a lead", "lead", "why")
    command("join", "give a lead to a path that is there already", "lead", "id", "why")
    command("cut", "end a path that leads nowhere (it does not stop its helper)", "id", "why")
    command("back", "take up a path again that was cut", "id", "why")
    command("show", "print the tree as it is now").add_argument("--json", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = vars(_parser().parse_args(argv))
    folder, do, as_json = Path(args.pop("folder")).expanduser(), args.pop("do"), args.pop("json", False)
    try:
        if do == "show":
            tree = read(folder)
            print(json.dumps(tree, ensure_ascii=False, indent=1) if as_json else words(tree), end="\n" if as_json else "")
            return 0
        line = say(folder, do, **args)
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    print({"new": f"started in {folder}", "lead": f"lead {line.get('lead')}", "end": f"saved {folder / str(line.get('note'))}",
           "cut": f"cut path {line.get('id')}. Its helper goes on until you stop it"}.get(do, "written"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
