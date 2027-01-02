"""pick_worker: which model does this job, chosen by a program from what each one got right lately.

A cheap model can do many small jobs, and a check such as a test says whether it did. So a job goes to the worker that costs least
on average, and to the next one when the check fails. No model decides in here. Every result changes the next choice.

    from claude_ops import pick_worker as pw
    card = {"id": "job-1", "kind": "small-code", "what": "round half up in total()", "where": ["shop"], "writes": ["shop/total.py"],
            "done_when": "a total of 0.5 is 1", "not_allowed": ["a change of the test"], "from": "4f1c2d9e",
            "check": {"name": "pytest", "args": ["tests/test_total.py"]}, "tests": ["tests/test_total.py"], "waits": False}
    pw.before(card, config, results, folder)      # the check must fail now, or it proves nothing
    choice = pw.choose(card, config, results)     # choice.worker, .model, .effort, .why
    ...                                           # start that worker in the folder, however you do that
    pw.after(card, config, results, folder, worker=choice.worker, price=0.36)     # runs the check and keeps the result
    pw.choose(card, config, results)              # done, or the next worker after a failed check

    claude-ops pick-worker choose CARD.json       # the same from a shell

THE CONFIG is one JSON object:

- `workers`: name -> {"model", "effort", "price" (one job, any unit, the same for all), "most_tokens", "needs", "never": what it
  never gets, of "code" and "waited"}
- `checks`: name -> {"run": the command, where "{*}" stands for the arguments of the card and "{0}" for the first, "arg": a pattern
  that each argument has to match whole, "red": the exit codes of a failed test (1), "no_answer": the codes that say nothing about
  the work, such as a tool that refused to run, "seconds": how long it may take (600)}. A card only names a check. It can not bring
  a command of its own.
- `kinds`: name -> {"cheap": the workers that may try, "last": the worker for everything else, "tries": how many cheap tries one
  job gets (1), "again": how many of them the same worker may have (1), "code", "needs", "prices", "trial", "proof", "test_first", "read"}
  - `prices`: worker -> what one job of this kind costs, until its own results say it better
  - `code`: a job that writes program files. A card of another kind that writes one of `code_files` goes to the last worker
  - `trial`: worker -> {"right", "of", "price"}, what a trial found before the first real job. It counts for less with each result.
  - `proof`: the share that must be right, in the trial and in the last ten jobs, before a cheap worker may do this kind (0.5)
  - `test_first`: the check has to fail before the job begins, and the test files may not change
  - `read`: "every", or {"first": 20, "then_one_in": 10}: which right results somebody still reads
- `last`: the strongest worker, for a job whose files are on the list `stays`: {"files", "written"
  (files that a cheap worker may read and not change), "name_words", "words", "first": who tries such a job once before `last`}.
  A folder that a card writes stays too when such a file, or a code file in a job that is not code, could lie in it. `after` asks the
  same lists about the files that were really changed
- `unclear`: who gets a card without a known kind or check, or with something missing. Whoever wrote it knows why (else `last`)
- `waited`: {"right": 8, "of": 10}, what a worker needs in real jobs before it may do one that somebody waits for
- `caches`: patterns of hidden files that may change, in place of the default, `CACHES`. Name only what no check can read. With []
  nothing may change, which suits a worker that starts no program
- `newer` (0.9): what a result is worth once the next one is there. `again_every` (10): a worker that was left out gets one job again

`needs` names conditions such as "helpers-are-checked". The caller says which hold (`held`), and one nobody spoke of does not hold.
Whatever is unknown, missing or wrong in a card never sends the job to a cheap worker.

HIDDEN FILES. A file that git ignores, such as .env, shows in no diff, and a check can read it all the same. So can one in a
repository inside the folder, in a submodule, or one that the index is told to leave alone. `before` keeps a digest of every file that
git does not list, and `after` calls a try wrong when one is new, changed or gone. The digest covers the size, times and number on
the disk. The content is never opened, so no secret and no digest of one reaches the results. Above `MANY` files the largest folders
are kept as one digest each. The list is taken after the check ran once. A check that writes other hidden files each time needs a
fresh copy, and a new `before`, for each try.
A try is also wrong when .git is not as `before` saw it: its hooks, its info folder, or a setting that holds there. Such a setting can
name a program that git starts, so this is looked at first, and git runs here without hooks and without a file watcher.
The folder has to be the top of its checkout, and `after` has to run in the folder that `before` saw. Otherwise nothing is known about
these files, and `after` raises an error and keeps no result. A second `before` for a job does not take a changed folder for a new start.
Nothing of this refuses the last worker of the kind or of the config.

CACHES. Python runs a planted .pyc whose header fits its source, and pytest, mypy and ruff believe what their caches say. So the check
runs with an environment that sends all four to an empty temporary folder, and a cache in the folder may change because nobody reads
it. Nothing in the folder is deleted.

NOT COVERED, so look at it yourself:

- A check that drops its environment, such as python -I or env -i, reads the caches of the folder again. Set `caches` to [] for it.
- A worker's own code can open a cache in the folder by its name, and it can do anything while the check runs it.
- A job of a kind without `test_first` whose card names no `from`. Nobody can see what was changed there, so only its check counts.
- A folder named like a file. `choose` takes shop.d in `writes` for a file, so a guarded file in such a folder does not keep the job
  from a cheap worker. `after` still finds the guarded file when it was changed, if the start of the job is known.
- What lies outside the folder, also behind a link, and the settings of a submodule. The hooks and the info folder of a linked
  worktree lie outside too.
- A forged index or object in .git, and what an earlier job left in a folder that is used again.

THE CHOICE. For each order of cheap workers it adds the price of the first, the price of the second times how often the first is
wrong, and so on to the last worker, and takes the lowest sum. How likely a worker is right comes from `expected`, and `learn`
puts another rule in its place. So a try that costs more than it saves is left out. It takes the
workers' failures as independent, which they are not quite: a job that one model cannot do is often hard for the next as well.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import fnmatch
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

#: hidden files that may change, because `_elsewhere` keeps every tool from reading them
CACHES = ("__pycache__/*.pyc", ".pytest_cache/*", ".mypy_cache/*", ".ruff_cache/*")
#: how many hidden files are kept one by one
MANY = 200
#: how many jobs of a trial count beside the real results, at most
TRIAL_WEIGHS = 10
FIELDS = {"id", "kind", "what", "where", "writes", "from", "done_when", "not_allowed", "check", "tests", "waits", "tokens"}


class BadConfig(ValueError):
    """The config names a worker or a number that cannot be."""


@dataclass
class Choice:
    """`worker` is None when the job is `done`, or when nobody is left and it goes back to whoever gave it."""
    worker: "str | None"
    why: str
    model: "str | None" = None
    effort: "str | None" = None
    then: list[str] = field(default_factory=list)      # who comes after a failed check, in order
    left_out: dict[str, str] = field(default_factory=dict)
    split: bool = False                                # the card is too large for a cheap worker: cut it into smaller jobs
    done: bool = False


# ---- the results, one JSON line each ----

@contextlib.contextmanager
def _changing(file: Path):
    file.parent.mkdir(parents=True, exist_ok=True)
    with open(file, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield f


def _add(file: "Path | str", line: dict) -> dict:
    line = {"at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), **line}
    with _changing(Path(file)) as f:
        f.write(json.dumps(line) + "\n")
    return line


def load(file: "Path | str") -> list[dict]:
    """Every line kept so far. A line that is no JSON raises, because a lost result would change the choices without a word."""
    file = Path(file)
    return [json.loads(x) for x in file.read_text().splitlines() if x.strip()] if file.exists() else []


def results(lines: list[dict]) -> list[dict]:
    """The finished tries, oldest first. One that a reader found wrong counts as wrong, whatever its check said."""
    out = []
    for x in lines:
        if x.get("event") == "result":
            out.append(dict(x))
        elif x.get("event") == "read":
            for r in reversed(out):
                if r["id"] == x["id"] and r["worker"] == x["worker"]:
                    r["read_by"], r["right"] = x["by"], r["right"] and x["right"]
                    break
    return out


def record(file, card: dict, *, worker: str, right: bool, price: float, seconds: "float | None" = None, why: str = "") -> dict:
    """Keep the result of one try whose check ran somewhere else. `after` runs the check itself."""
    if not isinstance(right, bool) or isinstance(price, bool) or not isinstance(price, (int, float)) or not 0 <= price < 1e9:
        raise ValueError("a result needs right as true or false and a price of 0 or more")
    return _add(file, {"event": "result", "id": card["id"], "kind": card["kind"], "worker": worker, "right": right,
                       "price": price, "seconds": seconds, "why": why})


def read(file, id: str, worker: str, *, right: bool, by: str) -> dict:
    """Somebody read a result. A wrong one counts as a failed try, and the job goes on to the next worker."""
    if not any(r["id"] == id and r["worker"] == worker for r in results(load(file))):
        raise ValueError(f"no result of {worker} for {id} is kept")
    return _add(file, {"event": "read", "id": id, "worker": worker, "right": right, "by": by})


# ---- what is known about a worker ----

def _of(rows, kind, worker):
    return [r for r in rows if r["kind"] == kind and r["worker"] == worker]


def _trial(config, kind, worker) -> dict:
    return config["kinds"][kind].get("trial", {}).get(worker) or {}


def lately(config: dict, rows: list[dict], kind: str, worker: str, n: int = 10) -> tuple[float, float]:
    """(how many were right, of how many) in the last `n` jobs, filled up from the trial when there were fewer."""
    live, t = _of(rows, kind, worker)[-n:], _trial(config, kind, worker)
    more = min(n - len(live), t.get("of", 0))
    return sum(r["right"] for r in live) + (more * t["right"] / t["of"] if more else 0), len(live) + more


def expected(config: dict, rows: list[dict], kind: str, worker: str) -> tuple[float, "float | None"]:
    """(how likely the next job is right, what it will cost). A newer result weighs more than an older one, and with nothing
    known at all a job is as likely right as wrong. The price is None when nobody ever named one."""
    keep, live, t = config.get("newer", 0.9), _of(rows, kind, worker), _trial(config, kind, worker)
    weights = [keep ** k for k in range(len(live))][::-1]
    trial = min(t.get("of", 0), TRIAL_WEIGHS) * keep ** len(live)
    right = 0.5 + sum(w * r["right"] for w, r in zip(weights, live)) + (trial * t["right"] / t["of"] if trial else 0)
    chance = right / (1 + sum(weights) + trial)
    first = t.get("price", config["kinds"][kind].get("prices", {}).get(worker, config["workers"][worker].get("price")))
    if first is None and not live:
        return chance, None
    base = 0 if first is None else max(trial, 1e-6 if live else 1)
    return chance, (sum(w * r["price"] for w, r in zip(weights, live)) + base * (first or 0)) / (sum(weights) + base)


# ---- the choice ----

def _check_config(config: dict) -> None:
    workers = config.get("workers") or {}
    named = [("last", config.get("last")), ("unclear", config.get("unclear", config.get("last")))]
    if "first" in (config.get("stays") or {}):
        named.append(("stays.first", config["stays"]["first"]))
    for k, spec in (config.get("kinds") or {}).items():
        named += [(f"{k}.last", spec.get("last", config.get("last")))] + [(f"{k}.cheap", w) for w in spec.get("cheap", [])]
        named += [(f"{k}.{f}", w) for f in ("trial", "prices") for w in spec.get(f, {})]
        for w, t in spec.get("trial", {}).items():
            if not 0 <= t.get("right", -1) <= t.get("of", 0) or not t.get("of"):
                raise BadConfig(f"{k}.trial.{w} needs right and of, with right not above of")
    for where, w in named:
        if w not in workers:
            raise BadConfig(f"{where} names {w!r}, which is not among the workers")


def one_form(path: str) -> str:
    """Pure. The one way to write a path, for every comparison in here: no "./", no doubled and no last slash, and no difference
    between large and small letters, because on many disks Pay/rates.txt and pay/rates.txt are one file. The folder itself is ""."""
    path = unicodedata.normalize("NFC", unicodedata.normalize("NFC", path.strip()).casefold())
    return ("/" if path.startswith("/") else "") + "/".join(x for x in path.split("/") if x not in ("", "."))


def is_pattern(path: str) -> bool:
    """Pure. Whether this stands for several files and names none."""
    return any(c in path for c in "*?[{")


def leaves(path: str) -> bool:
    """Pure. Whether this path can lead out of its folder."""
    return ".." in one_form(path).split("/") or one_form(path).startswith(("/", "~"))


def match(path: str, globs) -> "str | None":
    """Pure. The first of `globs` that this path is one of, however either is written. pay and pay/ are both one of pay/*."""
    form = one_form(path)
    return next((g for g in globs if any(fnmatch.fnmatchcase(x, one_form(g)) for x in (form, form + "/"))), None)


def _may_hold(path: str, globs) -> "str | None":
    """The first of `globs` that a file under `path` could be one of, when `path` is a folder. A last name with an ending, such as
    total.py, counts as a file unless a glob names it as a folder. Any other name could be a folder, so it is taken for one."""
    form = one_form(path)
    under = form + "/" if form else ""
    folder = not form or path.strip().endswith("/") or not re.search(r"[^/]\.[^/.]*[a-z][^/.]*$", form)
    for g in globs:
        start = re.split(r"[*?[]", one_form(g))[0]
        if start.startswith(under) or folder and under.startswith(start):
            return g
    return None


def _touches(path: str, spec: dict) -> "str | None":
    if glob := match(path, spec.get("files", [])):
        return f"{path} is one of {glob}"
    said = re.sub(r"([a-z])([A-Z])", r"\1 \2", path).lower() + " " + one_form(path)
    words = set(re.findall(r"[a-z]+", said)) & set(spec.get("name_words", []))
    return f"the name {path} says {', '.join(sorted(words))}" if words else None


def _not_to_write(path: str, config: dict, kind: str) -> "str | None":
    """Why only the last worker may change this file in a job of this kind, or None. The choice asks it about what the card names,
    and `after` about what was really changed."""
    spec = config.get("stays") or {}
    if hit := _touches(path, {**spec, "files": [*spec.get("files", []), *spec.get("written", [])]}):
        return hit
    if not config["kinds"][kind].get("code") and match(path, config.get("code_files", [])):
        return f"it writes {path}, which is code, and the card says {kind}"
    return None


def _folder_to_write(path: str, config: dict, kind: str) -> "str | None":
    """Why only the last worker may write in this folder, or None: a file that stays could lie in it."""
    spec = config.get("stays") or {}
    globs = [*spec.get("files", []), *spec.get("written", []), *([] if config["kinds"][kind].get("code") else config.get("code_files", []))]
    if glob := _may_hold(path, globs):
        return f"{path} can be a folder with a file that is one of {glob}"
    if spec.get("name_words") and _may_hold(path, ["*"]):
        return f"{path} can be a folder with a file whose name says one of the words that stay"
    return None


def command(card: dict, config: dict) -> "list[str] | None":
    """The command of the check that the card names, or None when the config has no such check or an argument does not fit it."""
    check = card.get("check")
    if not isinstance(check, dict) or set(check) - {"name", "args"} or not isinstance(check.get("args", []), list):
        return None
    spec, args = (config.get("checks") or {}).get(check.get("name")), check.get("args", [])
    if not spec or not all(isinstance(x, str) and re.fullmatch(spec.get("arg", r"[\w./-]+"), x) and not x.startswith("-") for x in args):
        return None
    out, used = [], set()
    for part in spec["run"]:
        if part == "{*}":
            out, used = out + args, set(range(len(args)))
        elif m := re.fullmatch(r"\{(\d+)\}", part):
            if int(m[1]) >= len(args):
                return None
            out.append(args[int(m[1])])
            used.add(int(m[1]))
        else:
            out.append(part)
    return out if len(used) == len(args) else None


def unclear(card: dict, config: dict) -> "str | None":
    """What this card leaves out or says strangely, or None. Only whoever wrote it can put that right."""
    if strange := sorted(set(card) - FIELDS):
        return f"the card has a field nobody knows: {', '.join(strange)}"
    if card.get("kind") not in (config.get("kinds") or {}):
        return f"nobody knows the kind {card.get('kind')!r}"
    spec = config["kinds"][card["kind"]]
    for f in ("what", "done_when", *(("from",) if spec.get("test_first") else ())):
        if not isinstance(card.get(f), str) or not card[f].strip():
            return f"the card does not say {f}"
    full = ("where", "not_allowed", *(("writes", "tests") if spec.get("test_first") else ()))
    for f in ("where", "writes", "not_allowed", "tests"):
        v = card.get(f, [] if f == "tests" else None)
        if not isinstance(v, list) or (f in full and not v) or not all(isinstance(x, str) and x.strip() for x in v):
            return f"the card does not say {f}, as a list of words"
    if several := [p for p in card["writes"] if is_pattern(p)]:
        return f"the card writes {several[0]}, which is a pattern and names no file"
    if command(card, config) is None:
        return "the card names no check that this program knows"
    return None


def stays(card: dict, config: dict) -> "str | None":
    """Why this job is only for the last worker, or None. It goes by the files and not by the word of whoever wrote the card."""
    spec = config.get("stays") or {}
    for p in [*card["where"], *card["writes"], *card.get("tests", [])]:
        if ".." in one_form(p).split("/") or p in card["writes"] and leaves(p):
            return f"{p} leaves its folder"
        if hit := _touches(p, spec):
            return hit
    for p in card["writes"]:
        if hit := _not_to_write(p, config, card["kind"]) or _folder_to_write(p, config, card["kind"]):
            return hit
    for pattern in spec.get("words", []):
        if hit := re.search(pattern, f"{card['what']}\n{card['done_when']}", re.I):
            return f"the job speaks of {hit[0]!r}"
    return None


def _may(card, config, rows, held, kind, worker) -> "str | None":
    """Why this worker may not try this job, or None."""
    spec, w = config["kinds"][kind], config["workers"][worker]
    waited = card.get("waits") is not False
    for what, so in (("code", spec.get("code")), ("waited", waited)):
        if so and what in w.get("never", []):
            return f"it never gets {'code' if what == 'code' else 'a job that somebody waits for'}"
    for need in [*spec.get("needs", []), *w.get("needs", [])]:
        ok, why = held.get(need, (False, "nobody said whether it holds"))
        if ok is not True:
            return f"{need}: {why or 'it does not hold'}"
    if w.get("most_tokens"):
        if not isinstance(card.get("tokens"), int):
            return "the card does not say how long it is"
        if card["tokens"] > w["most_tokens"]:
            return f"the card has {card['tokens']} tokens and it takes {w['most_tokens']}"
    if (share := spec.get("proof")) is not None:
        t = _trial(config, kind, worker)
        if not t:
            return "no trial has shown that it can do this kind"
        if t["right"] < share * t["of"]:
            return f"only {t['right']} of {t['of']} were right in the trial"
        right, of = lately(config, rows, kind, worker)
        if right < share * of:
            return f"only {right:.3g} of its last {of:g} were right"
    if waited:
        need = config.get("waited", {"right": 8, "of": 10})
        live = [r["right"] for r in _of(rows, kind, worker)[-need["of"]:]]
        if len(live) < need["of"] or sum(live) < need["right"]:
            return f"somebody waits, and {sum(live)} of its last {len(live)} real jobs were right"
    return None


def cheapest(chances: dict[str, tuple[float, float]], last_price: float, tries: int) -> tuple[tuple[str, ...], float]:
    """The order of at most `tries` cheap workers, before the last one, that costs least on average, and that cost."""
    best, least = (), last_price
    for n in range(1, min(tries, len(chances)) + 1):
        for order in itertools.permutations(chances, n):
            total, reached = 0.0, 1.0
            for w in order:
                total, reached = total + reached * chances[w][1], reached * (1 - chances[w][0])
            if (total := total + reached * last_price) < least - 1e-12:
                best, least = order, total
    return best, least


def choose(card: dict, config: dict, file: "Path | str", *, held: "dict[str, tuple[bool, str]] | None" = None,
           learn=None) -> Choice:
    """Who does this job now. Ask again after each result: it reads from the kept results who has tried it already.
    `learn(config, results, kind, worker)` answers (chance to be right, price) in place of `expected`."""
    learn = learn or expected
    _check_config(config)
    if not isinstance(card.get("id"), str) or not card["id"].strip():
        raise ValueError("the card has no id, so its results could not be found again")
    lines = load(file)
    rows, kind = results(lines), card.get("kind")
    spec = (config.get("kinds") or {}).get(kind) or {}
    last = spec.get("last", config["last"])

    def to(worker, why, **more) -> Choice:
        w = config["workers"][worker]
        return Choice(worker, why, w.get("model"), w.get("effort"), **more)

    mine = [r for r in rows if r["id"] == card["id"]]
    if mine and mine[-1]["right"]:
        return Choice(None, f"{mine[-1]['worker']} has done it", done=True)
    failed = [r["worker"] for r in mine]
    problem = unclear(card, config)
    if not problem and (why := stays(card, config)):
        # each of the two gets one try, whatever the kind says, and a failure of the last one ends it
        order = list(dict.fromkeys([(config.get("stays") or {}).get("first", config["last"]), config["last"]]))
        if config["last"] not in failed:
            order = [w for w in order if w not in failed]
            return to(order[0], why, then=order[1:])
        last = config["last"]
    if last in failed:
        return Choice(None, f"{last} could not do it either, so it goes back to whoever gave it")
    if problem:
        return to(config.get("unclear", config["last"]), problem)
    if spec.get("test_first") and not _proved(lines, card, config):
        return to(last, "nobody has seen its check fail before the start, so the check proves nothing yet")
    tries = spec.get("tries", 1) - len(failed)
    if tries <= 0:
        return to(last, f"{' and '.join(dict.fromkeys(failed))} failed its check")

    left, chances = {}, {}
    last_price = learn(config, rows, kind, last)[1]
    for w in spec.get("cheap", []):
        if w == last:
            continue
        times = failed.count(w)
        why = (_may(card, config, rows, held or {}, kind, w) if times < spec.get("again", 1) else
               "it failed this job already" if times == 1 else f"it failed this job {times} times")
        chance, price = learn(config, rows, kind, w)
        if why is None and price is None:
            why = "nobody knows what it costs"
        if why:
            left[w] = why
        else:
            chances[w] = (chance, price)
    if last_price is None:
        return to(last, f"nobody knows what {last} costs, so nothing can be compared", left_out=left)
    order, cost = cheapest(chances, last_price, tries)
    for w in chances:
        if w not in order:
            left[w] = f"a try would cost more than it saves ({chances[w][0]:.0%} right at {chances[w][1]:.3g})"

    # one that was left out for its numbers comes back for one job in ten, or no result could ever bring it back
    if not spec.get("code") and spec.get("proof") is None and card.get("waits") is False and not failed:
        every, back = config.get("again_every", 10), None
        jobs = [r["worker"] for r in rows if r["kind"] == kind]
        for w in chances:
            away = len(jobs) if w not in jobs else jobs[::-1].index(w)
            if w not in order and chances[w][1] < last_price and away >= every and away > (back[1] if back else 0):
                back = (w, away)
        if back:
            left.pop(back[0])
            rest = [w for w in order][:tries - 1]
            return to(back[0], f"its turn again after {back[1]} jobs without it", then=[*rest, last], left_out=left)
    if order:
        w = order[0]
        live, t = len(_of(rows, kind, w)), _trial(config, kind, w)
        known = f"{live} real jobs" + (f" and the trial, {t['right']} of {t['of']}" if t and live < 10 else "")
        return to(w, f"cheapest on average, {cost:.3g} against {last_price:.3g} for {last} alone. It should be right in "
                     f"{chances[w][0]:.0%}, from {known}",
                  then=[*order[1:], last], left_out=left)
    large = [w for w, why in left.items() if why.startswith("the card has ")]
    return to(last, "no cheaper worker may do it or pays", left_out=left, split=bool(large))


def keep_choice(file: "Path | str", card: dict, choice: Choice) -> dict:
    """Write down who was chosen and why, so that somebody can see later how the choices change."""
    return _add(file, {"event": "choice", "id": card["id"], "kind": card.get("kind"), "worker": choice.worker, "why": choice.why,
                       "then": choice.then, "left_out": choice.left_out})


def to_read(config: dict, file: "Path | str") -> list[dict]:
    """The right results that somebody still has to read, oldest first: every one of a kind that asks for it, else the first of
    each worker and then one in some, drawn from the job's id so that the draw cannot be moved."""
    out, seen = [], {}
    for r in results(load(file)):
        spec = (config.get("kinds") or {}).get(r["kind"]) or {}
        rule, key = spec.get("read", {"first": 20, "then_one_in": 10}), (r["kind"], r["worker"])
        if not r["right"] or r["worker"] not in spec.get("cheap", []):
            continue
        n = seen[key] = seen.get(key, 0) + 1
        drawn = rule == "every" or n <= rule["first"] or int(hashlib.sha256(r["id"].encode()).hexdigest(), 16) % rule["then_one_in"] == 0
        if drawn and "read_by" not in r:
            out.append(r)
    return out


# ---- the check, before and after ----

def _elsewhere(env: "dict | None", place: str) -> dict:
    """The environment for a check, in which Python, pytest, mypy and ruff keep their caches in `place` and read none in the folder."""
    env = dict(os.environ if env is None else env)
    options = [env.get("PYTEST_ADDOPTS", ""), "-o", shlex.quote(f"cache_dir={place}/pytest")]
    return {**env, "PYTHONPYCACHEPREFIX": f"{place}/python", "MYPY_CACHE_DIR": f"{place}/mypy", "RUFF_CACHE_DIR": f"{place}/ruff",
            "PYTEST_ADDOPTS": " ".join(x for x in options if x)}


def _run(argv: list[str], folder: Path, seconds: float, env: "dict | None") -> "int | None":
    """The check's exit code, or None when it did not end in time. It starts with empty caches in a temporary folder."""
    place = tempfile.mkdtemp(prefix="pick-worker-")
    try:
        return _wait(argv, folder, seconds, _elsewhere(env, place))
    finally:
        shutil.rmtree(place, ignore_errors=True)


def _wait(argv: list[str], folder: Path, seconds: float, env: dict) -> "int | None":
    """The exit code, or None when it did not end in time. It and what it started are ended then."""
    p = subprocess.Popen(argv, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        return p.wait(seconds)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        return None


def _git(folder: Path, *args: str) -> str:
    """What git says. It starts no hook and no file watcher, and it writes nothing."""
    safe = ("core.fsmonitor=false", "core.untrackedCache=false", f"core.hooksPath={os.devnull}")
    return subprocess.run(["git", "-C", str(folder), *(x for c in safe for x in ("-c", c)), *args], check=True, capture_output=True,
                          text=True, errors="surrogateescape",
                          env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1"}).stdout


def _not_the_top(folder: Path) -> str:
    """Why this folder is not the top of its checkout, or "". git names its files from the top, so below it every path would be wrong."""
    top = _git(folder, "rev-parse", "--show-toplevel").rstrip("\n")
    return "" if os.path.realpath(top) == os.path.realpath(folder) else "the folder is not the top of its checkout"


def _hashes(folder: Path, paths: list[str]) -> dict[str, "str | None"]:
    return {p: hashlib.sha256((folder / p).read_bytes()).hexdigest() if (folder / p).is_file() else None for p in paths}


def _proved(lines: list[dict], card: dict, config: dict) -> "dict | None":
    """The newest look before the start, when it saw the check fail for this very check."""
    x = next((x for x in reversed(lines) if x.get("event") == "before" and x["id"] == card["id"]), None)
    return x if x and x["red"] and x["check"] == command(card, config) and set(x["tests"]) == set(card.get("tests", [])) else None


def before(card: dict, config: dict, file: "Path | str", folder: "Path | str", *, seconds: "float | None" = None,
           env: "dict | None" = None) -> dict:
    """Run the check in the untouched folder. It has to fail with one of the codes in `red`, because a check that passes
    already, or that cannot even start, says nothing about the job. Do it again in every fresh copy. It also keeps what lies in the
    files that git does not show (`hidden`), for every kind of job, when the folder is clean and at the commit that the card names."""
    if strange := unclear(card, config):
        raise ValueError(strange)
    folder, argv, how = Path(folder), command(card, config), config["checks"][card["check"]["name"]]
    tests, why, commit, hidden = _hashes(folder, card.get("tests", [])), "", None, None
    try:
        commit = _git(folder, "rev-parse", "HEAD").strip()
        if len(start := card.get("from", "")) < 7 or not commit.startswith(start):
            unfit = f"the folder is at {commit[:12]} and the card starts from {start or 'nowhere'}"
        elif not (unfit := _not_the_top(folder)):
            if _changed(folder, commit):
                unfit = "the folder already has changes"
            elif (earlier := _looked(load(file), card, folder)) and _differs(earlier, _hidden(folder, config, list(earlier["folders"]))):
                unfit = "files that git does not show changed since the last look, so this needs a fresh copy"
    except (subprocess.CalledProcessError, OSError):
        unfit = "the folder is no git checkout, so nobody could see what a worker changes"
    if missing := [p for p, h in tests.items() if h is None]:
        why = f"no such test: {', '.join(missing)}"
    else:
        why = unfit if tests else "the card names no test"
    code = None
    if not why:
        try:
            code = _run(argv, folder, seconds or how.get("seconds", 600), env)
        except OSError as e:
            why = f"the check could not start ({type(e).__name__})"
        else:
            why = ("the check did not end in time" if code is None else "the check passes already" if code == 0 else
                   "" if code in how.get("red", [1]) else f"the check ended with {code}, which is no failed test")
    if not unfit:
        try:
            hidden = _hidden(folder, config)
        except (subprocess.CalledProcessError, OSError) as e:
            why = why or f"the files that git does not show could not be listed ({type(e).__name__})"
    return _add(file, {"event": "before", "id": card["id"], "kind": card["kind"], "red": not why, "why": why, "exit": code,
                       "commit": commit, "check": argv, "tests": tests, "hidden": hidden})


def _changed(folder: Path, commit: str) -> list[str]:
    names = _git(folder, "diff", "--name-only", "--no-renames", "-z", commit) + _git(folder, "ls-files", "-o", "--exclude-standard", "-z")
    return sorted({n for n in names.split("\0") if n})


def _is_cache(config: dict):
    """A function that says whether a path is one of `caches`, in any folder."""
    globs = config.get("caches", CACHES)
    if not isinstance(globs, (list, tuple)) or not all(isinstance(g, str) and re.search(r"\w", g) for g in globs):
        raise BadConfig("caches is a list of patterns, and each has to name something, because these files may change unseen")
    if not globs:
        return lambda path: False
    return re.compile("|".join(fnmatch.translate(x) for g in globs for x in (g, f"*/{g}"))).match


