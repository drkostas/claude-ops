"""npm_lock.py — repair an npm lock file against its open security alerts, by the smallest change.

    claude-ops npm-lock repair --repo owner/name                       # every npm lock file with an open alert
    claude-ops npm-lock repair web --repo owner/name --severity critical --dry-run

A security alert names a package, the versions that are affected and the first version that is not.
`npm audit fix` answers it by resolving a part of the tree again, so the lock file changes far beyond the
alerts. On the lock file of a mobile app with 72 open alerts it moved 82 packages, 56 of them without an
alert, and among those the app's framework and its native parts. `repair` moved 27 packages there, each one
named by an alert. (29 alerts stayed open with the first and 32 with the second, most of them because only a
new major version answers them.)

For each installed copy an alert covers, `repair` takes the first version that no alert covers, asks whether
every package that asks for that copy admits the version, writes that one entry from the registry's record of
it, and lets npm settle the rest (`npm install --package-lock-only --ignore-scripts`), which keeps every
locked version that still fits. When only a later version than its askers admit would answer every alert of a
copy, it takes the one they admit that answers the most. When package.json was changed by hand, npm settles
that first.

It ends with the alerts that stay open and why, each with the package that holds it back, the range that one
asks for and the chain up to the project, because raising that one is a decision (a new major version of a
test tool, for example).

Nothing is installed and no code of a package runs. The version is written with the registry's own
checksum, so a later `npm ci` refuses a file that differs. A version that brings an install script the
locked one did not have is refused.

Exit codes. 0 when no alert is left open, 1 when it was refused or could not be read, 2 for a usage error,
3 when an alert stays open.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import urllib.parse
from collections import deque
from pathlib import Path
from typing import Callable, Iterable, NamedTuple, Optional

from . import dependency_bump
from .union import parse_version

REGISTRY = "https://registry.npmjs.org/"
#: the lock files this reads. yarn's and pnpm's hold another format
LOCKS = ("package-lock.json", "npm-shrinkwrap.json")
#: where npm keeps its own record of what it installed
INSTALLED = "node_modules/.package-lock.json"
#: the maps of an entry that ask for other packages
ASKS = ("dependencies", "optionalDependencies", "peerDependencies")
#: the scripts npm runs when it installs a package
INSTALL_SCRIPTS = ("preinstall", "install", "postinstall")
#: what an entry in a lock file takes from the registry's record of a version
FROM_RECORD = ("dependencies", "optionalDependencies", "peerDependencies", "peerDependenciesMeta",
               "bin", "engines", "os", "cpu", "libc", "funding")
#: what says where an entry sits in the tree, which a new version of it does not change
FROM_TREE = ("name", "dev", "optional", "devOptional", "peer")


class Refused(Exception):
    """The lock file cannot be read or changed safely. The text says why."""


# ---------------------------------------------------------------------------------- versions
_PART = re.compile(r"(\^|~>?|>=|<=|>|<|=)?\s*[vV]?(\d+|[xX*])(?:\.(\d+|[xX*]))?(?:\.(\d+|[xX*]))?"
                   r"(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?")
_HYPHEN = re.compile(r"(\S+)\s+-\s+(\S+)")
#: sorts before every pre-release of its version, so `< 2.0.0` written with it leaves out 2.0.0-beta
_FLOOR = ()


def _bounds(op: str, text: str) -> Optional[tuple]:
    """(low, low is inside, high, high is inside, has a pre-release) for one comparator, or None when it
    cannot be read. A bound that is not there is None."""
    m = _PART.fullmatch(text)
    if not m or m.group(1):
        return None
    given = []
    for part in m.groups()[1:4]:
        if part is None or part in "xX*":
            break
        given.append(int(part))
    pre = m.group(5) if len(given) == 3 else None
    full = given + [0] * (3 - len(given))
    low = parse_version(".".join(map(str, full)) + (f"-{pre}" if pre else ""))
    if low is None:
        return None

    def after(place: int) -> tuple:     # the first version past the ones that share `place` numbers
        up = full[:place]
        up[-1] += 1
        return (*up, *[0] * (3 - place), _FLOOR)

    n = len(given)
    if n == 0:                          # *, x, or an operator on one of them
        return (None, False, None, False, False) if op in ("", "=", ">=", "<=", "^", "~", "~>") else None
    if op in ("", "="):
        return (low, True, low, True, bool(pre)) if n == 3 else (low, True, after(n), False, False)
    if op == "^":
        place = next((i for i, v in enumerate(given) if v), n - 1) + 1
        return low, True, after(place), False, bool(pre)
    if op in ("~", "~>"):
        return low, True, after(min(n, 2)), False, bool(pre)
    if op == ">=":
        return low, True, None, False, bool(pre)
    if op == ">":
        return (low, False, None, False, bool(pre)) if n == 3 else (after(n), True, None, False, False)
    if op == "<":
        return (None, False, low, False, bool(pre)) if n == 3 else (None, False, (*full, _FLOOR), False, False)
    return (None, False, low, True, bool(pre)) if n == 3 else (None, False, after(n), False, False)


def admits(asked: str, version: str) -> Optional[bool]:
    """Pure. Whether a range admits a version, by the rules npm uses, or None when the range or the version
    cannot be read (a tag such as `latest`, a git address, a workspace). It reads what package.json files
    hold (`^1.2`, `1.x || >=2.1 <3`, `1.2.3 - 2`, `npm:other@^1`) and the ranges of GitHub's alerts, which
    separate their parts by commas (`>= 7.0.0, < 7.1.0`). A pre-release is admitted only by a comparator
    that names a pre-release of the same version."""
    at = parse_version(version)
    if at is None or not isinstance(asked, str):
        return None
    text = asked.strip()
    if text.startswith("npm:"):
        _, _, text = text[4:].rpartition("@") if "@" in text[5:] else ("", "", "*")
    answer = False
    for one in text.split("||"):
        one = _HYPHEN.sub(r">=\1 <=\2", one.strip()) or "*"
        inside, named = True, False
        end = 0
        for m in _PART.finditer(one):
            if one[end:m.start()].strip(" ,"):
                return None
            end = m.end()
            bounds = _bounds(m.group(1) or "", m.group(0)[len(m.group(1) or ""):].strip())
            if bounds is None:
                return None
            low, low_in, high, high_in, pre = bounds
            inside = inside and (low is None or at > low or (low_in and at == low))
            inside = inside and (high is None or at < high or (high_in and at == high))
            named = named or (pre and any(b is not None and b[:3] == at[:3] for b in (low, high)))
        if one[end:].strip(" ,") or end == 0:
            return None
        answer = answer or (inside and (at[3] == ((1,),) or named))
    return answer


# ---------------------------------------------------------------------------------- reading the tree
def read(path: Path) -> dict:
    """A lock file with its `packages` map, or Refused (an older format has none)."""
    try:
        lock = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Refused(f"{path} cannot be read ({e})") from e
    if not isinstance(lock, dict) or "" not in (lock.get("packages") or {}):
        raise Refused(f"{path} has no packages map (lockfileVersion 2 or 3 holds one)")
    return lock


def write(path: Path, lock: dict) -> None:
    """Write a lock file the way npm does, with the indent the file had."""
    m = re.match(r"\{\r?\n([ \t]+)\"", Path(path).read_text(encoding="utf-8"))
    Path(path).write_text(json.dumps(lock, indent=m.group(1) if m else 2, ensure_ascii=False) + "\n", encoding="utf-8")


def name_at(packages: dict, place: str) -> str:
    """The package a place in the lock holds. An alias carries the real name in its entry."""
    return packages[place].get("name") or place.rsplit("node_modules/", 1)[-1]


def copies(packages: dict, name: str) -> list[str]:
    """The places that hold a copy of `name`, a link to a folder of the project left out."""
    return sorted(p for p, info in packages.items()
                  if "node_modules/" in p and not info.get("link") and name_at(packages, p) == name)


def found_from(packages: dict, start: str, name: str) -> Optional[str]:
    """Where the package at `start` finds `name`, the way node looks it up, or None."""
    at = start
    while True:
        place = f"{at}/node_modules/{name}" if at else f"node_modules/{name}"
        if place in packages:
            return place
        if not at:
            return None
        at = at.rpartition("/node_modules/")[0] if "/node_modules/" in at else ""


def askers(packages: dict) -> dict[str, list[tuple[str, str]]]:
    """For each place, who asks for the copy there and with which range, as (place of the asker, range).
    The development tools of the project itself count, and those of an installed package do not."""
    out: dict[str, list[tuple[str, str]]] = {}
    for place, info in packages.items():
        if info.get("link"):
            continue
        wants: dict[str, str] = {}
        for part in ASKS + (() if "node_modules/" in place else ("devDependencies",)):
            wants.update(info.get(part) or {})
        for name, asked in wants.items():
            target = found_from(packages, place, name)
            if target is not None:
                out.setdefault(target, []).append((place, asked))
    return out


def _said(packages: dict, place: str) -> str:
    """A place in words: the package and its version there, or the project."""
    if "node_modules/" not in place:
        return f"the project{f' ({place})' if place else ''}"
    return f"{name_at(packages, place)}@{packages[place].get('version')}"


def chain(packages: dict, by: dict[str, list[tuple[str, str]]], place: str) -> str:
    """The shortest way from a package up to the project, in words: `a@1.0.0 < b@2.0.0 < the project`."""
    seen, queue = {place}, deque([[place]])
    while queue:
        trail = queue.popleft()
        if "node_modules/" not in trail[-1]:
            return " < ".join(_said(packages, p) for p in trail)
        for up, _ in by.get(trail[-1], []):
            if up not in seen:
                seen.add(up)
                queue.append([*trail, up])
    return f"{_said(packages, place)} (nothing in the lock asks for it)"


# ---------------------------------------------------------------------------------- one entry
def record(name: str, version: str, fetch: Callable) -> dict:
    """The registry's record of one version, or Refused."""
    if parse_version(version) is None or not dependency_bump._PACKAGE_NAME.fullmatch(name):
        raise Refused(f"{name}@{version} is not a package and an exact version")
    try:
        got = fetch(f"{REGISTRY}{urllib.parse.quote(name, safe='@')}/{version}", "GET")
        found = json.loads(got[1]) if got else None
    except Exception as e:   # noqa: BLE001 - whatever stopped the read, the record is not known
        raise Refused(f"the registry's record of {name}@{version} cannot be read ({type(e).__name__})") from e
    if not found:
        raise Refused(f"the registry has no {name}@{version}")
    return found


