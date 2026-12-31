"""share_files — a new git worktree keeps the files it has in common with another checkout only once on the disk (APFS).

Each worktree holds its own copy of every file, though most are the same in all of them. With 1,900 files that was 55 MB a
worktree. APFS can keep equal bytes once and still show them in every folder: a program that changes the file in one folder
gives that folder its own copy, and the others stay as they are.

    claude-ops share-files ~/work/app-new-idea ~/work/app      # the new worktree, and a checkout that stays

Each file that both checkouts hold in the same version is cloned from the other one and takes the place of the new one, with
its times. Then git reads every file of the new folder and compares it with its commit, and one that differs, because
somebody changed it in the other checkout meanwhile, is written again by git. So the new folder holds what git would have
written, and the first `git status` is as fast as usual. Two checkouts whose `.gitattributes` differ share nothing, because
the same version of a file can be written with other line ends there.

Unsaved work stays. A file of the new folder that differs from what git holds is left alone, and one that is saved while
this runs keeps what was saved. ⚠️ Still use it before anything works in the folder: a program that holds a file open goes
on with the old one, and what it writes there is lost. The right moment is git's `post-checkout` hook, which `git worktree add` waits for, and `--hook` is made for it:

    #!/bin/sh
    case "$1" in *[!0]*) exit 0 ;; esac                        # only a new worktree comes with a first word of zeros
    python3 -m claude_ops.share_files --hook "$HOME/work/app" --under "$HOME/work"; exit 0

Where the disk cannot share (another file system, another system) every file stays as it is.
"""
from __future__ import annotations

import argparse
import ctypes
import errno
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Mapping, Sequence

from claude_ops.clone_tree import CLONE_NOFOLLOW, _clonefile

GIT = "git"


#: change two files for each other in one step (sys/stdio.h, renamex_np)
SWAP = 0x00000002


def _swap(a: Path, b: Path) -> None:
    if ctypes.CDLL(None, use_errno=True).renamex_np(os.fsencode(a), os.fsencode(b), ctypes.c_uint(SWAP)) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(b))


def _same(a: os.stat_result, b: os.stat_result) -> bool:
    """Whether nobody saved a file between two looks at it."""
    return (a.st_ino, a.st_size, a.st_mtime_ns, a.st_mode) == (b.st_ino, b.st_size, b.st_mtime_ns, b.st_mode)


def _still(path: Path, was: os.stat_result) -> bool:
    try:
        return _same(os.lstat(path), was)
    except OSError:
        return False


def _env(env: Mapping[str, str] | None) -> dict[str, str]:
    """`env` without git's own variables: a hook gets some that name the folder it runs in, and they would win over `-C`."""
    return {k: v for k, v in (os.environ if env is None else env).items() if not k.startswith("GIT_")}


def _git(cwd: Path, *args: str, env: Mapping[str, str], said: str = "") -> str | None:
    # git may be set to compare no more than size and time, which a clone keeps, and it would then not read the clones
    full = ("-c", "core.checkStat=default", "-c", "core.trustctime=true")
    try:
        r = subprocess.run([GIT, "-C", str(cwd), *full, *args], capture_output=True, env=dict(env), input=os.fsencode(said))
    except OSError:
        return None
    return os.fsdecode(r.stdout) if r.returncode == 0 else None


def _held(cwd: Path, env: Mapping[str, str]) -> dict[str, str] | None:
    """{path: "<letter> <mode> <version>"} of the files git holds in a checkout, or None when git does not answer. The letter
    is H for an ordinary file. Any other is one whose changes git was told not to look at."""
    said = _git(cwd, "ls-files", "-v", "-s", "-z", env=env)
    if said is None:
        return None
    rows = (row.partition("\t") for row in filter(None, said.split("\0")))
    return {path: about.rsplit(" ", 1)[0] for about, _, path in rows}


def _paths(cwd: Path, env: Mapping[str, str]) -> set[str] | None:
    """The files whose content or rights differ from what git holds, or None when git does not answer."""
    said = _git(cwd, "diff-files", "--name-only", "-z", env=env)
    return None if said is None else set(filter(None, said.split("\0")))


