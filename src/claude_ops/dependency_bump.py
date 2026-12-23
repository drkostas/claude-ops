"""dependency_bump.py — read a dependency update pull request before merging it on its own.

A bot such as Dependabot opens one pull request per update, and a maintainer who merges them by hand
reads the same things each time: who opened it, whether every check passed, whether it changes only
lockfiles and dependency manifests, and how far each version moves. `review` answers those from the
pull request as gh prints it (title, body, author, files), and `claude-ops merge --dependency-bump
minor` merges only when the answer is yes, with the checks read as always.

    claude-ops merge 123 --repo owner/name --dependency-bump patch   # a bot's patch bump, nothing else
    claude-ops merge 123 --repo owner/name --dependency-bump minor   # patch or minor

What counts. The author is one of the named updaters (UPDATERS: Dependabot and Renovate by the logins
gh prints for them; a caller may name more), never any bot: every GitHub App with pull-request write
is a bot too. Every changed file is a lockfile or a dependency manifest (LOCKFILES, MANIFESTS,
`requirements*.txt`). Every bump the title or body names ("bump X from A to B", "Updates `X` from
A to B") moves at most by the level asked, and, when the diff is given, every package entry a manifest
or a lockfile changes is accounted for by the update itself. There are four ways an entry is.

It is a package the text names, moving to the version the text names. It is another copy of a named
package (a lockfile can hold several, each on its own version line), moving by no larger a step than
the text names for that package, while one copy does land on the named version. It is a co-move, a
package the text does not name, that an accounted-for entry pins to exactly the version it lands on,
an exact version and not a range. Or it is an entry the diff removes because an accounted-for entry
stops asking for it and nothing in the diff newly asks for it.

Pins and asks are read from a package's own lockfile entry, which lists its dependencies and the
versions it asks for, and they are followed from entry to entry: a named package pins a co-move, and
that co-move's entry may pin the next. They are read where a lockfile carries them, npm's
package-lock.json and npm-shrinkwrap.json, whose entries hold a dependencies map. A lockfile format
that carries no such map gives a co-move or a removal no evidence, so it stays refused, never allowed
by a shared name between a package and a scope of the same spelling. Every move stays within the
level and on the same registry host.

Everything else is refused, with the reason naming what was not expected: a package the diff adds, a
package it moves that nothing pins exactly (a transitive dependency asked for by a range), a version
neither the text nor a pin names, a removal nothing accounts for, another registry host, a package
newly marked to run an install script.
The formats read are npm's (package.json, package-lock.json, npm-shrinkwrap.json), yarn.lock, Python's
(pyproject.toml, requirements*.txt, uv.lock, poetry.lock, pdm.lock), Cargo's, go.mod and composer's;
a lockfile in another format contributes nothing, so for it the text is the only check. A version is
read as a semantic version: a change of the first number is major, of the second minor, of anything
after patch; a 0.x version counts its second number as major, since that is where such a release
puts its breaking changes. A bump that cannot be read (no "from A to B", a version that is not numbers, a move
backwards) is refused, because the reader does not know what it would be merging. A workflow file, a
Dockerfile or any source file in the change is refused too: those run code, a manifest only names it.

Three more readings a caller can make before it merges, each pure, with what it reads handed in.
`commits_refusal` says whether every commit of the pull request is the updater's own: the author of
the pull request only opened it, and anyone who can push to its branch can add to it afterwards.
`age` says whether the versions the update lands on have been published for some days, from each
registry's own record of the time (`published`), and answers unknown when that cannot be read. Unknown
is never old enough. `fixes` names the open security alerts the update closes, with their severity.
`age` and `published` take the request as a function, so a caller chooses the network and a test needs
none. `registry_fetch` is that function over HTTPS with the standard library.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import json
import posixpath
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, NamedTuple, Optional, Sequence

LEVELS = ("patch", "minor", "major")

#: files a package manager writes: a change here is a pinned version moving
LOCKFILES = frozenset({
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb",
    "poetry.lock", "uv.lock", "Pipfile.lock", "pdm.lock", "Cargo.lock", "go.sum", "Gemfile.lock",
    "composer.lock", "mix.lock", "pubspec.lock", "packages.lock.json", "gradle.lockfile", "flake.lock",
})
#: files a person writes to name dependencies: a bump edits a version in them
MANIFESTS = frozenset({
    "package.json", "pyproject.toml", "Pipfile", "Cargo.toml", "go.mod", "Gemfile", "composer.json",
    "mix.exs", "pubspec.yaml", "setup.cfg", "build.gradle", "build.gradle.kts", "libs.versions.toml",
})
REQUIREMENTS = re.compile(r"^requirements[\w.-]*\.txt$")

_VERSION = r"v?(\d+(?:\.\d+)*(?:[-+][0-9A-Za-z.-]+)?)"
#: "bump X from A to B" (a title), "Bumps [X](url) from A to B." and "Updates `X` from A to B" (a body)
BUMP = re.compile(r"\b(?:bumps?|updates?)\s+\[?`?(?P<name>[^\s`\[\]()]+)`?\]?(?:\([^)]*\))?"
                  r"\s+from\s+`?" + _VERSION.replace("(", "(?P<old>", 1) + r"`?\s+to\s+`?"
                  + _VERSION.replace("(", "(?P<new>", 1) + "`?", re.IGNORECASE)


class Bump(NamedTuple):
    name: str
    old: str
    new: str


class Verdict(NamedTuple):
    ok: bool
    reason: str
    level: str | None       # the largest move among the bumps, or None when one could not be read
    bumps: tuple[Bump, ...]
    #: the other copies of a named package the diff also moves, each by no larger a step than the text
    #: names. A caller that checks what it is about to merge (`age`, `fixes`) checks these too.
    copies: tuple[Bump, ...] = ()


def numbers(version: str) -> tuple[int, ...] | None:
    """The numeric parts of a version ("v4.0.3" is (4, 0, 3)), or None for anything else: a
    pre-release, a hash, a word."""
    v = version.strip().lstrip("vV")
    parts = v.split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def level(old: str, new: str) -> str | None:
    """How far a version moved: "major", "minor" or "patch", or None when the move cannot be read or
    goes backwards. A 0.x version's second number counts as major."""
    a, b = numbers(old), numbers(new)
    if a is None or b is None or b <= a:
        return None
    width = max(len(a), len(b))
    a += (0,) * (width - len(a))
    b += (0,) * (width - len(b))
    if a[0] != b[0]:
        return "major"
    if width > 1 and a[1] != b[1]:
        return "major" if a[0] == 0 else "minor"
    return "patch"