def set_entry(packages: dict, place: str, version: str, fetch: Callable) -> None:
    """Put `version` at one place of the lock, from the registry's record, and change nothing else.

    Refused when the place holds nothing or holds a copy that came inside its parent's own file, when the
    record names a file outside the registry or gives no checksum, and when the version runs an install
    script the locked one does not."""
    old = packages.get(place)
    if old is None:
        raise Refused(f"the lock file holds nothing at {place}")
    if old.get("inBundle"):
        raise Refused(f"{place} came inside its parent's own file, so only a newer parent changes it")
    name = name_at(packages, place)
    new = record(name, version, fetch)
    dist = new.get("dist") or {}
    if not str(dist.get("tarball") or "").startswith(REGISTRY) or not dist.get("integrity"):
        raise Refused(f"the registry's record of {name}@{version} names a file elsewhere or gives no checksum")
    scripts = [s for s in INSTALL_SCRIPTS if (new.get("scripts") or {}).get(s)]
    if scripts and not old.get("hasInstallScript"):
        raise Refused(f"{name}@{version} runs a script when it is installed ({', '.join(scripts)}), "
                      f"and {old.get('version')} did not")
    entry = {k: old[k] for k in FROM_TREE[:1] if k in old}
    entry.update(version=version, resolved=dist["tarball"], integrity=dist["integrity"])
    entry.update({k: old[k] for k in FROM_TREE[1:] if k in old})
    if scripts:
        entry["hasInstallScript"] = True
    license_ = new.get("license")
    if license_:
        entry["license"] = license_ if isinstance(license_, str) else license_.get("type")
    entry.update({k: dict(sorted(new[k].items())) if k in ASKS else new[k] for k in FROM_RECORD if new.get(k)})
    if isinstance(entry.get("bin"), str):
        entry["bin"] = {name.rsplit("/", 1)[-1]: entry["bin"]}
    packages[place] = entry