def _state(path: Path) -> str:
    """A digest that differs once the file was written, replaced or given other rights. The system sets the time of the last change
    (ctime) itself, so a worker cannot put it back. The content is not read."""
    try:
        s = path.lstat()
    except OSError as e:
        return f"unreadable, {type(e).__name__}"
    return hashlib.sha256(repr((s.st_mode, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)).encode()).hexdigest()[:32]


def _under(folder: Path, name: str):
    """Every file below this folder as a path from `folder`. A link counts as a file and is not followed. A folder that cannot be
    opened is named itself. The checkout's own .git folder is not among them."""
    try:
        with os.scandir(folder / name) as entries:
            found = sorted((e.name, e.is_dir(follow_symlinks=False)) for e in entries)
    except OSError:
        yield name
        return
    for n, is_folder in found:
        if is_folder and name + n != ".git":
            yield from _under(folder, f"{name}{n}/")
        elif not is_folder:
            yield name + n


def _which(folder: Path) -> str:
    """A digest that tells this folder from every copy of it."""
    s = folder.stat()
    return hashlib.sha256(repr((os.path.realpath(folder), s.st_dev, s.st_ino)).encode()).hexdigest()[:32]


def _git_state(folder: Path) -> str:
    """A digest of what in .git decides which programs git starts and which files it shows. The branches' own settings are left out,
    because other worktrees of a repository write them all the time. `git config` starts nothing that a setting names."""
    dot, names = folder / ".git", [".git"]
    if dot.is_dir() and not dot.is_symlink():
        names = [".git/config", ".git/config.worktree", ".git/commondir"]
        names += [p for d in ("info", "hooks") if (dot / d).is_dir() for p in _under(folder, f".git/{d}/") if p != ".git/info/refs"]
    said = [x for x in _git(folder, "config", "--list", "-z").split("\0") if not x.startswith("branch.")]
    return hashlib.sha256(repr(([(p, _state(folder / p)) for p in names], said)).encode(errors="surrogateescape")).hexdigest()[:32]