_FOLD = re.compile(r"<(?P<close>/?)details\b[^>]*>", re.IGNORECASE)


def own_words(body: str | None) -> str:
    """The body of a pull request without what it folds away in <details> blocks. An updater puts the
    updated package's release notes, changelog and commit list in those, and they are that package's
    authors' words, not the updater's: a line there such as "bump Y from 1.0.0 to 1.1.0" names nothing
    this pull request does. A block that is never closed hides everything after it."""
    out, depth, at = [], 0, 0
    text = body or ""
    for m in _FOLD.finditer(text):
        if depth == 0:
            out.append(text[at:m.start()])
        depth = max(depth - 1, 0) if m.group("close") else depth + 1
        at = m.end()
    if depth == 0:
        out.append(text[at:])
    return "".join(out)


def bumps(title: str | None, body: str | None) -> tuple[Bump, ...]:
    """Every "X from A to B" the title and the body's own words name (`own_words`), each once, in
    order of appearance."""
    seen: dict[Bump, None] = {}
    for text in (title or "", own_words(body)):
        for m in BUMP.finditer(text):
            seen.setdefault(Bump(m.group("name"), m.group("old"), m.group("new")), None)
    return tuple(seen)


def is_dependency_file(path: str) -> bool:
    name = posixpath.basename(path)
    return name in LOCKFILES or name in MANIFESTS or bool(REQUIREMENTS.match(name))


def other_files(paths) -> list[str]:
    """The changed files that are neither a lockfile nor a manifest."""
    return [p for p in paths if not is_dependency_file(p)]


#: the updaters whose pull requests a program may merge on its own, by the logins gh prints for them:
#: a GitHub App's login is `app/<slug>` on a pull request, the bot account's is `<slug>[bot]`. Named,
#: never "any bot": every App installed with pull-request write is a bot too, and a login starting
#: `app/` passed before, so such an App could name a harmless bump and point a lockfile elsewhere.
UPDATERS: tuple[str, ...] = ("app/dependabot", "dependabot[bot]", "app/renovate", "renovate[bot]")


def is_bot(author, bots: Sequence[str] = UPDATERS) -> bool:
    """Whether the author gh printed ({"login": ..., "is_bot": ...}) or a bare login is one of the
    named updaters. gh's own `is_bot` flag is not read: it is true for every GitHub App."""
    if isinstance(author, dict):
        author = author.get("login") or ""
    login = str(author or "")
    return login in bots


class Move(NamedTuple):
    """One package entry a manifest or lockfile changes in the diff: `old` is None when it is added,
    `new` when it is removed. `where` tells two copies of one package apart: the entry's own key in an
    npm lockfile ("node_modules/a/node_modules/b"), the name elsewhere."""
    file: str
    name: str
    old: str | None
    new: str | None
    where: str = ""


_DIFF_FILE = re.compile(r"^diff --git a/(?P<a>\S+) b/(?P<b>\S+)")
_SKIP = ("---", "+++", "@@", "index ", "new file", "deleted file", "similarity", "rename ", "old mode", "new mode")
_JSON_PAIR = re.compile(r'^[-+]\s*"(?P<name>[^"]+)":\s*"(?P<ver>[^"]*)",?\s*$')
_JSON_OBJ = re.compile(r'^[ +-]\s*"(?P<key>[^"]*)":\s*\{')
_JSON_NAME = re.compile(r'^[ +-]\s*"name":\s*"(?P<name>[^"]+)"')
_JSON_VERSION = re.compile(r'^[-+]\s*"version":\s*"(?P<ver>[^"]+)",?\s*$')
_TOML_INLINE = re.compile(r'^[-+]\s*"?(?P<name>[A-Za-z0-9_.\-]+)"?\s*=\s*\{[^}]*\bversion\s*=\s*"(?P<ver>[^"]+)"')
_TOML_PAIR = re.compile(r'^[-+]\s*"?(?P<name>[A-Za-z0-9_.\-]+)"?\s*=\s*"(?P<ver>[^"]*)"\s*(?:#.*)?$')
_TOML_NAME = re.compile(r'^[ +-]\s*name\s*=\s*"(?P<name>[^"]+)"')
_TOML_VERSION = re.compile(r'^[-+]\s*version\s*=\s*"(?P<ver>[^"]+)"')
_PEP508 = re.compile(r'^[-+]\s*"?(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(?:==|>=|~=|<=|!=|>|<)=?\s*(?P<ver>[^",;\s]+)')
_YARN_HEADER = re.compile(r'^[ +-]?"?(?P<name>@?[^@"\s]+)@')
_YARN_VERSION = re.compile(r'^[-+]\s+version\s+"(?P<ver>[^"]+)"')
_GOMOD = re.compile(r'^[-+]\s*(?P<name>[a-z0-9.\-]+\.[a-z]+/\S+)\s+(?P<ver>v\d\S*)')
_SPEC = re.compile(r"^\s*[\^~>=<!*\s]*v?\d")
#: JSON keys that open an object or name a value but are no package
_STRUCTURAL = frozenset({"", "dependencies", "devDependencies", "peerDependencies", "optionalDependencies",
                         "packages", "requires", "engines", "bin", "funding", "scripts", "overrides",
                         "resolutions", "require", "require-dev", "platform", "name", "version",
                         "description", "main", "module", "types", "license", "type", "private", "author",
                         "homepage", "repository", "exports", "files", "lockfileVersion"})
_TOML_STRUCTURAL = frozenset({"name", "version", "description", "readme", "license", "edition", "python",
                              "requires-python", "build-backend", "authors", "source", "checksum",
                              "resolution-markers", "requires-dist", "url", "hash", "size", "upload-time"})