def settle(folder: Path, *, before: Optional[dt.date] = None, run=subprocess.run) -> None:
    """Let npm bring the lock file in line with package.json and with the entries set by hand. It writes
    package-lock.json only, runs no script, and picks no version published after `before`.

    npm 11 also rewrites its own record of the installed tree (node_modules/.package-lock.json) on such a run,
    with the new versions, although it installed none of them. The record is put back as it was, so whoever
    reads it later is not told that the repaired versions are installed."""
    argv = ["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"]
    if before:
        argv.append(f"--before={before.isoformat()}")
    kept = Path(folder) / INSTALLED
    was = (kept.read_bytes(), kept.stat()) if kept.exists() else None
    try:
        r = run(argv, cwd=folder, capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"npm did not settle the lock file ({type(e).__name__})") from e
    finally:
        if was and (not kept.exists() or kept.read_bytes() != was[0]):
            kept.write_bytes(was[0])
            os.utime(kept, ns=(was[1].st_atime_ns, was[1].st_mtime_ns))
    if r.returncode != 0:
        raise Refused("npm did not settle the lock file. " + " ".join((r.stderr or r.stdout or "").split())[-400:])


# ---------------------------------------------------------------------------------- alerts
class Alert(NamedTuple):
    """One open security alert about an npm lock file."""
    number: int
    lock: str
    name: str
    affected: str
    patched: str
    severity: str