def _fold(files: list[str]) -> list[str]:
    """The folders to keep as one digest, so that at most about `MANY` entries are left. "" is the whole folder."""
    folds, left = [], files
    while len(left) + len(folds) > MANY:
        if len(folds) == 50:
            return [""]
        inside, at = left, ""
        while True:
            below: dict[str, list[str]] = {}
            for p in inside:
                if "/" in p[len(at):]:
                    below.setdefault(p[:p.index("/", len(at)) + 1], []).append(p)
            most = max(below, key=lambda d: len(below[d]), default=None)
            if most is None or at and len(below[most]) * 2 <= len(inside):
                break
            inside, at = below[most], most
        if not at:
            return [""]
        folds, left = [f for f in folds if not f.startswith(at)] + [at], [p for p in left if not p.startswith(at)]
    return folds


def _hidden(folder: Path, config: dict, folds: "list[str] | None" = None, others: "set[str] | frozenset[str]" = frozenset()) -> dict:
    """{"folder", "git", "files": {path: digest}, "folders": {path: digest}} of what stands in the folder and git does not list. `folds`
    names the folders that an earlier look kept as one, because two looks can only be compared when they are kept alike. The
    caches and `others` are left out."""
    is_cache, listed, found = _is_cache(config), set(), {}
    for line in _git(folder, "ls-files", "-z", "-v", "-c", "-o", "--exclude-standard").split("\0"):
        if line[:1] == "?" or line[:1].isupper() and line[0] != "S":       # git looks at no change of the others
            listed.add(line[2:])
    for p in _under(folder, ""):
        if p not in listed and p != ".git" and not is_cache(p) and one_form(p) not in others:
            found[p] = _state(folder / p)
    folds, files = _fold(list(found)) if folds is None else list(folds), {}
    kept: dict[str, list[str]] = {f: [] for f in folds}
    for p, state in found.items():
        home = next((f for f in folds if p.startswith(f)), None)
        if home is None:
            files[p] = state
        else:
            kept[home].append(f"{p}\0{state}")
    return {"folder": _which(folder), "git": _git_state(folder), "files": files,
            "folders": {f: hashlib.sha256(b"\0".join(os.fsencode(x) for x in v)).hexdigest()[:32] for f, v in kept.items()}}


