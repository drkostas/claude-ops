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
version. A program that starts in the very second in which the checkout moves can still read a commit that is about to
change.
"""
from __future__ import annotations

import importlib.abc
import importlib.machinery
import importlib.util
import os
import re
import subprocess
import sys
import time
from pathlib import Path

_COMMIT = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
GIT_TIMEOUT_S = 60


def detached_commit(root: os.PathLike | str) -> str | None:
    """The commit a checkout is on when it is on no branch, or None. It reads two small files and starts no program."""
    git = Path(root) / ".git"
    try:
        if git.is_file():                              # a linked worktree says where its own state is
            git = Path(root, git.read_text().partition("gitdir:")[2].strip())
        head = (git / "HEAD").read_text().strip()
    except OSError:
        return None
    return head if _COMMIT.fullmatch(head) else None


def _checkout_of(folder: Path) -> Path | None:
    return next((p for p in (folder, *folder.parents) if (p / ".git").exists()), None)


class _Text(importlib.machinery.SourceFileLoader):
    """Loads a module from a text it is given, under the name of its file, and writes no compiled copy of it."""

    def __init__(self, name: str, path: str, text: bytes):
        super().__init__(name, path)
        self._text = text

    def get_data(self, path):
        return self._text if path == self.path else super().get_data(path)

    def path_stats(self, path):
        raise OSError("the text comes from a commit, so no compiled copy on the disk belongs to it")


class Keeper(importlib.abc.MetaPathFinder):
    """Finds the modules of one package at one commit of its checkout."""

    def __init__(self, package: str, root: Path, commit: str, began: float, env: dict | None = None):
        self.package, self.root, self.commit, self.began, self.env = package, root, commit, began, env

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
            for file, inside in ((Path(folder, last, "__init__.py"), [str(Path(folder, last))]), (Path(folder, f"{last}.py"), None)):
                text, why = self._at_commit(file)
                if text is not None:
                    return importlib.util.spec_from_file_location(
                        fullname, file, loader=_Text(fullname, str(file), text), submodule_search_locations=inside)
                if spec is not None and str(file) == spec.origin:
                    silent = why
        if spec is not None:                           # one line, because what fails next would name neither version
            print(f"one_version: {fullname} was written after this program began, and git did not give its text at "
                  f"{self.commit[:12]} ({silent or 'no such file'}), so the new file is loaded", file=sys.stderr)
        return spec

    def _at_commit(self, file: Path) -> tuple[bytes | None, str]:
        """(the file's text at the commit, "") or (None, why git did not give it)."""
        try:
            inside = file.relative_to(self.root).as_posix()
            r = subprocess.run(["git", "-C", str(self.root), "show", f"{self.commit}:{inside}"], capture_output=True,
                               timeout=GIT_TIMEOUT_S, check=False, env=self.env)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return None, type(e).__name__
        if r.returncode != 0:
            return None, (r.stderr.decode(errors="replace").strip().splitlines() or [f"git exited {r.returncode}"])[0]
        return r.stdout, ""


def keep(*packages: str, began: float | None = None, env: dict | None = None) -> list[str]:
    """Keep each of these packages at the version its checkout has now. Returns the ones it keeps: a package that is not in a
    git checkout, or whose checkout is on a branch, is left as it is, and so is one that is kept already. git gets `env`, or this
    program's own environment."""
    began = time.time() if began is None else began
    kept = []
    for package in packages:
        if any(isinstance(f, Keeper) and f.package == package for f in sys.meta_path):
            continue
        spec = importlib.machinery.PathFinder.find_spec(package)
        folder = next(iter(spec.submodule_search_locations or ()), None) if spec else None
        root = _checkout_of(Path(folder)) if folder else None
        commit = detached_commit(root) if root else None
        if commit:
            sys.meta_path.insert(0, Keeper(package, root, commit, began, env))
            kept.append(package)
    return kept