def npm_alerts(raw: Iterable[dict], severities: Iterable[str] = ()) -> tuple[list[Alert], list[str]]:
    """Pure. (the open alerts about npm lock files, what was left out and why) from the list GitHub's REST
    API gives (GET /repos/{owner}/{repo}/dependabot/alerts?state=open), of the severities asked for."""
    keep, left = [], []
    wanted = {s.lower() for s in severities}
    for one in raw:
        if (one.get("state") or "open") != "open":
            continue
        dep, hole = one.get("dependency") or {}, one.get("security_vulnerability") or {}
        name = str((dep.get("package") or {}).get("name") or "")
        severity = str((one.get("security_advisory") or {}).get("severity") or hole.get("severity") or "").lower()
        path = str(dep.get("manifest_path") or "")
        if wanted and severity not in wanted:
            continue
        if path.rsplit("/", 1)[-1] not in LOCKS:
            left.append(f"alert {one.get('number')}, {name} in {path}, which is not an npm lock file")
            continue
        patched = str((hole.get("first_patched_version") or {}).get("identifier") or "")
        keep.append(Alert(int(one.get("number") or 0), path, name, str(hole.get("vulnerable_version_range") or ""),
                          patched, severity))
    return keep, left


def affected(packages: dict, alerts: Iterable[Alert]) -> dict[str, list[Alert]]:
    """Pure. The alerts that cover each installed copy, by place. An alert whose range cannot be read covers
    every copy of its package, so it is never taken for closed."""
    out: dict[str, list[Alert]] = {}
    for alert in alerts:
        for place in copies(packages, alert.name):
            if admits(alert.affected, str(packages[place].get("version"))) is not False:
                out.setdefault(place, []).append(alert)
    return out


def safe_version(alerts: Iterable[Alert], name: str, version: str) -> Optional[str]:
    """Pure. The first version at or after `version` that no alert covers, or None when an alert names no
    repaired version or its range cannot be read."""
    about = [a for a in alerts if a.name == name]
    for _ in range(len(about) + 1):
        hit = [a for a in about if admits(a.affected, version) is not False]
        if not hit:
            return version
        keys = [(parse_version(a.patched), a.patched) for a in hit]
        if any(k is None for k, _ in keys) or max(keys)[0] <= (parse_version(version) or ()):
            return None
        version = max(keys)[1]
    return None


def best_version(alerts: Iterable[Alert], name: str, version: str, ranges: Iterable[str]) -> Optional[str]:
    """Pure. The later version that every range admits and that the fewest alerts cover, the lowest one of
    several, or None when none is covered by fewer alerts than `version` is. The versions tried are the
    repaired ones that the alerts name."""
    about = [a for a in alerts if a.name == name]

    def covered(v: str) -> int:
        return sum(admits(a.affected, v) is not False for a in about)
    now = parse_version(version) or ()
    later = {key: a.patched for a in about if (key := parse_version(a.patched)) and key > now}
    tried = [(covered(v), key, v) for key, v in later.items() if all(admits(r, v) for r in ranges)]
    return min(tried)[2] if tried and min(tried)[0] < covered(version) else None