def _differs(was: dict, now: dict, others: "set[str] | frozenset[str]" = frozenset()) -> list[str]:
    """The hidden files and folders that are not the same in two looks."""
    out = [".git"] if was["git"] != now["git"] else []
    for part in ("files", "folders"):
        out += [p or "the folder" for p in sorted({*was[part], *now[part]}) if was[part].get(p) != now[part].get(p) and one_form(p) not in others]
    return out


def _looked(lines: list[dict], card: dict, folder: Path) -> "dict | None":
    """The newest look at the hidden files of this job in this very folder."""
    which = _which(folder)
    return next((x["hidden"] for x in reversed(lines) if x.get("event") == "before" and x["id"] == card["id"]
                 and (x.get("hidden") or {}).get("folder") == which), None)


def _inside(path: str, where: list[str]) -> bool:
    form = one_form(path)
    return any(not is_pattern(w) and (one_form(w) in ("", form) or form.startswith(one_form(w) + "/")) for w in where)


def _start(was: "dict | None", card: dict) -> "str | None":
    """The commit the work began from: the one `before` saw, else the one the card names, else None."""
    if was or not card.get("from"):
        return was and was["commit"]
    if not isinstance(card["from"], str) or not re.fullmatch(r"[0-9a-f]{7,64}", card["from"]):
        raise ValueError("the card's from is no commit, so nobody can see what was changed")
    return card["from"]