#: the line that names where a package is fetched from, in an npm lockfile and in yarn.lock
_JSON_RESOLVED = re.compile(r'^(?P<sign>[-+])\s*"resolved":\s*"(?P<url>[^"]+)"')
_YARN_RESOLVED = re.compile(r'^(?P<sign>[-+])\s+resolved\s+"(?P<url>[^"]+)"')
#: a lifecycle script in a manifest, and the mark npm writes for a package that runs one
_INSTALL_KEY = re.compile(r'^\+\s*"(?P<key>preinstall|install|postinstall|prepare|prepublish'
                          r'|prepublishOnly|prepack|postpack|preuninstall|postuninstall)"\s*:')
_HAS_INSTALL = re.compile(r'^(?P<sign>[-+])\s*"hasInstallScript":\s*(?P<val>true|false)')


def _host(url: str | None) -> str | None:
    """The host of a URL ("https://registry.npmjs.org/x/-/x-1.0.0.tgz" is "registry.npmjs.org"),
    or None when there is no scheme and host to read."""
    m = re.match(r"[A-Za-z][A-Za-z0-9+.\-]*://([^/]+)", url or "")
    return m.group(1).lower() if m else None


def _canon(version: str) -> tuple[int, ...] | str:
    """A version in a form two spellings of the same release share. "v1.4.0", "1.4.0" and "1.4"
    all become (1, 4). A version that is not numbers keeps its cleaned string, so it only ever
    equals the same string."""
    n = numbers(version)
    if n is None:
        return clean_version(version)
    parts = list(n)
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _kind(path: str) -> str | None:
    """How a changed file's diff is read, or None for a format this does not read."""
    name = posixpath.basename(path)
    if name in ("package.json", "composer.json"):
        return "json-manifest"
    if name in ("package-lock.json", "npm-shrinkwrap.json", "composer.lock", "packages.lock.json"):
        return "json-lock"
    if name in ("pyproject.toml", "Cargo.toml", "Pipfile", "libs.versions.toml"):
        return "toml-manifest"
    if name in ("uv.lock", "poetry.lock", "Cargo.lock", "pdm.lock"):
        return "toml-lock"
    if REQUIREMENTS.match(name):
        return "requirements"
    if name == "yarn.lock":
        return "yarn"
    if name == "go.mod":
        return "gomod"
    return None


def clean_version(spec: str) -> str:
    """A version out of a range or pin: "^1.2.3" and ">= 1.2.3, <2" are 1.2.3."""
    s = re.sub(r"^[\^~>=<!=\s]*", "", (spec or "").strip())
    return re.split(r"[\s,]", s, maxsplit=1)[0] if s else s


#: the sub-blocks of an npm lockfile entry that pin the versions a package pulls in
DEP_SECTIONS = frozenset({"dependencies", "optionalDependencies", "peerDependencies"})


def _is_exact_version(spec: str) -> bool:
    """Whether a pin names one exact version, a full major.minor.patch with an optional prerelease or
    build ("16.4.5", "16.4.5-rc.1"), with or without the equals sign that says the same ("=16.4.5"). A
    shorter number is an npm X-range, not exact ("16" means 16.x.x and "16.4" means 16.4.x), and
    matters because _canon drops trailing zeros, so "16.4" would read as equal to a landing of 16.4.0.
    A caret, tilde, any other comparator or a wildcard is a range too."""
    return bool(re.fullmatch(r"=?\s*v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", (spec or "").strip()))


def moves(diff: str) -> tuple[Move, ...]:
    """Every package entry a manifest or lockfile moves, adds or removes in a unified diff (`gh pr
    diff`), for the formats _kind reads. Pure; a file in another format contributes nothing.

    A lockfile can hold several copies of one package, each its own entry, and each is its own Move.
    Read by name alone, the last copy in the file would stand for all of them and the others would
    never be looked at. An entry the diff removes in one place and adds in another under the same name
    (a copy the package manager moved up or down the tree) is one move, from the version removed to
    the version added."""
    slots: dict[tuple[str, str], list] = {}     # (file, where) -> [name, old, new]
    met: dict[tuple[str, str], int] = {}        # entry headers met so far that carry no key of their own

    def entry(file: str, key: str) -> str:
        """Where the lines after an entry header belong. An npm "node_modules/..." key is unique in its
        file. Any other header is counted, so a second entry of the same name is a second copy."""
        if "node_modules/" in key:
            return key
        n = met[(file, key)] = met.get((file, key), 0) + 1
        return key if n == 1 else f"{key} #{n}"

    def note(file: str, where: str, name: str, line: str, ver: str) -> None:
        slot = slots.setdefault((file, where), [name, None, None])
        slot[1 if line[0] == "-" else 2] = ver

    file = kind = current = where = None
    keyed = False       # whether this file's entries carry npm's own keys
    for line in diff.splitlines():
        m = _DIFF_FILE.match(line)
        if m:
            file, kind, current, where, keyed = m.group("b"), _kind(m.group("b")), None, None, False
            continue
        if not file or kind is None or line.startswith(_SKIP) or not line:
            continue
        if kind == "json-manifest":
            m = _JSON_PAIR.match(line)
            if m and m.group("name") not in _STRUCTURAL and _SPEC.match(m.group("ver")):
                note(file, m.group("name"), m.group("name"), line, m.group("ver"))
        elif kind == "json-lock":
            m = _JSON_OBJ.match(line)
            if m:
                key = m.group("key")
                if key not in _STRUCTURAL:
                    current, where = key.rsplit("node_modules/", 1)[-1], entry(file, key)
                    keyed = keyed or "node_modules/" in key
                continue
            m = _JSON_NAME.match(line)
            if m:
                # in an npm lockfile a name line renames the entry it sits in (an alias); in a lockfile
                # whose entries have no key of their own it is what opens the entry
                current = m.group("name")
                if not (keyed and where):
                    where = entry(file, current)
                continue
            m = _JSON_VERSION.match(line)
            if m and current:
                note(file, where or current, current, line, m.group("ver"))
        elif kind == "toml-manifest":
            m = _TOML_INLINE.match(line) or _TOML_PAIR.match(line) or _PEP508.match(line)
            if m and m.group("name") not in _TOML_STRUCTURAL and _SPEC.match(m.group("ver")):
                note(file, m.group("name"), m.group("name"), line, m.group("ver"))
        elif kind == "toml-lock":
            m = _TOML_NAME.match(line)
            if m:
                current, where = m.group("name"), entry(file, m.group("name"))
                continue
            m = _TOML_VERSION.match(line)
            if m and current:
                note(file, where or current, current, line, m.group("ver"))
        elif kind == "requirements":
            m = _PEP508.match(line)
            if m:
                note(file, m.group("name"), m.group("name"), line, m.group("ver"))
        elif kind == "yarn":
            if line[1:2] not in (" ", "\t") and line.rstrip().endswith(":"):
                m = _YARN_HEADER.match(line)
                current = m.group("name") if m else None
                where = entry(file, current) if current else None
                continue
            m = _YARN_VERSION.match(line)
            if m and current:
                note(file, where or current, current, line, m.group("ver"))
        elif kind == "gomod":
            m = _GOMOD.match(line)
            if m:
                note(file, m.group("name"), m.group("name"), line, m.group("ver"))
    return tuple(_joined([Move(f, name, old, new, w) for (f, w), (name, old, new) in slots.items()]))