class Held(NamedTuple):
    """A copy that alerts still cover, their numbers, and the reason in words."""
    place: str
    version: str
    needs: Optional[str]
    why: str
    alerts: tuple[int, ...]


class Repair(NamedTuple):
    """What `repair` did to one lock file. `moved` are the entries it set, (place, old, new), and `held`
    the copies an alert still covers."""
    moved: list[tuple[str, str, str]]
    held: list[Held]


def plan(packages: dict, alerts: list[Alert]) -> Repair:
    """Pure. Which copies can move, each to the first version no alert covers or else to the best one its
    askers admit, and what holds a copy that an alert covers after that."""
    by = askers(packages)
    moved, held = [], []
    for place, hits in sorted(affected(packages, alerts).items()):
        name, version = name_at(packages, place), str(packages[place].get("version"))
        safe = safe_version(alerts, name, version)
        numbers = tuple(sorted(a.number for a in hits))
        if packages[place].get("inBundle"):
            held.append(Held(place, version, safe, "it came inside the file of "
                             + chain(packages, by, place.rpartition("/node_modules/")[0]), numbers))
            continue
        ranges = by.get(place, [])
        stops = [(who, asked) for who, asked in ranges if safe and not admits(asked, safe)]
        if safe and not stops:
            moved.append((place, version, safe))
            continue
        better = best_version(alerts, name, version, [asked for _, asked in ranges])
        if better:
            moved.append((place, version, better))
            version = better
            hits = [a for a in hits if admits(a.affected, better) is not False]
            numbers = tuple(sorted(a.number for a in hits))
        why = " and ".join(
            f"{_said(packages, who)} asks for {asked}"
            + (f" ({chain(packages, by, who)})" if "node_modules/" in who else "") for who, asked in stops[:2])
        if len(stops) > 2:
            why += f" and so do {len(stops) - 2} more"
        held.append(Held(place, version, safe, why or "the alert names no repaired version that can be read", numbers))
    return Repair(moved, held)