def after(card: dict, config: dict, file: "Path | str", folder: "Path | str", *, worker: str, price: float,
          seconds: "float | None" = None, took: "float | None" = None, env: "dict | None" = None,
          caller_wrote: "list[str] | tuple[str, ...]" = ()) -> dict:
    """Run the check on what the worker left in the folder and keep the result. For a kind with `test_first`, a changed test or a
    change outside `writes` is wrong before the check even runs. So is, for every kind, a changed file that stays with the last
    worker, whatever the card says. That is seen in the folder when `before` ran there or the card names `from`.
    A file that git does not show and that is new, changed or gone since `before` makes the try of anyone but the last worker wrong.
    So does a change of what .git says.
    `caller_wrote` names files that whoever gave the job wrote there, which are no work of this worker. In a folder that
    `before` kept as one digest this holds for new files only."""
    folder, why, argv = Path(folder), "", command(card, config)
    if argv is None:
        raise ValueError("the card names no check that this program knows")
    how = config["checks"][card["check"]["name"]]
    spec, lines = config["kinds"][card["kind"]], load(file)
    first, was = spec.get("test_first"), _proved(lines, card, config)
    if first and not was:
        raise ValueError("nobody saw this check fail before the start (`before`), so it can prove nothing now")
    others, cheap, look = {one_form(p) for p in caller_wrote}, worker not in (config["last"], spec.get("last")), None
    if commit := _start(was, card):
        try:
            if cheap:
                if (look := _looked(lines, card, folder)) is None:
                    raise ValueError("nobody saw the files that git does not show in this folder before the start (`before`), so "
                                     "nothing is known about them")
                try:
                    same = _git_state(folder) == look["git"]
                except subprocess.CalledProcessError:          # `before` could read it
                    same = False
                if not same:                                   # git is not asked anything more
                    return record(file, card, worker=worker, right=False, price=price, seconds=took,
                                  why="it changed .git, which decides what git starts and what it shows")
            if why := _not_the_top(folder):
                raise ValueError(f"{why}, so nothing is known about the work")
            changed = [p for p in _changed(folder, commit) if one_form(p) not in others]
        except (subprocess.CalledProcessError, OSError) as e:
            raise ValueError(f"what was changed since {commit[:12]} could not be seen, so nothing is known about the work") from e
        # the last worker may change such a file, and the one that begins these jobs may in a job that stays
        begins = worker == (config.get("stays") or {}).get("first") and not unclear(card, config) and stays(card, config)
        if worker != config["last"] and not begins:
            hit = next(filter(None, (_not_to_write(p, config, card["kind"]) or
                                      (_folder_to_write(p, config, card["kind"]) if p.endswith("/") else None) for p in changed)), None)
            why = f"it changed a file that stays with {config['last']}: {hit}" if hit else ""
    if first:
        tests = [p for p, h in _hashes(folder, list(was["tests"])).items() if h != was["tests"][p]]
        outside = [p for p in changed if p not in was["tests"] and not _inside(p, card["writes"])]
        why = (f"it changed the test {', '.join(tests)}" if tests else why or
               (f"it changed files outside the card: {', '.join(outside[:5])}" if outside else ""))
    if not why and look:
        try:
            hidden = _differs(look, _hidden(folder, config, list(look["folders"]), others), others)
        except (subprocess.CalledProcessError, OSError) as e:
            raise ValueError("the files that git does not show could not be listed, so nothing is known about the work") from e
        why = f"it changed files that git does not show and the check can read: {', '.join(hidden[:5])}" if hidden else ""
    if not why:
        try:
            code = _run(argv, folder, seconds or how.get("seconds", 600), env)
        except OSError as e:
            raise ValueError(f"the check could not start ({type(e).__name__}), so nothing is known about the work") from e
        if code in how.get("no_answer", []):
            raise ValueError(f"the check ended with {code}, which says nothing about the work. Run it again")
        why = "the check did not end in time" if code is None else f"the check ended with {code}" if code else ""
    return record(file, card, worker=worker, right=not why, price=price, seconds=took, why=why)


