"""Clone a folder of many small files in seconds on macOS, one call for each entry of the folder.

`cp -cR` clones each file by itself, so a `node_modules` of 58,000 files is 58,000 clones and as many opens, and on a
busy Mac that took over 14 minutes. The kernel can clone a whole folder in one call (`clonefile`), which took 3 seconds
for the same files.

Apple's manual advises against that call for folders. This module makes one call for each entry directly inside the
folder and not one for the whole tree, so no single call is long and the copy can be stopped between two of them.
Where the call does not work (another system, another file system, a volume that is not APFS) the entry is copied
instead, so the result is the same and only the speed differs.
"""
from __future__ import annotations

import ctypes
import errno
import os
import shutil
import sys
from pathlib import Path

#: do not follow a symbolic link given as the source: the link itself is cloned (sys/clonefile.h)
CLONE_NOFOLLOW = 0x0001
#: what the call answers when it cannot clone here at all, and a plain copy can still do it
CANNOT = {errno.ENOTSUP, errno.EXDEV, errno.ENOSYS, errno.EINVAL}


def _clonefile():
    """The kernel's clone call, or None where there is none."""
    if sys.platform != "darwin":
        return None
    try:
        call = ctypes.CDLL(None, use_errno=True).clonefile
    except (AttributeError, OSError):
        return None
    call.argtypes, call.restype = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32], ctypes.c_int
    return call


def _copy(src: Path, dst: Path) -> None:
    if src.is_dir() and not src.is_symlink():
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


def clone_tree(src: str | os.PathLike, dst: str | os.PathLike) -> dict[str, int]:
    """Clone the folder `src` to `dst`, which must not exist. Returns how many of its entries were `cloned` and how
    many were `copied` because they could not be cloned.

    Symbolic links stay links, modes are kept, and so are the times of files. A folder inside a cloned entry gets the time
    of the clone. A failure raises OSError and removes what was made, so
    `dst` is either whole or absent. A reader who looks at `dst` while it is made can still see a part of it: clone
    beside the place and rename when that matters."""
    src, dst = Path(src), Path(dst)
    entries = sorted(os.listdir(src))
    dst.mkdir()
    call, did = _clonefile(), {"cloned": 0, "copied": 0}
    try:
        for name in entries:
            a, b = src / name, dst / name
            if call is not None:
                if call(os.fsencode(a), os.fsencode(b), CLONE_NOFOLLOW) == 0:
                    did["cloned"] += 1
                    continue
                code = ctypes.get_errno()
                if code not in CANNOT:
                    raise OSError(code, os.strerror(code), str(a))
                if code in (errno.ENOTSUP, errno.EXDEV, errno.ENOSYS):
                    call = None   # the same for every entry of this folder
            _copy(a, b)
            did["copied"] += 1
        shutil.copystat(src, dst)
    except BaseException:
        shutil.rmtree(dst, ignore_errors=True)
        raise
    return did


def main(argv: list[str] | None = None) -> int:
    """`python3 -m claude_ops.clone_tree SRC DST`, for a script: exit 0 and the counts, or exit 1 and the reason."""
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print("usage: python3 -m claude_ops.clone_tree SRC DST", file=sys.stderr)
        return 2
    try:
        did = clone_tree(*argv)
    except (OSError, shutil.Error) as e:
        print(f"{argv[0]} could not be cloned to {argv[1]}: {e}", file=sys.stderr)
        return 1
    print(f"{did['cloned']} entries cloned, {did['copied']} copied")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