def out_of_step(lock: dict, folder: Path) -> bool:
    """Whether package.json asks for something else than the lock file recorded of it."""
    try:
        asked = json.loads((Path(folder) / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Refused(f"{folder}/package.json cannot be read ({e})") from e
    root = lock["packages"][""]
    return any((asked.get(k) or {}) != (root.get(k) or {}) for k in (*ASKS, "devDependencies"))


def repair(path: Path, alerts: list[Alert], *, fetch: Callable = dependency_bump.registry_fetch,
           before: Optional[dt.date] = None, dry_run: bool = False, run=subprocess.run) -> Repair:
    """Move each copy an alert covers to the first version no alert covers, where every package that asks for
    it admits that version, and let npm settle the file after each step. Returns what moved and what an alert
    still covers, read from the settled file. Nothing is written with `dry_run`."""
    path = Path(path)
    lock = read(path)
    if out_of_step(lock, path.parent) and not dry_run:
        settle(path.parent, before=before, run=run)
        lock = read(path)
    done: list[tuple[str, str, str]] = []
    said: dict[tuple[str, str], str] = {}
    while True:         # a moved package can admit what its old version held back, so look again after each step
        todo = plan(lock["packages"], alerts)
        fresh = [m for m in todo.moved if (m[0], m[2]) not in said]
        if dry_run or not fresh:
            break
        set_now = []
        for place, old, new in fresh:
            said[place, new] = "npm brought it back when it settled the lock file"
            try:
                set_entry(lock["packages"], place, new, fetch)
                set_now.append((place, old, new))
            except Refused as e:
                said[place, new] = str(e)
        if set_now:
            write(path, lock)
            settle(path.parent, before=before, run=run)
            lock = read(path)
            done += set_now
    if dry_run:
        return todo
    cover = affected(lock["packages"], alerts)
    left = [Held(place, old, new, said[place, new], tuple(sorted(a.number for a in cover[place])))
            for place, old, new in todo.moved]
    kept = [h for h in todo.held if h.place not in {x.place for x in left}]
    return Repair(done, sorted([*kept, *left]))


# ---------------------------------------------------------------------------------- the command
def _short(place: str) -> str:
    return place.replace("node_modules/", "", 1).replace("/node_modules/", " > ")


def _numbers(some: Iterable[int]) -> str:
    some = sorted(set(some))
    return ("alert " if len(some) == 1 else "alerts ") + ", ".join(map(str, some))


def _age(name: str, version: str, days: int, fetch: Callable, now: dt.datetime) -> str:
    """What to say about a version the repair picked itself, or nothing when it is at least `days` old.

    npm's `--before` holds for what npm pulls in. A repaired version is set by hand, because waiting would
    leave the alert open, so whoever approves the lock file is told that it is young, or that its age is
    not known."""
    if days <= 0:
        return ""
    at = dependency_bump.published("npm", name, version, fetch)
    if at is None:
        return ", and the registry did not say when it was published"
    if now - at >= dt.timedelta(days=days):
        return ""
    return f", published on {at:%Y-%m-%d}, less than {days} day{'' if days == 1 else 's'} ago"


def _repair(a) -> int:
    from . import merge   # noqa: PLC0415 - gh is asked only here
    raw = merge.security_alerts(a.repo)
    if isinstance(raw, merge.Unreadable):
        raise Refused(raw.reason)
    alerts, other = npm_alerts(raw, a.severity or ())
    root = Path(a.root)
    under = ["" if x in (".", "./") else x.strip("/") for x in a.folder]
    locks = sorted({x.lock for x in alerts if not under or x.lock.rpartition("/")[0] in under})
    mine = [x for x in alerts if x.lock in locks]
    before = None if a.min_age <= 0 else dt.date.today() - dt.timedelta(days=a.min_age)
    now = dt.datetime.now(dt.timezone.utc)
    left: dict[int, None] = {}
    lines = []
    for one in locks:
        about = [x for x in mine if x.lock == one]
        print(f"{one}, {len(about)} open alert(s)")
        if a.dry_run and out_of_step(read(root / one), (root / one).parent):
            print("  package.json asks for something else than this lock file holds, so npm settles that first")
        done = repair(root / one, about, before=before, dry_run=a.dry_run)
        packages = read(root / one)["packages"]
        for place, old, new in done.moved:
            young = _age(name_at(packages, place), new, a.min_age, dependency_bump.registry_fetch, now)
            print(f"  {'would move' if a.dry_run else 'moved'} {_short(place)} {old} -> {new}{young}")
        for h in done.held:
            left.update(dict.fromkeys(h.alerts))
            lines.append(f"  {_numbers(h.alerts)}: {_short(h.place)} {h.version} in {one}"
                         + (f" needs {h.needs}" if h.needs else "") + f", {h.why}")
    print(f"{len(mine) - len(left)} of {len(mine)} open alert(s) {'would be' if a.dry_run else 'are'} answered, "
          + (f"{len(left)} stay open" if left else "none stays open"))
    for line in lines:
        print(line)
    for line in other:
        print(f"  not looked at: {line}")
    skipped = len(raw) - len(mine) - len(other)
    if skipped > 0:
        print(f"  not looked at: {skipped} more alert(s) of {a.repo}, of another severity or in another folder")
    return 3 if left else 0


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="claude-ops npm-lock", description="Repair an npm lock file against its "
                                "open security alerts, without installing anything.")
    sub = p.add_subparsers(dest="what", required=True)
    s = sub.add_parser("repair", help="move the packages open security alerts cover, by the smallest change")
    s.add_argument("folder", nargs="*", help="only the lock files in these folders of the repository (default: all)")
    s.add_argument("--repo", required=True, help="owner/name, whose alerts are read with gh")
    s.add_argument("--root", default=".", help="the repository's checkout (default: this folder)")
    s.add_argument("--severity", action="append", choices=dependency_bump.SEVERITIES, help="only these (repeatable, default: all)")
    s.add_argument("--min-age", type=int, default=7, metavar="DAYS",
                   help="npm picks no version published more recently than this for what a repair pulls in, and a "
                        "repaired version that is younger is named (default 7, 0 for any)")
    s.add_argument("--dry-run", action="store_true", help="say what would move and what holds the rest")
    s.set_defaults(func=_repair)
    a = p.parse_args(argv)
    try:
        return a.func(a)
    except Refused as e:
        print(f"npm-lock: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