def quotes(answer: "Path | str", places: "list[Path | str]", root: "Path | str" = ".") -> list[str]:
    """What is wrong with the quotes a worker gave as proof: a JSON list of {"file", "words"}. Each has to stand word for word in
    its file, and the file in one of `places`, so that an answer cannot prove itself. Whether they fit the question, no program sees."""
    root, bad = Path(root).resolve(), []
    try:
        given = json.loads((root / answer).read_text())
    except (OSError, ValueError) as e:
        return [f"{answer} could not be read ({type(e).__name__})"]
    if not isinstance(given, list) or not given:
        return [f"{answer} holds no list of quotes"]
    allowed, itself = [(root / p).resolve() for p in places], (root / answer).resolve()
    for q in given:
        name, words = (q.get("file"), q.get("words")) if isinstance(q, dict) else (None, None)
        if not isinstance(name, str) or not isinstance(words, str) or not words.split():
            bad.append("a quote names no file or no words")
            continue
        path = (root / name).resolve()
        if path == itself or not any(path == a or a in path.parents for a in allowed):
            bad.append(f"{name} is none of the named places")
            continue
        try:
            text = path.read_text(errors="replace")
        except OSError as e:
            bad.append(f"{name} could not be read ({type(e).__name__})")
            continue
        if " ".join(words.split()) not in " ".join(text.split()):
            bad.append(f"these words do not stand in {name}: {words[:80]}")
    return bad


