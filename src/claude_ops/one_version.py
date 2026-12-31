"""one_version: a running program keeps the version of the code it began with, while its checkout moves to a new one.

A program that runs from a git checkout loads some modules late, inside a function. When a deployment moves the checkout
in between, the late module is new and the ones it meets are old, so a name is missing on one side and the program fails
at a place where neither version has a fault. The next run is whole again, which makes such a failure hard to explain.

`keep("mypackage")`, called first in the package's own `__init__.py`, closes that. Each module of the package that loads
afterwards is looked at once. A file that was written after the program began is not taken as it stands on the disk. Its
text comes from git, at the commit the checkout was on when the program began. A file that did not change costs one look
at its time. When git cannot give the text, the new file is loaded and one line on standard error says so.

It does nothing unless the checkout is on a detached commit, the usual state of a checkout that a deployment moves. A
branch is where somebody edits, and an edit is meant to be loaded.

Not covered are files that are no Python modules, and another program that this one starts, which begins with the new
version. git writes the files of a move first and the new commit last, and it holds a lock while it writes. A program that
starts under that lock takes every file written since the lock from the commit it finds. Only the instant between the end
of the lock and the new commit is left, in which a program can still take new files for the old commit.

A hook that starts for every command imports this, so it loads nothing that such a program does not have already (no pathlib).
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import re
import subprocess
import sys
import time

_COMMIT = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
GIT_TIMEOUT_S = 60
#: a lock older than this was left by a git that died, and says nothing about a move
LOCK_MAX_S = 300


def _read(*parts: str | os.PathLike) -> str:
    with open(os.path.join(*parts)) as f:
        return f.read()


def _state_of(root: os.PathLike | str) -> str:
    """The folder in which git keeps the state of this checkout."""
    git = os.path.join(root, ".git")
    if os.path.isfile(git):                            # a linked worktree says where its own state is
        git = os.path.join(root, _read(git).partition("gitdir:")[2].strip())
    return git


def detached_commit(root: os.PathLike | str) -> str | None:
    """The commit a checkout is on when it is on no branch, or None. It reads two small files and starts no program."""
    try:
        head = _read(_state_of(root), "HEAD").strip()
    except OSError:
        return None
    return head if _COMMIT.fullmatch(head) else None


def moving_since(root: os.PathLike | str) -> float | None:
    """When the git that changes this checkout now took its lock, or None when none does."""
    try:
        st = os.stat(os.path.join(_state_of(root), "index.lock"))
    except OSError:
        return None
    since = min(st.st_mtime, getattr(st, "st_birthtime", st.st_mtime))     # git writes into the lock at its end
    return since if time.time() - since < LOCK_MAX_S else None


def _checkout_of(folder: str) -> str | None:
    while not os.path.exists(os.path.join(folder, ".git")):
        folder, below = os.path.dirname(folder), folder
        if folder == below:
            return None
    return folder


class _Text(importlib.machinery.SourceFileLoader):
    """Loads a module from a text it is given, under the name of its file, and writes no compiled copy of it."""

    def __init__(self, name: str, path: str, text: bytes):
        super().__init__(name, path)
        self._text = text

    def get_data(self, path):
        return self._text if path == self.path else super().get_data(path)

    def path_stats(self, path):
        raise OSError("the text comes from a commit, so no compiled copy on the disk belongs to it")


class Keeper:
    """Finds the modules of one package at one commit of its checkout (a finder for sys.meta_path)."""

    def __init__(self, package: str, root: str, commit: str, began: float, env: dict | None = None,
                 git_s: float = GIT_TIMEOUT_S):
        self.package, self.root, self.commit, self.began, self.env = package, root, commit, began, env
        self.git_s = git_s                             # what is left of the seconds git may take for all files together

    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition(".")[0] != self.package:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is not None and spec.origin is not None:
            try:
                if not spec.origin.endswith(".py") or os.stat(spec.origin).st_mtime <= self.began:
                    return spec
            except OSError:
                pass                                   # taken away between the two looks
        last, silent = fullname.rpartition(".")[2], ""
        for folder in path or ():
            for file, inside in ((os.path.join(folder, last, "__init__.py"), [os.path.join(folder, last)]),
                                 (os.path.join(folder, f"{last}.py"), None)):
                text, why = self._at_commit(file)
                if text is not None:
                    return importlib.util.spec_from_file_location(
                        fullname, file, loader=_Text(fullname, file, text), submodule_search_locations=inside)
                if spec is not None and file == spec.origin:
                    silent = why
        if spec is not None:                           # one line, because what fails next would name neither version
            print(f"one_version: {fullname} was written after this program began, and git did not give its text at "
                  f"{self.commit[:12]} ({silent or 'no such file'}), so the new file is loaded", file=sys.stderr)
        return spec

    def _at_commit(self, file: str) -> tuple[bytes | None, str]:
        """(the file's text at the commit, "") or (None, why git did not give it)."""
        if self.git_s <= 0:
            return None, "git had no time left"
        asked = time.monotonic()
        try:
            inside = os.path.relpath(file, self.root).replace(os.sep, "/")
            r = subprocess.run(["git", "-C", self.root, "show", f"{self.commit}:{inside}"], capture_output=True,
                               timeout=self.git_s, check=False, env=self.env)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return None, type(e).__name__
        finally:
            self.git_s -= time.monotonic() - asked
        if r.returncode != 0:
            return None, (r.stderr.decode(errors="replace").strip().splitlines() or [f"git exited {r.returncode}"])[0]
        return r.stdout, ""


def keep(*packages: str, began: float | None = None, env: dict | None = None,
         git_s: float = GIT_TIMEOUT_S) -> list[str]:
    """Keep each of these packages at the version its checkout has now. Returns the ones it keeps: a package that is not in a
    git checkout, or whose checkout is on a branch, is left as it is, and so is one that is kept already. git gets `env`, or this
    program's own environment, and at most `git_s` seconds for all the files of a package together. A file it has no time left
    for is loaded as it stands on the disk, with the line that says so."""
    began = time.time() if began is None else began
    kept = []
    for package in packages:
        if any(isinstance(f, Keeper) and f.package == package for f in sys.meta_path):
            continue
        spec = importlib.machinery.PathFinder.find_spec(package)
        folder = next(iter(spec.submodule_search_locations or ()), None) if spec else None
        root = _checkout_of(os.path.abspath(folder)) if folder else None
        moving = moving_since(root) if root else None          # before the commit, which git writes after the files
        commit = detached_commit(root) if root else None
        if commit:
            sys.meta_path.insert(0, Keeper(package, root, commit, began if moving is None else min(began, moving), env,
                                           git_s))
            kept.append(package)
    return kept