def _apart(old: str, new: str) -> int:
    """How far two versions are from each other, for choosing which removed entry an added one
    continues: 0 the same version, then a patch, a minor and a major step, then anything unreadable."""
    if _canon(old) == _canon(new):
        return 0
    lv = level(old, new)
    return 4 if lv is None else 1 + LEVELS.index(lv)


def _joined(found: list[Move]) -> list[Move]:
    """`found` with each entry the diff adds joined, as one move, to an entry of the same name it
    removes from the same file, the closest version first. What is left added or removed has no
    counterpart."""
    gone = [i for i, m in enumerate(found) if m.new is None and m.old is not None]
    taken: set[int] = set()
    out = list(found)
    for i, added in enumerate(found):
        if added.old is not None or added.new is None:
            continue
        best = None
        for j in gone:
            was = found[j]
            if j in taken or was.file != added.file or was.name.lower() != added.name.lower():
                continue
            rank = _apart(clean_version(was.old), clean_version(added.new))
            if best is None or rank < best[0]:
                best = (rank, j)
        if best is not None:
            taken.add(best[1])
            out[i] = Move(added.file, added.name, found[best[1]].old, added.new, added.where)
    return [m for i, m in enumerate(out) if i not in taken]


def _registry_hazard(diff: str) -> str | None:
    """A package the diff re-points to a different registry host, which a bump to a new version from
    the same registry never does. Reads the `resolved` line of an npm lockfile and of yarn.lock. A
    change of only the version in the URL keeps the host, so this fires only on a host that moved.
    The hosts are gathered for a package across all its copies in a file, so a second copy cannot
    stand in front of the first: a host the diff adds for a package must be one it removes for it."""
    host: dict[tuple[str, str], tuple[list, list]] = {}
    file = kind = current = None
    for line in diff.splitlines():
        m = _DIFF_FILE.match(line)
        if m:
            file, kind, current = m.group("b"), _kind(m.group("b")), None
            continue
        if not file or kind is None or line.startswith(_SKIP) or not line:
            continue
        if kind == "json-lock":
            m = _JSON_OBJ.match(line)
            if m:
                key = m.group("key")
                current = key.rsplit("node_modules/", 1)[-1] if key not in _STRUCTURAL else None
                continue
            m = _JSON_NAME.match(line)
            if m:
                current = m.group("name")
                continue
            m = _JSON_RESOLVED.match(line)
        elif kind == "yarn":
            if line[1:2] not in (" ", "\t") and line.rstrip().endswith(":"):
                mh = _YARN_HEADER.match(line)
                current = mh.group("name") if mh else None
                continue
            m = _YARN_RESOLVED.match(line)
        else:
            continue
        if m and current and _host(m.group("url")):
            side = host.setdefault((file, current), ([], []))[0 if m.group("sign") == "-" else 1]
            if _host(m.group("url")) not in side:
                side.append(_host(m.group("url")))
    for (file, name), (old, new) in host.items():
        other = [h for h in new if h not in old]
        if old and other:
            return f"the diff points {name} at {other[0]} instead of {' or '.join(old)} in {file}"
    return None


def _install_hazard(diff: str) -> str | None:
    """An install script the diff adds. In a manifest that is a lifecycle key under scripts
    (postinstall and the rest), which runs a command on install. In an npm lockfile it is a package
    newly marked hasInstallScript. A package that already ran one shows the mark on both sides of the
    diff, so only a mark the diff adds counts. The marks are counted for a package across all its
    copies in a file: more marks added than removed is a copy that newly runs a script."""
    had: dict[tuple[str, str], int] = {}
    gained: dict[tuple[str, str], int] = {}
    file = kind = current = None
    for line in diff.splitlines():
        m = _DIFF_FILE.match(line)
        if m:
            file, kind, current = m.group("b"), _kind(m.group("b")), None
            continue
        if not file or kind is None or line.startswith(_SKIP) or not line:
            continue
        if kind == "json-manifest":
            m = _INSTALL_KEY.match(line)
            if m:
                return f"the diff adds the install script {m.group('key')} in {file}"
        elif kind == "json-lock":
            m = _JSON_OBJ.match(line)
            if m:
                key = m.group("key")
                current = key.rsplit("node_modules/", 1)[-1] if key not in _STRUCTURAL else None
                continue
            m = _JSON_NAME.match(line)
            if m:
                current = m.group("name")
                continue
            m = _HAS_INSTALL.match(line)
            if m and current and m.group("val") == "true":
                side = had if m.group("sign") == "-" else gained
                side[(file, current)] = side.get((file, current), 0) + 1
    for (file, name), count in gained.items():
        if count > had.get((file, name), 0):
            return f"the diff marks {name} in {file} as running an install script"
    return None


