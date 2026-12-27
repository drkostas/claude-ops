"""A change says what it does in a file of its own, never in CHANGELOG.md, which only a release writes.

When every pull request writes its line at the top of one CHANGELOG.md, of two open ones the second to merge always
conflicts, and each conflict costs a merge and a full run of the checks. With one small file for each change in
`changelog.d` no two write the same line, and `towncrier build` gathers the files into the new version's section.
This is the check that keeps a repository to it. It needs git alone.

    claude-ops changelog-files origin/main      # a pull request against main: 0 when it has what it needs, 1 with what to do
    claude-ops changelog-files --tag            # the commit a version is released from has gathered every file
    claude-ops changelog-files --setup          # write changelog.d/README.md, the template and the settings to paste

A pull request that changes a path under `--code` (src/ unless given) adds a file, for example
`changelog.d/+retry-on-timeout.change.md`. One that changes the version (in `--version-file`, pyproject.toml unless
given) is the release, and is refused while a file still waits. An older line of CHANGELOG.md may be corrected
anywhere, a new one may not. A base git does not know is refused rather than passed.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

FOLDER, CHANGELOG = "changelog.d", "CHANGELOG.md"
#: a name towncrier reads with the settings below, and the two files that are no change
NAME = re.compile(rf"^{re.escape(FOLDER)}/\+[A-Za-z0-9._-]+\.change\.md$")
OWN = {f"{FOLDER}/README.md", f"{FOLDER}/_template.md"}
EXAMPLE = f"{FOLDER}/+a-few-words.change.md"
#: pyproject.toml's `version = "1.2.0"` and package.json's `"version": "1.2.0"`
VERSION = re.compile(r"""^\s*"?version"?\s*[=:]\s*["']([^"']+)["']""", re.M)

README = """\
# One file for each change

A change to the package adds one file here, named after what it does, for example `+retry-on-timeout.change.md`. The `+` and the `.change.md` are fixed, the words between them are yours. The file holds the line a user of the package reads in CHANGELOG.md, without the leading dash.

So two open pull requests never write the same line of one file. CHANGELOG.md itself is written only when a version is released, by `towncrier build --yes --version <version>`, which gathers these files and deletes them.
"""
TEMPLATE = """\
{% for section in sections.values() %}
{% for texts in section.values() %}
{% for text in texts %}
- {{ text }}
{% endfor %}
{% endfor %}
{% endfor %}
"""
START = "<!-- towncrier release notes start -->"
SETTINGS = f"""\
[tool.towncrier]
# one file for each change, gathered into {CHANGELOG} when a version is released ({FOLDER}/README.md)
directory = "{FOLDER}"
filename = "{CHANGELOG}"
template = "{FOLDER}/_template.md"
start_string = "{START}\\n"
title_format = "## {{version}}"
underlines = ["", "", ""]
wrap = false

[[tool.towncrier.type]]
directory = "change"
name = "Changes"
showcontent = true
"""


class Refused(Exception):
    """What the change lacks and what to do about it, in words."""


def _git(repo: str, *args: str) -> str:
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if r.returncode:
        raise Refused(f"git {args[0]} failed, so nothing was checked: {(r.stderr.strip() or 'no reason given').splitlines()[-1]}")
    return r.stdout


def _at(repo: str, ref: str, path: str) -> str:
    """The file as the commit holds it, or nothing when it holds none."""
    r = subprocess.run(["git", "-C", repo, "show", f"{ref}:{path}"], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def _files(repo: str) -> list[str]:
    return _git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", f"{FOLDER}/").strip("\0").split("\0")


def gathered(repo: str = ".") -> None:
    """Refused unless every change of the commit checked out is in the changelog under a version."""
    waiting = [f for f in _files(repo) if NAME.match(f)]
    if waiting:
        raise Refused("\n".join([f"These files are not in {CHANGELOG} yet:", *waiting,
                                 "Run towncrier build --yes --version <the new version> in the release pull request."]))
    if re.search(r"^## \[?unreleased", _at(repo, "HEAD", CHANGELOG), re.M | re.I):
        raise Refused(f"{CHANGELOG} still has an Unreleased heading. Its lines belong to this version, so remove the heading.")


def check(base: str, repo: str = ".", code: tuple[str, ...] = ("src/",), version_file: str = "pyproject.toml") -> str:
    """What the pull request from `base` to the commit checked out is, or Refused with what it lacks."""
    start = _git(repo, "merge-base", base, "HEAD").strip()
    changed = [ln.split("\t") for ln in _git(repo, "diff", "--no-renames", "--name-status", start, "HEAD").splitlines()]
    before, now = (VERSION.search(_at(repo, ref, version_file)) for ref in (start, "HEAD"))
    if now and (before is None or before[1] != now[1]):
        gathered(repo)
        return f"a release of {now[1]}, and every change is in {CHANGELOG}"
    entries = [len(re.findall(r"^[-*] ", _at(repo, ref, CHANGELOG), re.M)) for ref in (start, "HEAD")]
    if entries[1] > entries[0]:
        raise Refused(f"Please write this line in a file of its own, for example {EXAMPLE}.\n"
                      f"{CHANGELOG} is written only when a version is released.")
    odd = [f for f in _files(repo) if f and f not in OWN and not NAME.match(f)]
    if odd:
        raise Refused("\n".join(["This name is not one the release reads:", *odd, f"Please name it {EXAMPLE}."]))
    if any(f.startswith(code) for _, f in changed) and not any(s in "AM" and NAME.match(f) for s, f in changed):
        raise Refused(f"This changes the package and does not say what a user gets.\nPlease add {EXAMPLE} with that line.")
    return "the changelog has what it needs"


def setup(repo: str = ".") -> str:
    """Write the folder's own two files, never over one that is there, and return the settings to paste."""
    folder = Path(repo) / FOLDER
    folder.mkdir(exist_ok=True)
    for name, text in (("README.md", README), ("_template.md", TEMPLATE)):
        if not (folder / name).exists():
            (folder / name).write_text(text)
    return f"{SETTINGS}\n# and this line in {CHANGELOG}, under its title\n# {START}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops changelog-files", description=(
        f"Check that a pull request says what it changes in a file of its own in {FOLDER}, and that a release gathered them all."))
    ap.add_argument("base", nargs="?", help="what the pull request merges into, such as origin/main")
    ap.add_argument("--tag", action="store_true", help="the commit checked out is about to be released")
    ap.add_argument("--setup", action="store_true", help=f"write {FOLDER}'s own files and print the settings to paste")
    ap.add_argument("--code", action="append", help="a path whose change needs a file, src/ unless given (repeatable)")
    ap.add_argument("--version-file", default="pyproject.toml", help="the file that holds the version")
    ap.add_argument("--repo", default=".")
    args = ap.parse_args(argv)
    if sum((args.base is not None, args.tag, args.setup)) != 1:
        ap.error("give a base, --tag or --setup")
    try:
        if args.setup:
            print(setup(args.repo))
        elif args.tag:
            gathered(args.repo)
            print(f"every change is in {CHANGELOG}")
        else:
            print(check(args.base, args.repo, tuple(args.code or ("src/",)), args.version_file))
    except Refused as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
