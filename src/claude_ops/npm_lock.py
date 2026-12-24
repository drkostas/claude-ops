"""npm_lock.py — repair an npm lock file against its open security alerts, and read one without installing.

    claude-ops npm-lock repair web --repo owner/name --severity critical   # every alert of web/package-lock.json
    claude-ops npm-lock why web/package-lock.json tinypool                 # who asks for it, and with which range
    claude-ops npm-lock set web/package-lock.json shell-quote@1.12.0       # one entry, nothing else
    claude-ops npm-lock changes web/package-lock.json --days 7             # what a change brings, before a merge
    claude-ops npm-lock download web --sizes                               # what an install would fetch

A security alert names a package, the versions that are affected and the first version that is not.
`npm audit fix` and `npm update` answer it by resolving a part of the tree again, so the lock file
changes far beyond the alert, and `npm install <name>@<version>` writes a package the project never
asked for into its package.json. `repair` makes the smallest change instead. For each installed copy
an alert covers it takes the first version that no alert covers, asks whether every package that asks
for that copy admits the version, writes that one entry from the registry's record of it, and lets npm
settle the rest (`npm install --package-lock-only --ignore-scripts`), which keeps every locked version
that still fits. A copy that a package holds back is not touched. It is printed with the range that
holds it and the chain up to the project, because raising that one is a decision (a new major version
of a test tool, for example). When package.json was changed by hand, npm settles that first.

Nothing is installed and no code of a package runs. The version is written with the registry's own
checksum, so a later `npm ci` refuses a file that differs. A version that brings an install script the
locked one did not have is refused.

`changes` reads what a lock file changed against a git revision, for a reviewer. It prints the versions
that moved, came and went, every address outside the npm registry, each install script that is new,
each entry without a checksum, and with `--days` each version published more recently than that, since
a stolen package is usually found in its first days.

Exit codes. 0 when nothing is left to say, 1 when it was refused or could not be read, 2 for a usage
error, 3 when `repair` leaves an alert open or `changes` found something a person should look at.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import platform
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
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
    entry.update({k: new[k] for k in FROM_RECORD if new.get(k)})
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


class Held(NamedTuple):
    """A copy an alert covers that could not be moved, with the reason in words."""
    place: str
    version: str
    needs: Optional[str]
    why: str


class Repair(NamedTuple):
    """What `repair` did to one lock file. `moved` are the entries it set, (place, old, new), and `held`
    the copies an alert still covers."""
    moved: list[tuple[str, str, str]]
    held: list[Held]


def plan(packages: dict, alerts: list[Alert]) -> Repair:
    """Pure. Which copies can move to the first version no alert covers, and what holds the others."""
    by = askers(packages)
    moved, held = [], []
    for place, hits in sorted(affected(packages, alerts).items()):
        name, version = name_at(packages, place), str(packages[place].get("version"))
        safe = safe_version(alerts, name, version)
        if safe is None:
            held.append(Held(place, version, None, "no repaired version is known from alert "
                             + ", ".join(str(a.number) for a in hits)))
            continue
        if packages[place].get("inBundle"):
            held.append(Held(place, version, safe, "it came inside the file of "
                             + chain(packages, by, place.rpartition("/node_modules/")[0])))
            continue
        stops = [(who, asked) for who, asked in by.get(place, []) if not admits(asked, safe)]
        if stops:
            held.append(Held(place, version, safe, " and ".join(
                f"{_said(packages, who)} asks for {asked}"
                + (f" ({chain(packages, by, who)})" if "node_modules/" in who else "") for who, asked in stops)))
        else:
            moved.append((place, version, safe))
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
    left = [Held(place, old, new, said[place, new]) for place, old, new in todo.moved]
    return Repair(done, sorted([*todo.held, *left]))


# ---------------------------------------------------------------------------------- what a change brings
class Changes(NamedTuple):
    """What a lock file changed. The first three hold (place, old version, new version), with None where
    there was or is no copy. The rest are places a reviewer should look at."""
    moved: list[tuple[str, Optional[str], Optional[str]]]
    added: list[tuple[str, Optional[str], Optional[str]]]
    removed: list[tuple[str, Optional[str], Optional[str]]]
    elsewhere: list[str]
    scripts: list[str]
    unchecked: list[str]


def changes(old: dict, new: dict) -> Changes:
    """Pure. What changed between two `packages` maps. An entry whose version stayed and whose address or
    checksum changed counts as moved, because it is another file."""
    def file_of(info: dict) -> tuple:
        return info.get("version"), info.get("resolved"), info.get("integrity")
    real = {p: i for p, i in new.items() if "node_modules/" in p and not i.get("link")}
    was = {p: i for p, i in old.items() if "node_modules/" in p and not i.get("link")}
    moved = [(p, was[p].get("version"), i.get("version")) for p, i in real.items()
             if p in was and file_of(was[p]) != file_of(i)]
    added = [(p, None, i.get("version")) for p, i in real.items() if p not in was]
    removed = [(p, i.get("version"), None) for p, i in was.items() if p not in real]
    touched = [p for p, _, _ in (*moved, *added) if not real[p].get("inBundle")]
    return Changes(
        sorted(moved), sorted(added), sorted(removed),
        sorted(p for p in touched if not str(real[p].get("resolved") or REGISTRY).startswith(REGISTRY)),
        sorted(p for p in touched if real[p].get("hasInstallScript") and not was.get(p, {}).get("hasInstallScript")),
        sorted(p for p in touched if not (real[p].get("resolved") and real[p].get("integrity"))))


def young(packages: dict, places: Iterable[str], days: float, *, now: dt.datetime,
          fetch: Callable = dependency_bump.registry_fetch) -> tuple[list[tuple[str, float]], list[str]]:
    """(the versions published less than `days` ago with their age, the ones whose time cannot be read).
    One small request for each version, sixteen at a time."""
    named = sorted({(name_at(packages, p), str(packages[p].get("version"))) for p in places})
    with ThreadPoolExecutor(16) as pool:
        times = list(pool.map(lambda nv: dependency_bump.published("npm", *nv, fetch), named))
    fresh, unknown = [], []
    for (name, version), at in zip(named, times):
        if at is None:
            unknown.append(f"{name}@{version}")
        elif (now - at) < dt.timedelta(days=days):
            fresh.append((f"{name}@{version}", (now - at).total_seconds() / 86400))
    return sorted(fresh, key=lambda f: f[1]), unknown


# ---------------------------------------------------------------------------------- what an install fetches
_OS = {"Darwin": "darwin", "Linux": "linux", "Windows": "win32"}
_CPU = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x64", "AMD64": "x64"}


def fits(entry: dict, system: str, machine: str) -> bool:
    """Pure. Whether npm installs an entry on this kind of machine, from its `os` and `cpu` lists."""
    def one(want, have: str) -> bool:
        names = [want] if isinstance(want, str) else list(want or [])
        yes = [w for w in names if not w.startswith("!")]
        return f"!{have}" not in names and (not yes or have in yes)
    if entry.get("libc") and system != "Linux":
        return False
    return one(entry.get("os"), _OS.get(system, system)) and one(entry.get("cpu"), _CPU.get(machine, machine))


class Download(NamedTuple):
    """What an install would do to a node_modules folder, as places in the lock."""
    add: list[str]
    change: list[str]
    remove: list[str]
    same: int


def installed_in(folder: Path, packages: dict) -> dict:
    """The packages that are really in node_modules, by place, with the version each folder's own package.json
    names. npm's record only says where else to look, and gives the checksum of a copy whose version it has
    right, because npm writes versions into that record that it did not install (see `settle`)."""
    try:
        said = json.loads((Path(folder) / INSTALLED).read_text(encoding="utf-8")).get("packages") or {}
    except (OSError, ValueError):
        said = {}
    out = {}
    for place in {p for p in (*said, *packages) if "node_modules/" in p}:
        info = said.get(place) or {}
        if info.get("link") or (packages.get(place) or {}).get("link"):
            continue
        try:
            version = json.loads((Path(folder) / place / "package.json").read_text(encoding="utf-8")).get("version")
        except (OSError, ValueError, AttributeError):
            continue
        out[place] = {"version": version, "integrity": info.get("integrity") if info.get("version") == version else None}
    return out


def download(packages: dict, installed: dict, *, system: str = "", machine: str = "") -> Download:
    """Pure. What an install would add, change and remove, from the lock and what `installed_in` found."""
    system, machine = system or platform.system(), machine or platform.machine()
    want = {p: i for p, i in packages.items()
            if "node_modules/" in p and not i.get("link") and fits(i, system, machine)}
    add = sorted(p for p in want if p not in installed)
    change = sorted(p for p, i in want.items() if p in installed and (
        installed[p].get("version") != i.get("version")
        or (i.get("integrity") and installed[p].get("integrity") not in (None, i["integrity"]))))
    remove = sorted(p for p in installed if "node_modules/" in p and p not in want)
    return Download(add, change, remove, len(want) - len(add) - len(change))


def file_size(url: str) -> Optional[int]:
    """The size of a file on the registry, or None. It asks for one byte, because the registry gives a HEAD
    request no length, and reads the whole size beside it."""
    if not url.startswith(REGISTRY):
        return None
    try:
        ask = urllib.request.Request(url, headers={"User-Agent": "claude-ops", "Range": "bytes=0-0"})
        with urllib.request.urlopen(ask, timeout=30) as r:   # noqa: S310 - the registry's own address, checked above
            total = (r.headers.get("Content-Range") or "").rpartition("/")[2]
        return int(total) if total.isdigit() else None
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------------- the command
def _short(place: str) -> str:
    return place.replace("node_modules/", "", 1).replace("/node_modules/", " > ")


def _lock_in(where: str) -> Path:
    p = Path(where)
    if not p.is_dir():
        return p
    return next((p / n for n in LOCKS if (p / n).exists()), p / LOCKS[0])


def _repair(a) -> int:
    from . import merge   # noqa: PLC0415 - gh is asked only here
    raw = merge.security_alerts(a.repo)
    if isinstance(raw, merge.Unreadable):
        raise Refused(raw.reason)
    alerts, left = npm_alerts(raw, a.severity or ())
    root = Path(a.root)
    under = ["" if x in (".", "./") else x.strip("/") for x in a.folder]
    locks = sorted({x.lock for x in alerts})
    if under:
        locks = [x for x in locks if x.rpartition("/")[0] in under]
    before = None if a.min_age <= 0 else dt.date.today() - dt.timedelta(days=a.min_age)
    print(f"{len(alerts)} open alert(s) about npm lock files in {a.repo}"
          + (f" of severity {', '.join(a.severity)}" if a.severity else ""))
    for line in left:
        print(f"  left alone: {line}")
    still = 0
    for one in locks:
        mine = [x for x in alerts if x.lock == one]
        print(f"{one}, {len(mine)} alert(s)")
        if a.dry_run and out_of_step(read(root / one), (root / one).parent):
            print("  package.json asks for something else than this lock file holds, so npm settles that first")
        done = repair(root / one, mine, before=before, dry_run=a.dry_run)
        for place, old, new in done.moved:
            print(f"  {'would move' if a.dry_run else 'moved'} {_short(place)} {old} -> {new}")
        for h in done.held:
            print(f"  still open {_short(h.place)} {h.version}{f', needs {h.needs}' if h.needs else ''}: {h.why}")
        still += len(done.held)
    return 3 if still else 0


def _why(a) -> int:
    packages = read(_lock_in(a.lock))["packages"]
    by = askers(packages)
    for name in a.name:
        places = copies(packages, name)
        print(f"{name}: {len(places)} cop{'y' if len(places) == 1 else 'ies'}")
        for place in places:
            flags = [k for k in ("dev", "optional", "peer", "inBundle") if packages[place].get(k)]
            print(f"  {packages[place].get('version')} at {place}" + (f" ({', '.join(flags)})" if flags else ""))
            for who, asked in sorted(by.get(place, [])):
                print(f"    {asked!r} asked by {chain(packages, by, who)}")
    return 0


def _set(a) -> int:
    path = _lock_in(a.lock)
    lock = read(path)
    for one in a.package:
        name, _, version = one.rpartition("@")
        places = [a.at] if a.at else copies(lock["packages"], name)
        if not name or not places:
            raise Refused(f"the lock file holds no {name or one}, or no version was given")
        for place in places:
            old = lock["packages"].get(place, {}).get("version")
            set_entry(lock["packages"], place, version, dependency_bump.registry_fetch)
            print(f"{_short(place)} {old} -> {version}")
    write(path, lock)
    print("now run npm install --package-lock-only --ignore-scripts in that folder, so npm adds what the new entry asks for")
    return 0


def _changes(a) -> int:
    path = _lock_in(a.lock).resolve()
    new = read(path)["packages"]
    r = subprocess.run(["git", "-C", str(path.parent), "show", f"{a.base}:./{path.name}"], capture_output=True, text=True)
    if r.returncode != 0:
        raise Refused(f"git has no {path.name} at {a.base} ({' '.join(r.stderr.split())[:200]})")
    found = changes((json.loads(r.stdout).get("packages") or {}), new)
    print(f"{len(found.moved)} moved, {len(found.added)} added, {len(found.removed)} removed, "
          f"of {len(new) - 1} in the file")
    for place, old, now in (*found.moved, *found.added, *found.removed):
        print(f"  {_short(place)} {old or 'new'} -> {now or 'gone'}")
    look = 0
    for said, places in (("comes from outside the npm registry", found.elsewhere),
                         ("runs a script when it is installed, and did not before", found.scripts),
                         ("has no address or no checksum", found.unchecked)):
        for place in places:
            print(f"  LOOK: {_short(place)} {said}")
        look += len(places)
    if a.days:
        fresh, unknown = young(new, [p for p, _, _ in (*found.moved, *found.added)], a.days,
                               now=dt.datetime.now(dt.timezone.utc))
        for one, age in fresh:
            print(f"  LOOK: {one} was published {age:.1f} days ago")
        for one in unknown:
            print(f"  LOOK: the publishing time of {one} cannot be read")
        look += len(fresh) + len(unknown)
    return 3 if look else 0


def _download(a) -> int:
    path = _lock_in(a.lock)
    packages = read(path)["packages"]
    installed = installed_in(path.parent, packages)
    todo = download(packages, installed)
    print(f"{todo.same} stay, {len(todo.add)} to add, {len(todo.change)} to change, {len(todo.remove)} to remove"
          + ("" if installed else " (nothing is installed)"))
    if a.sizes:
        urls = [packages[p].get("resolved") for p in (*todo.add, *todo.change) if not packages[p].get("inBundle")]
        with ThreadPoolExecutor(16) as pool:
            sizes = list(pool.map(lambda u: file_size(u or ""), urls))
        print(f"at most {sum(s or 0 for s in sizes) / 1e6:.1f} MB in {len(urls)} files, "
              f"{sum(s is None for s in sizes)} of unknown size. npm takes a file from its cache when it has it")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="claude-ops npm-lock", description="Repair and read an npm lock file "
                                "without installing anything.")
    sub = p.add_subparsers(dest="what", required=True)
    s = sub.add_parser("repair", help="move the packages open security alerts cover, by the smallest change")
    s.add_argument("folder", nargs="*", help="only the lock files in these folders of the repository (default: all)")
    s.add_argument("--repo", required=True, help="owner/name, whose alerts are read with gh")
    s.add_argument("--root", default=".", help="the repository's checkout (default: this folder)")
    s.add_argument("--severity", action="append", choices=dependency_bump.SEVERITIES, help="only these (repeatable, default: all)")
    s.add_argument("--min-age", type=int, default=7, metavar="DAYS",
                   help="npm picks no version published more recently than this for what a repair pulls in "
                        "(default 7, 0 for any)")
    s.add_argument("--dry-run", action="store_true", help="say what would move and what holds the rest")
    s.set_defaults(func=_repair)
    s = sub.add_parser("why", help="each copy of a package, and who asks for it")
    s.add_argument("lock", help="the lock file or its folder")
    s.add_argument("name", nargs="+")
    s.set_defaults(func=_why)
    s = sub.add_parser("set", help="put an exact version of a package into the lock file")
    s.add_argument("lock", help="the lock file or its folder")
    s.add_argument("package", nargs="+", help="name@version")
    s.add_argument("--at", help="only the copy at this place (node_modules/a/node_modules/b)")
    s.set_defaults(func=_set)
    s = sub.add_parser("changes", help="what a lock file changed against a git revision")
    s.add_argument("lock", help="the lock file or its folder")
    s.add_argument("--base", default="origin/main", help="the revision to compare with (default origin/main)")
    s.add_argument("--days", type=float, default=0, help="also name each version published less than DAYS ago")
    s.set_defaults(func=_changes)
    s = sub.add_parser("download", help="what an install would fetch into node_modules")
    s.add_argument("lock", help="the lock file or its folder")
    s.add_argument("--sizes", action="store_true", help="ask the registry how large the files are")
    s.set_defaults(func=_download)
    a = p.parse_args(argv)
    try:
        return a.func(a)
    except Refused as e:
        print(f"npm-lock: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