class _Asks(NamedTuple):
    """What one npm-lockfile entry's own maps newly ask for and stop asking for in the diff, each a
    (package, spec) pair."""
    name: str
    added: list
    dropped: list


def _asks(diff: str) -> dict[tuple[str, str], _Asks]:
    """For each npm-lockfile entry the diff shows, by (file, entry key), what its dependencies,
    optionalDependencies and peerDependencies maps gain and lose. A co-move is expected only when an
    accounted-for entry gains a pin to exactly where it lands, a removal only when one stops asking for
    it. Reads package-lock.json and npm-shrinkwrap.json. A format without such a map yields nothing,
    so a co-move or a removal there carries no evidence and stays refused. `section` is dropped at
    every hunk boundary but the enclosing entry is carried across, so a line counts under the entry
    whose header the diff last showed, even when its map sits in a later hunk. That is sound because
    an npm entry's maps change only when its version does, and the version line follows the entry's
    header, so the header of any entry whose maps change is shown in the diff before them."""
    out: dict[tuple[str, str], _Asks] = {}
    file = kind = where = name = section = None
    for line in diff.splitlines():
        m = _DIFF_FILE.match(line)
        if m:
            file, kind, where, name, section = m.group("b"), _kind(m.group("b")), None, None, None
            continue
        if not file or kind != "json-lock" or not line:
            continue
        if line.startswith("@@"):
            section = None
            continue
        if line.startswith(_SKIP):
            continue
        m = _JSON_OBJ.match(line)
        if m:
            key = m.group("key")
            if key in DEP_SECTIONS:
                section = key
            elif "node_modules/" in key:
                where, name, section = key, key.rsplit("node_modules/", 1)[-1], None
            else:
                section = None
                if key in ("", "packages"):
                    where = name = None
            continue
        m = _JSON_NAME.match(line)
        if m:
            name, section = m.group("name"), None
            where = where or name
            continue
        if section in DEP_SECTIONS and where and line[:1] in "+-":
            m = _JSON_PAIR.match(line)
            if m and m.group("name") not in _STRUCTURAL and _SPEC.match(m.group("ver")):
                mine = out.setdefault((file, where), _Asks(name, [], []))
                (mine.added if line[0] == "+" else mine.dropped).append((m.group("name"), m.group("ver")))
    return out


def _lands_on(spec: str, new: str) -> bool:
    """Whether a pin is an exact version and names the version a package lands on."""
    return _is_exact_version(spec) and _canon(clean_version(spec)) == _canon(new)


def _step_refusal(mv: Move, old: str, new: str, up_to: str) -> str | None:
    """Why the size of a move refuses it, or None when it can be read and is within the level."""
    lv = level(old, new)
    if lv is None:
        return f"the move of {mv.name} from {old} to {new} in {mv.file} cannot be read"
    if LEVELS.index(lv) > LEVELS.index(up_to):
        return f"{lv} move in {mv.file}: {mv.name} {old} to {new} (allowed up to {up_to})"
    return None


def _comove_refusal(mv: Move, old: str, new: str, given: list, others: list) -> tuple[int, str]:
    """Why a co-moved package the text does not name is refused, and how close to the named update the
    reason sits (1 an accounted-for entry asks for it another way, 2 nothing asks for it, 3 only an
    entry that is itself not accounted for pins it). `given` are the (asker, spec) pins accounted-for
    entries gain for it, `others` the pins every other entry gains."""
    exact = [(asker, s) for asker, s in given if _is_exact_version(s)]
    if exact:
        where = " or ".join(dict.fromkeys(clean_version(s) for _, s in exact))
        return 1, f"the diff moves {mv.name} to {new} in {mv.file}, but {exact[0][0]} pins it to {where}"
    if given:
        where = " or ".join(dict.fromkeys(s for _, s in given))
        return 1, (f"the diff moves {mv.name} to {new} in {mv.file}, but {given[0][0]} pins it with the "
                   f"range {where} and not an exact version")
    plain = (f"the diff moves {mv.name} from {old} to {new} in {mv.file}, which the title and body "
             f"do not name")
    pinned = [asker for asker, s in others if _lands_on(s, new)]
    if pinned:
        return 3, f"{plain}, and only {pinned[0]}, itself not accounted for, pins it there"
    return 2, plain