# ---- for a person or a shell ----

def show(config: dict, file: "Path | str") -> str:
    """One line for each worker of each kind: how it did, what it costs and what it is expected to do next."""
    _check_config(config)
    rows, out = results(load(file)), []
    for kind, spec in config["kinds"].items():
        out.append(kind)
        for w in dict.fromkeys([*spec.get("cheap", []), spec.get("last", config["last"])]):
            (chance, price), live, t = expected(config, rows, kind, w), _of(rows, kind, w), _trial(config, kind, w)
            out.append(f"  {w:16} {sum(r['right'] for r in live)} of {len(live)} right"
                       + (f", trial {t['right']} of {t['of']}" if t else "")
                       + f", next {chance:.0%} at {'an unknown price' if price is None else format(price, '.3g')}")
    return "\n".join(out)


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops pick-worker", description=__doc__.split("\n")[0])
    ap.add_argument("do", choices=("choose", "before", "after", "read", "to-read", "show", "quotes"))
    ap.add_argument("card", nargs="?", help="the card's JSON file (- for a pipe), or the job's id for `read`, or the answer's file for `quotes`")
    ap.add_argument("places", nargs="*", help="for `quotes`: the files and folders a quote may come from")
    ap.add_argument("--config", default="~/.config/claude-ops/pick-worker.json")
    ap.add_argument("--results", default="~/.local/state/claude-ops/pick-worker.jsonl")
    ap.add_argument("--folder", default=".", help="the copy the worker works in")
    ap.add_argument("--worker")
    ap.add_argument("--price", type=float, help="what this try cost")
    ap.add_argument("--timeout", type=float, help="seconds the check may take, in place of the config's")
    ap.add_argument("--held", action="append", default=[], metavar="CONDITION", help="a condition that holds now, may be repeated")
    ap.add_argument("--right", action="store_true")
    ap.add_argument("--wrong", action="store_true")
    ap.add_argument("--by", help="who read the result")
    a = ap.parse_args(argv)
    if a.do == "quotes":
        if not a.card or not a.places:
            ap.error("quotes needs the answer's file and at least one place")
        bad = quotes(a.card, a.places)
        print("\n".join(bad) or "every quote stands where it says")
        return 1 if bad else 0
    config, file = json.loads(Path(a.config).expanduser().read_text()), Path(a.results).expanduser()
    if a.do not in ("show", "to-read") and not a.card:
        ap.error(f"{a.do} needs a card")
    if a.do in ("after", "read") and not a.worker:
        ap.error(f"{a.do} needs --worker")
    if a.do == "show":
        print(show(config, file))
        return 0
    if a.do == "to-read":
        print(json.dumps(to_read(config, file), indent=1))
        return 0
    if a.do == "read":
        if a.right == a.wrong or not a.by:
            ap.error("read needs --by and one of --right and --wrong")
        print(json.dumps(read(file, a.card, a.worker, right=a.right, by=a.by)))
        return 0
    card = json.loads(sys.stdin.read() if a.card == "-" else Path(a.card).read_text())
    if a.do == "choose":
        choice = choose(card, config, file, held={h: (True, "") for h in a.held})
        keep_choice(file, card, choice)
        print(json.dumps(asdict(choice), indent=1))
        return 0
    if a.do == "before":
        out = before(card, config, file, a.folder, seconds=a.timeout)
        print(json.dumps({k: v for k, v in out.items() if k != "hidden"}))
        return 0 if out["red"] else 1
    if a.price is None:
        ap.error("after needs --price")
    out = after(card, config, file, a.folder, worker=a.worker, price=a.price, seconds=a.timeout)
    print(json.dumps(out))
    return 0 if out["right"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