def share(folder: str | os.PathLike, donor: str | os.PathLike, *, limit_s: float = 60, at_once: int = 8,
          env: Mapping[str, str] | None = None) -> dict[str, int]:
    """Let the files git holds in `folder` share their place with the same ones in `donor`. Returns {"shared", "own",
    "bytes"}: how many share now, how many stay their own, and the size of the first. No file is begun after `limit_s`
    seconds, and what is not done then stays as it is. `at_once` files go at the same time: on a busy Mac nearly all of the
    time is waiting for a turn, and 2,100 files took 24 seconds one by one and 6 seconds with eight."""
    new, other, env = Path(folder).resolve(), Path(donor).expanduser().resolve(), _env(env)
    done = {"shared": 0, "own": 0, "bytes": 0}
    clone, until, able = _clonefile(), time.monotonic() + limit_s, True
    if clone is None or new == other or not other.is_dir():
        return done
    mine, theirs, git_dir = _held(new, env), _held(other, env), _git(new, "rev-parse", "--absolute-git-dir", env=env)
    if mine is None or theirs is None or git_dir is None:
        return done
    rules = [{p: v for p, v in held.items() if p.rsplit("/", 1)[-1] == ".gitattributes"} for held in (mine, theirs)]
    work = _paths(new, env)
    if work is None:
        return done
    changed = work | (_paths(other, env) or set())                 # that one unanswered costs only work: git reads each clone
    same = [] if rules[0] != rules[1] else [p for p, about in mine.items()
                                            if about.startswith("H 100") and theirs.get(p) == about and p not in changed]
    # a clone waits in git's own folder for this worktree, so a run that is killed leaves nothing among the files
    wait = Path(git_dir.rstrip("\n"))

    placed: dict[str, os.stat_result] = {}

    def one(numbered: tuple[int, str]) -> tuple[str, int]:
        nonlocal able
        i, name = numbered
        to, part = new / name, wait / f"share-files-{os.getpid()}-{i}"
        if not able or time.monotonic() > until:
            return name, 0
        try:
            was = os.lstat(to)
            if not was.st_size:
                return name, 0
            if clone(os.fsencode(other / name), os.fsencode(part), CLONE_NOFOLLOW) != 0:
                able = able and ctypes.get_errno() not in (errno.ENOTSUP, errno.EXDEV, errno.ENOSYS)
                return name, 0
            try:
                os.utime(part, ns=(was.st_atime_ns, was.st_mtime_ns), follow_symlinks=False)
                mine_now = os.lstat(part)
                _swap(part, to)
                if not _same(os.lstat(part), was):                 # somebody saved it meanwhile, so theirs goes back
                    _swap(part, to)
                    return name, 0
                placed[name] = mine_now
            finally:
                part.unlink(missing_ok=True)
            return name, was.st_size
        except OSError:
            return name, 0

    with ThreadPoolExecutor(max(1, at_once)) as pool:
        sizes = {name: size for name, size in pool.map(one, enumerate(same)) if size}
    if sizes:
        _git(new, "update-index", "-q", "--refresh", env=env)
        differs = _paths(new, env)
        again = sizes.keys() if differs is None else differs & sizes.keys()
        # only the clones: a file that somebody saved since is theirs
        _git(new, "checkout-index", "-f", "-u", "-z", "--stdin", env=env,
             said="\0".join(name for name in again if _still(new / name, placed[name])))
        sizes = {name: size for name, size in sizes.items() if name not in again}
    done.update(shared=len(sizes), own=len(mine) - len(sizes), bytes=sum(sizes.values()))
    return done


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops share-files", allow_abbrev=False,
                                 description="Let a new git worktree share equal files with another checkout (APFS).")
    ap.add_argument("folder", help="the new worktree, or with --hook the checkout that stays")
    ap.add_argument("donor", nargs="?", help="a checkout of the same repository that stays")
    ap.add_argument("--hook", action="store_true",
                    help="run as git's post-checkout hook, in the new worktree: say nothing, and never fail")
    ap.add_argument("--under", action="append", default=[], metavar="FOLDER",
                    help="with --hook, only for a worktree inside this folder (may be repeated)")
    ap.add_argument("--limit", type=float, default=60, metavar="SECONDS")
    args = ap.parse_args(argv)
    if args.hook:
        try:
            here = Path.cwd().resolve()
            if not args.under or any(Path(u).expanduser().resolve() in here.parents for u in args.under):
                share(here, args.folder, limit_s=args.limit)
        except Exception:  # noqa: BLE001 - the worktree is whole without this, and a hook that fails fails the command
            pass
        return 0
    if not args.donor:
        ap.error("name the new worktree and the checkout that stays")
    done = share(args.folder, args.donor, limit_s=args.limit)
    print(f"{done['shared']} files share their place now ({done['bytes'] / 1e6:.1f} MB), {done['own']} stay their own")
    return 0


if __name__ == "__main__":
    sys.exit(main())