def _diff_verdict(found: tuple[Bump, ...], diff: str, up_to: str) -> tuple[Optional[str], tuple, dict]:
    """Why the diff refuses the update, or None when every entry it changes is accounted for: named,
    another copy of a named package, a pinned co-move or a removal nothing asks for any more, each
    within the level, from the same registry, and the diff adds no install script. With None come the
    other copies it accepted and how many entries each way accounted for."""
    named_new: dict[str, set] = {}
    named_step: dict[str, str] = {}     # the largest step the text names for each package
    for b in found:
        key = b.name.lower()
        named_new.setdefault(key, set()).add(_canon(b.new))
        lv = level(b.old, b.new)
        if lv and LEVELS.index(lv) >= LEVELS.index(named_step.get(key, LEVELS[0])):
            named_step[key] = lv
    asks = _asks(diff)
    todo: list[tuple[Move, Optional[str], Optional[str]]] = []
    for mv in moves(diff):
        old = clean_version(mv.old) if mv.old is not None else None
        new = clean_version(mv.new) if mv.new is not None else None
        if old is not None and new is not None and old == new:
            continue
        todo.append((mv, old, new))
    ok: dict[int, str] = {}                 # the entries accounted for, and how
    no: dict[int, tuple[int, str]] = {}     # the rest: how close to the named update, and why

    # a package the text names, landing on the version the text names
    for i, (mv, old, new) in enumerate(todo):
        key = mv.name.lower()
        if old is None or new is None or key not in named_new:
            continue
        why = _step_refusal(mv, old, new, up_to)
        if why:
            no[i] = (0, why)
        elif _canon(new) in named_new[key]:
            ok[i] = "named"
    # another copy of a named package, moving by no larger a step than the text names for it
    landed = {(todo[i][0].file, todo[i][0].name.lower()) for i in ok}
    for i, (mv, old, new) in enumerate(todo):
        key = mv.name.lower()
        if i in ok or i in no or old is None or new is None or key not in named_new:
            continue
        lv = level(old, new)
        if (mv.file, key) not in landed:
            want = " or ".join(dict.fromkeys(b.new for b in found if b.name.lower() == key))
            no[i] = (0, f"the diff moves {mv.name} to {new} in {mv.file}, but the title and body name {want}")
        elif key in named_step and LEVELS.index(lv) <= LEVELS.index(named_step[key]):
            ok[i] = "copy"
        else:
            no[i] = (0, f"the diff also moves another copy of {mv.name} from {old} to {new} in {mv.file}, "
                        f"a {lv} step where the title and body name a {named_step.get(key, 'smaller')} step")
    # what the accounted-for entries themselves ask for, followed from entry to entry until nothing new
    asked_anew = {(f, dep.lower()) for (f, _), a in asks.items() for dep, _ in a.added}
    given: dict[tuple[str, str], list] = {}
    dropped: set[tuple[str, str]] = set()
    read: set[int] = set()
    grew = True
    while grew:
        grew = False
        for i in list(ok):
            if i in read:
                continue
            read.add(i)
            mine = asks.get((todo[i][0].file, todo[i][0].where))
            if mine:
                for dep, spec in mine.added:
                    given.setdefault((todo[i][0].file, dep.lower()), []).append((mine.name, spec))
                dropped.update((todo[i][0].file, dep.lower()) for dep, _ in mine.dropped)
        for i, (mv, old, new) in enumerate(todo):
            key = mv.name.lower()
            if i in ok or i in no:
                continue
            if old is not None and new is not None and key not in named_new:
                if any(_lands_on(s, new) for _, s in given.get((mv.file, key), [])):
                    why = _step_refusal(mv, old, new, up_to)
                    if why:
                        no[i] = (1, why)
                    else:
                        ok[i], grew = "pinned", True
            elif new is None and (mv.file, key) in dropped and (mv.file, key) not in asked_anew:
                ok[i], grew = "dropped", True
    # the reason for each entry nothing accounted for
    for i, (mv, old, new) in enumerate(todo):
        key = mv.name.lower()
        if i in ok or i in no:
            continue
        if old is None:
            no[i] = (2, f"the diff adds {mv.name} {new} in {mv.file}")
        elif new is None:
            anew = [a.name for (f, _), a in asks.items() if f == mv.file
                    and any(dep.lower() == key for dep, _ in a.added)]
            lost = [a.name for (f, _), a in asks.items() if f == mv.file
                    and any(dep.lower() == key for dep, _ in a.dropped)]
            if anew:
                no[i] = (2, f"the diff removes {mv.name} from {mv.file} while {anew[0]} newly asks for it")
            elif lost:
                no[i] = (3, f"the diff removes {mv.name} from {mv.file}, and only {lost[0]}, itself not "
                            f"accounted for, stops asking for it")
            else:
                no[i] = (2, f"the diff removes {mv.name} from {mv.file}, and no package the update moves "
                            f"stops asking for it")
        else:
            mine = given.get((mv.file, key), [])
            others = [(a.name, spec) for (f, _), a in asks.items() if f == mv.file
                      for dep, spec in a.added if dep.lower() == key and (a.name, spec) not in mine]
            no[i] = _comove_refusal(mv, old, new, mine, others)
    if no:
        _, first = min((rank, i) for i, (rank, _) in no.items())
        more = len(no) - 1
        return (no[first][1] + (f", and {more} more of its changes are not accounted for" if more else ""),
                (), {})
    hazard = _registry_hazard(diff) or _install_hazard(diff)
    if hazard:
        return hazard, (), {}
    how: dict[str, int] = {}
    for kind in ok.values():
        how[kind] = how.get(kind, 0) + 1
    copies = tuple(Bump(todo[i][0].name, todo[i][1], todo[i][2]) for i in sorted(ok) if ok[i] == "copy")
    return None, copies, how


def review(title: str | None, body: str | None, files, author=None, *, up_to: str = "minor",
           bots_only: bool = True, diff: str | None = None, bots: Sequence[str] = UPDATERS) -> Verdict:
    """Pure. Whether this pull request is a dependency update a program may merge on its own, and
    why not when it is not. `files` are the changed paths; `up_to` is the largest move allowed;
    `diff` is the pull request's unified diff, read when given (moves); `bots` the updaters."""
    if up_to not in LEVELS:
        return Verdict(False, f"the level is one of {', '.join(LEVELS)}, not {up_to!r}", None, ())
    found = bumps(title, body)
    if bots_only and not is_bot(author, bots):
        who = author.get("login") if isinstance(author, dict) else author
        return Verdict(False, f"opened by {who or 'an unknown author'}, not by a bot", None, found)
    others = other_files(files)
    if others:
        return Verdict(False, "changes files that are not lockfiles or manifests: " + ", ".join(others[:5])
                       + (f" and {len(others) - 5} more" if len(others) > 5 else ""), None, found)
    if not found:
        return Verdict(False, "no version bump could be read from the title or body", None, ())
    worst = None
    for b in found:
        lv = level(b.old, b.new)
        if lv is None:
            return Verdict(False, f"the move of {b.name} from {b.old} to {b.new} cannot be read", None, found)
        if worst is None or LEVELS.index(lv) > LEVELS.index(worst):
            worst = lv
    if LEVELS.index(worst) > LEVELS.index(up_to):
        over = [b for b in found if level(b.old, b.new) == worst]
        return Verdict(False, f"{worst} bump: " + ", ".join(f"{b.name} {b.old} to {b.new}" for b in over)
                       + f" (allowed up to {up_to})", worst, found)
    copies: tuple = ()
    also = ""
    if diff is not None:
        why, copies, how = _diff_verdict(found, diff, up_to)
        if why:
            return Verdict(False, why, worst, found)
        rest = [f"{how[kind]} {words}" for kind, words in (
            ("copy", "another copy of a named package"), ("pinned", "pinned to an exact version"),
            ("dropped", "no longer asked for")) if how.get(kind)]
        also = (", and what else the diff changes is what the update itself asks for (" + ", ".join(rest) + ")"
                if rest else ", and the diff moves nothing else")
    return Verdict(True, f"a bot's {worst} bump of " + ", ".join(b.name for b in found)
                   + ", touching only lockfiles and manifests" + also, worst, found, copies)


# ---- three more readings a caller can make before it merges ----

def commits_refusal(commits, bots: Sequence[str] = UPDATERS, *, signed: bool = True) -> str | None:
    """Pure. Why the commits of a pull request are not all an updater's own, or None when they are.
    `commits` is the list GitHub's REST API gives for a pull request (GET
    /repos/{owner}/{repo}/pulls/{number}/commits).

    The author of a pull request is who opened it. Anyone who can push to its branch can add a commit
    afterwards, and the diff then carries a change the updater never made. A commit is the updater's
    when GitHub attributes it to one of `bots` and, with `signed`, GitHub verified its signature. The
    author of a commit is a name and an address anyone can write. The verified signature of a commit
    GitHub made for the updater is not. A list that is empty or is no list is refused: nothing was
    read, so nothing is known."""
    if not isinstance(commits, (list, tuple)) or not commits:
        return "the pull request's commits could not be read"
    for c in commits:
        if not isinstance(c, dict):
            return "the pull request's commits could not be read"
        sha = str(c.get("sha") or "")[:9] or "one commit"
        login = (c.get("author") or {}).get("login") if isinstance(c.get("author"), dict) else None
        if not is_bot(login, bots):
            return f"commit {sha} is by {login or 'an author GitHub does not know'}, not by the bot"
        mark = ((c.get("commit") or {}).get("verification") or {}) if isinstance(c.get("commit"), dict) else {}
        if signed and mark.get("verified") is not True:
            return f"commit {sha} carries the bot's name but no signature GitHub verified"
    return None


_NPM_FILES = frozenset({"package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock",
                        "pnpm-lock.yaml", "bun.lock", "bun.lockb"})
_PYPI_FILES = frozenset({"pyproject.toml", "Pipfile", "Pipfile.lock", "setup.cfg", "poetry.lock", "uv.lock",
                         "pdm.lock"})


def ecosystem(path: str) -> str | None:
    """The registry a changed file's packages come from ("npm", "pypi", "cargo" or "go"), or None for
    a file whose registry `published` does not read."""
    name = posixpath.basename(path)
    if name in _NPM_FILES:
        return "npm"
    if name in _PYPI_FILES or REQUIREMENTS.match(name):
        return "pypi"
    if name in ("Cargo.toml", "Cargo.lock"):
        return "cargo"
    if name in ("go.mod", "go.sum"):
        return "go"
    return None


_PACKAGE_NAME = re.compile(r"@?[A-Za-z0-9][A-Za-z0-9._~\-]*(?:/[A-Za-z0-9][A-Za-z0-9._~\-]*)*")
_STAMP = re.compile(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.\d+)?\s*(Z|[+-]\d\d:?\d\d)?")


def _stamp(text) -> Optional[dt.datetime]:
    """A registry's timestamp ("2024-05-29T15:37:47.027275Z") as a time in UTC, or None. A stamp that
    names no zone is read as UTC, which is what the registries write."""
    m = _STAMP.search(str(text or ""))
    if not m:
        return None
    try:
        at = dt.datetime(*(int(m.group(i)) for i in range(1, 7)), tzinfo=dt.timezone.utc)
    except ValueError:
        return None
    zone = m.group(7)
    if zone and zone != "Z":
        sign = 1 if zone[0] == "+" else -1
        at -= sign * dt.timedelta(hours=int(zone[1:3]), minutes=int(zone[-2:]))
    return at


def _header(headers, name: str) -> str | None:
    for key, value in (headers or {}).items():
        if str(key).lower() == name:
            return value
    return None


def published(eco: str, name: str, version: str, fetch: Callable) -> Optional[dt.datetime]:
    """When the registry `eco` ("npm", "pypi", "cargo", "go") made `version` of `name` available, in
    UTC, or None when it cannot be read: a registry this does not know, a name that is not a package
    name, no answer, or an answer without the time.

    `fetch(url, method)` makes one request and returns (headers, body text) for a 200, and returns
    None or raises for anything else. `method` is "GET" or "HEAD". The caller owns the network, the
    timeout and the user agent a registry may ask for. One request per call:

    - pypi, cargo and go each have a small document for one version that carries the time (the
      earliest upload on PyPI, `created_at` on crates.io, `Time` at the Go module proxy).
    - npm's only document with publish times is the whole package's, which is megabytes for a package
      with many versions, so this asks for the headers of the version's tarball and reads
      Last-Modified. A tarball never changes after it is published, but the registry may store the
      file again later, so that time is the moment of publishing or later, never earlier. It can make
      a version look younger than it is and never older, which is the safe side for "old enough"."""
    version = str(version or "").strip().lstrip("vV")
    if not version or not re.fullmatch(r"[0-9A-Za-z.+\-]+", version) or not _PACKAGE_NAME.fullmatch(name or ""):
        return None
    quoted = urllib.parse.quote(name, safe="@/")
    try:
        if eco == "npm":
            got = fetch(f"https://registry.npmjs.org/{quoted}/-/{quoted.rsplit('/', 1)[-1]}-{version}.tgz", "HEAD")
            stamp = _header(got[0], "last-modified") if got else None
            at = email.utils.parsedate_to_datetime(stamp) if stamp else None
            return None if at is None else (at if at.tzinfo else at.replace(tzinfo=dt.timezone.utc))
        if eco == "pypi":
            got = fetch(f"https://pypi.org/pypi/{quoted}/{version}/json", "GET")
            times = [_stamp(u.get("upload_time_iso_8601")) for u in json.loads(got[1])["urls"]] if got else []
            return min((t for t in times if t), default=None)
        if eco == "cargo":
            got = fetch(f"https://crates.io/api/v1/crates/{quoted}/{version}", "GET")
            return _stamp(json.loads(got[1])["version"]["created_at"]) if got else None
        if eco == "go":
            module = re.sub(r"[A-Z]", lambda m: "!" + m.group(0).lower(), quoted)
            got = fetch(f"https://proxy.golang.org/{module}/@v/v{version}.info", "GET")
            return _stamp(json.loads(got[1])["Time"]) if got else None
    except Exception:   # noqa: BLE001 - whatever the fetch or the answer did, the time is not known
        return None
    return None


def registry_fetch(url: str, method: str = "GET", *, timeout: float = 20.0, agent: str = "claude-ops",
                   limit: int = 4_000_000) -> Optional[tuple[dict, str]]:
    """A `fetch` for `published` and `age`: one request, with (headers, body text) for a 200 and None
    for any other status. A registry that cannot be reached in `timeout` seconds raises, which
    `published` reads as not known. `agent` is the User-Agent, which crates.io asks every client to
    send. A HEAD request reads no body, and a GET reads at most `limit` bytes of one."""
    request = urllib.request.Request(url, method=method, headers={"User-Agent": agent, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:    # noqa: S310 - the caller names the URL
            if answer.status != 200:
                return None
            body = b"" if method == "HEAD" else answer.read(limit)
            return dict(answer.headers.items()), body.decode("utf-8", "replace")
    except urllib.error.HTTPError:
        return None


class Age(NamedTuple):
    """Whether the versions an update lands on have been out long enough. `ok` is True when every one
    has, False when one is younger, None when one could not be read. None is unknown, and unknown is
    never old enough: a caller merges on True only. `ready` is when the youngest becomes old enough,
    when that is known."""
    ok: Optional[bool]
    reason: str
    ready: Optional[dt.datetime] = None


def age(landed: Sequence[Bump], files, fetch: Callable, *, days: float, now: dt.datetime) -> Age:
    """Whether every version in `landed` (a verdict's `bumps` and `copies`) was published at least
    `days` days before `now`, by the registry the changed `files` belong to. `fetch` is `published`'s.

    A version published and found bad is usually pulled or replaced within days, so an update that
    waits is one fewer chance to merge it. One request for each distinct version, and none once one of
    them cannot be read."""
    ecos = sorted({e for e in (ecosystem(p) for p in files or ()) if e})
    if len(ecos) != 1:
        return Age(None, "the changed files do not name one registry to ask when the versions were published"
                   + (f" ({', '.join(ecos)})" if ecos else ""))
    if not landed:
        return Age(None, "no version was read whose age could be asked")
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    youngest = None
    for name, new in dict.fromkeys((b.name, b.new) for b in landed):
        at = published(ecos[0], name, new, fetch)
        if at is None:
            return Age(None, f"the {ecos[0]} registry did not say when {name} {new} was published")
        if youngest is None or at > youngest[0]:
            youngest = (at, name, new)
    at, name, new = youngest
    ready = at + dt.timedelta(days=days)
    out = max((now - at).total_seconds(), 0) / 86400
    said = f"{name} {new} was published on {at:%Y-%m-%d}, {out:.1f} days ago"
    if now >= ready:
        return Age(True, said, ready)
    return Age(False, f"{said}, and it is merged once it is {days:g} days old", ready)


#: an advisory's severities, the worst first
SEVERITIES = ("critical", "high", "medium", "low")


class Fix(NamedTuple):
    """An open security alert an update closes."""
    package: str
    severity: str       # one of SEVERITIES, as the advisory rates it, or "" when it does not say
    summary: str        # the advisory's own line
    advisory: str       # its id, "GHSA-..."


def fixes(landed: Sequence[Bump], files, alerts) -> tuple[Fix, ...]:
    """Pure. The open security alerts an update closes, the most severe first. `landed` is a verdict's
    `bumps` and `copies`, `files` the changed paths, `alerts` the list GitHub's REST API gives for a
    repository (GET /repos/{owner}/{repo}/dependabot/alerts?state=open).

    An alert is closed by a move of the package it names, in the folder of the manifest it names, from
    a version below its first patched version to that version or above. One advisory can hold several
    alerts, one for each version line it patched, and each is matched by the copy on its own line."""
    folders = {posixpath.dirname(p) for p in files or ()}
    out: dict[tuple[str, str], Fix] = {}
    for alert in alerts or ():
        if not isinstance(alert, dict) or (alert.get("state") or "open") != "open":
            continue
        dep = alert.get("dependency") or {}
        hole = alert.get("security_vulnerability") or {}
        note = alert.get("security_advisory") or {}
        name = str((dep.get("package") or {}).get("name") or "").lower()
        patched = numbers(str((hole.get("first_patched_version") or {}).get("identifier") or ""))
        if not name or patched is None or posixpath.dirname(str(dep.get("manifest_path") or "")) not in folders:
            continue
        for b in landed:
            old, new = numbers(clean_version(b.old)), numbers(clean_version(b.new))
            if b.name.lower() == name and old is not None and new is not None and old < patched <= new:
                fix = Fix(b.name, str(note.get("severity") or hole.get("severity") or "").lower(),
                          " ".join(str(note.get("summary") or "").split()), str(note.get("ghsa_id") or ""))
                out.setdefault((name, fix.advisory or fix.summary), fix)
    rank = {s: i for i, s in enumerate(SEVERITIES)}
    return tuple(sorted(out.values(), key=lambda f: rank.get(f.severity, len(SEVERITIES))))


def review_pr(pr: dict, *, up_to: str = "minor", bots_only: bool = True, diff: str | None = None,
              bots: Sequence[str] = UPDATERS) -> Verdict:
    """`review` over a pull request as `gh pr view --json title,body,author,files` prints it, with
    `diff` as `gh pr diff` prints it."""
    files = [f.get("path", "") for f in (pr.get("files") or []) if isinstance(f, dict)]
    return review(pr.get("title"), pr.get("body"), files, pr.get("author"), up_to=up_to,
                  bots_only=bots_only, diff=diff, bots=bots)
