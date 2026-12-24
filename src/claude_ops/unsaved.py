"""Keep a hidden copy of the files in a git checkout that are saved nowhere yet, and bring them back.

Work that was never committed exists once, in the folder. A reset, a checkout of a file or a cleared
temporary folder ends it. `copy` stores the changed and new files as a commit under `refs/unsaved/`
in the same repository. The folder, its index and its branches are not touched, and an ordinary push
does not send these refs (`git push --mirror` would, so do not use it on such a repository).

What is left out, and named in the copy and in the answer:
- files git ignores (they are not listed at all),
- files named like a key, a password file or an environment file,
- files whose text looks like a key or a password,
- files over `MAX_FILE` bytes, and whatever passes `MAX_FILES` or `MAX_TOTAL`.
A secret that looks like ordinary text can still be copied, which is one reason the copy stays in the
local repository.

`prune` deletes a copy older than `KEEP_DAYS`, and one whose every file is already committed (on the
folder's current commit or on the remote's default branch). It names each copy it deletes and why.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

GIT = shutil.which("git") or "git"
PREFIX = "refs/unsaved"
KEEP_DAYS = 30
MAX_FILE = 5 * 1024 * 1024
MAX_TOTAL = 50 * 1024 * 1024
MAX_FILES = 2000
TIMEOUT = 300

#: names that hold a secret by convention
_SECRET_NAME = re.compile(
    r"""^(
        \.env(\..*)?(?<!\.example)(?<!\.sample)(?<!\.template)
      | .+\.env
      | .+\.(pem|key|p12|pfx|keystore|jks|keychain|keychain-db|ppk|kdbx)
      | id_(rsa|dsa|ecdsa|ed25519)
      | \.netrc | \.npmrc | \.pypirc | \.pgpass | \.htpasswd
      | (.*[-_.])?(passwords?|passwd|secrets?|credentials?|tokens?)(\.(json|ya?ml|toml|ini|cfg|conf|txt|csv))?
    )$""",
    re.IGNORECASE | re.VERBOSE,
)

#: one whole UTF-8 character outside ASCII: a user name or password may hold letters of any alphabet,
#: and the random bytes of an image seldom form one
_WIDE = rb"[\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}"

_SECRET_TEXT = re.compile(
    rb"""(
        -----BEGIN[ A-Z]*PRIVATE\ KEY
      | \bAKIA[0-9A-Z]{16}\b
      | \bgh[pousr]_[A-Za-z0-9]{30,}
      | \bgithub_pat_[A-Za-z0-9_]{30,}
      | \bsk-[A-Za-z0-9_-]{24,}
      | \bxox[abprs]-[A-Za-z0-9-]{10,}
      | \bAIza[0-9A-Za-z_-]{35}
      | \btvly-[A-Za-z0-9_-]{16,}
      | \beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}
      | \b[a-z][a-z0-9+.-]*://(?:[\x21\x23-\x26\x28-\x2e\x30-\x39\x3b-\x3f\x41-\x7e]|""" + _WIDE + rb""")+
        :(?![$<{*])(?:[\x21\x23-\x26\x28-\x2e\x30-\x39\x3b\x3d\x3e\x3f\x41-\x7e]|""" + _WIDE + rb"""){6,}@
      | (?i:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)
        ["']?\s*[:=]\s*(["'])[^"'\s$<{*]{8,}\2
    )""",
    re.VERBOSE,
)


class NotARepository(RuntimeError):
    pass


def _git(folder: Path, *args: str, env: dict | None = None, data: bytes | None = None,
         check: bool = True) -> bytes:
    r = subprocess.run([GIT, "-C", str(folder), "--no-optional-locks", *args], input=data,
                       capture_output=True, timeout=TIMEOUT, env=env)
    if r.returncode != 0:
        if check:
            raise RuntimeError(f"git {args[0]}: {r.stderr.decode(errors='replace').strip()[:300]}")
        return b""
    return r.stdout


def _text(folder: Path, *args: str, **kw) -> str:
    return _git(folder, *args, **kw).decode(errors="surrogateescape").strip()


def _root(folder: str | os.PathLike) -> Path:
    top = _text(Path(folder), "rev-parse", "--show-toplevel", check=False)
    if not top:
        raise NotARepository(f"{folder} is in no git checkout")
    return Path(top)


def key(folder: str | os.PathLike) -> str:
    """The name a checkout's copies are filed under, one per folder."""
    real = os.path.realpath(folder)
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", os.path.basename(real)).strip("-") or "folder"
    return f"{name}-{hashlib.sha1(os.fsencode(real)).hexdigest()[:8]}"


def _changed(root: Path) -> list[str]:
    """Every path that differs from the current commit, new files included, ignored ones not. Changes to
    files git already tracks come first, then new files, the last written first: when a copy is full,
    what is left out is the oldest of the new files."""
    out = _git(root, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
    entries = [(e[:2] == b"??", os.fsdecode(e[3:])) for e in out.split(b"\0") if len(e) > 3]

    def age(entry: tuple[bool, str]) -> tuple[bool, float]:
        try:
            return entry[0], -os.lstat(root / entry[1]).st_mtime
        except OSError:
            return entry[0], 0.0

    return [name for _, name in sorted(entries, key=age)]


def _left_out(path: Path) -> str | None:
    """Why a file must not be copied, or None."""
    if _SECRET_NAME.match(path.name):
        return "named like a secret"
    if path.is_symlink():
        return None
    try:
        if path.stat().st_size > MAX_FILE:
            return "too large"
        if _SECRET_TEXT.search(path.read_bytes()):
            return "holds what looks like a key or a password"
    except OSError:
        return "could not be read"
    return None


def _rules() -> str:
    """What `_left_out` judges by, as one short name, so a verdict made by other rules is never used again."""
    said = repr((_SECRET_NAME.pattern, _SECRET_TEXT.pattern, MAX_FILE, MAX_FILES, MAX_TOTAL))
    return hashlib.sha1(said.encode()).hexdigest()


def _recalled(kept: Path | None) -> dict:
    """What the last copy of a folder left in its cache file: {"files": {path: [stamp, why]}, "state", "tree"}."""
    empty = {"files": {}, "state": "", "tree": ""}
    if kept is None:
        return empty
    try:
        found = json.loads(kept.read_text())
        if found["rules"] == _rules() and isinstance(found["files"], dict):
            return {**empty, **found}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return empty


def _recall_next(kept: Path | None, **what) -> None:
    if kept is None:
        return
    try:
        kept.parent.mkdir(parents=True, exist_ok=True)
        part = kept.with_name(f"{kept.name}.{os.getpid()}")
        part.write_text(json.dumps({"rules": _rules(), **what}))
        os.replace(part, kept)
    except OSError:
        pass  # the next copy reads every file again


def _choose(root: Path, seen: dict | None = None, now: dict | None = None
            ) -> tuple[list[str], list[str], list[tuple[str, str]]]:
    """(paths to copy, deleted paths, [(path, why left out)]). `seen` is {path: [stamp, why]} of an earlier look: a
    file with the same stamp is not read again. The stamps of this look are put in `now`."""
    seen = seen or {}
    now = {} if now is None else now
    keep: list[str] = []
    gone: list[str] = []
    out: list[tuple[str, str]] = []
    total = 0
    for name in _changed(root):
        path = root / name
        if not os.path.lexists(path):
            gone.append(name)
            continue
        if path.is_dir() and not path.is_symlink():
            out.append((name, "a repository of its own"))
            continue
        at = path.lstat()
        size = at.st_size
        # taken before the file is read, so one written meanwhile has another stamp next time. No program can set
        # the change time (ctime), so a file whose old write time was put back is read again too
        stamp = [size, at.st_mtime_ns, at.st_ctime_ns, at.st_ino]
        if len(keep) >= MAX_FILES or (size <= MAX_FILE and total + size > MAX_TOTAL):
            why = "past the size of one copy"  # not read: a folder of media would be read for nothing
        elif seen.get(name, [None])[0] == stamp:
            why = seen[name][1]
            now[name] = [stamp, why]
        else:
            why = _left_out(path)
            if why != "could not be read":
                now[name] = [stamp, why]
        if not why:
            total += size
        if why:
            out.append((name, why))
        else:
            keep.append(name)
    return keep, gone, out


def copies(folder: str | os.PathLike, *, every: bool = False) -> list[dict]:
    """The copies of `folder`, newest first. With `every`, those of every checkout of its repository."""
    where = Path(folder)
    pattern = PREFIX if every else f"{PREFIX}/{key(_root(where))}"
    out = _git(where, "for-each-ref", "--sort=-refname",
               "--format=%(refname)%00%(committerdate:unix)%00%(tree)%00%(contents:body)%00%00", pattern)
    found = []
    for record in out.split(b"\0\0\n"):
        if not record.strip():
            continue
        ref, when, tree, body = os.fsdecode(record).split("\0", 3)
        fields = dict(line.split(": ", 1) for line in body.splitlines() if line.startswith("folder: "))
        found.append({"ref": ref, "when": int(when), "tree": tree, "folder": fields.get("folder", "")})
    return found


def files(folder: str | os.PathLike, ref: str) -> list[tuple[str, str, str]]:
    """What a copy holds against the commit it was taken on, as (state, mode, path)."""
    out = _git(Path(folder), "diff-tree", "-r", "-z", "--no-renames", "--root", "--no-commit-id", ref)
    parts = out.split(b"\0")
    found = []
    for meta, name in zip(parts[::2], parts[1::2]):
        _, mode, _, _, state = meta.decode().lstrip(":").split()
        found.append((state, mode, os.fsdecode(name)))
    return found


def copy(folder: str | os.PathLike, *, cache: str | os.PathLike | None = None) -> dict:
    """Store what `folder` has that is saved nowhere. Answers {"ref", "files", "left_out"}; "ref" is
    None when there is nothing to copy or the last copy already holds exactly this.

    Every file is read whole to see whether it holds a secret. A caller that copies the same folder again and again
    names a `cache` folder: what was found in each file is kept there with its size and times, and only a file that
    changed since is read again. When none did, and the copy made then is still there, nothing is stored."""
    root = _root(folder)
    kept = Path(cache) / f"{key(root)}.json" if cache is not None else None
    before = _recalled(kept)
    looked: dict = {}
    keep, gone, out = _choose(root, before["files"], looked)
    answer = {"ref": None, "files": keep + gone, "left_out": out}
    if not keep and not gone:
        return answer
    head = _text(root, "rev-parse", "--verify", "-q", "HEAD^{commit}", check=False)
    whole = all(n in looked for n in keep)  # a file nobody stamped can have changed unseen
    state = hashlib.sha1(json.dumps([head, [[n, looked.get(n)] for n in keep], gone]).encode()).hexdigest()
    if whole and before["state"] == state:
        last = copies(root)
        if last and last[0]["tree"] == before["tree"]:
            _recall_next(kept, files=looked, state=state, tree=before["tree"])
            return answer
    with tempfile.TemporaryDirectory(prefix="unsaved-") as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"),
                   GIT_AUTHOR_NAME="unsaved copy", GIT_AUTHOR_EMAIL="unsaved@localhost",
                   GIT_COMMITTER_NAME="unsaved copy", GIT_COMMITTER_EMAIL="unsaved@localhost")
        _git(root, "read-tree", head or "--empty", env=env)
        _git(root, "update-index", "--add", "--remove", "-z", "--stdin", env=env,
             data=b"".join(os.fsencode(n) + b"\0" for n in keep + gone))
        tree = _text(root, "write-tree", env=env)
        _recall_next(kept, files=looked, state=state, tree=tree)
        last = copies(root)
        if last and last[0]["tree"] == tree:
            return answer
        message = "Unsaved files\n\nfolder: " + os.path.realpath(root) + "\n"
        message += "".join(f"left out: {n} ({why})\n" for n, why in out)
        commit = _text(root, "commit-tree", tree, *(["-p", head] if head else []), "-F", "-",
                       env=env, data=message.encode(errors="surrogateescape"))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    ref = f"{PREFIX}/{key(root)}/{stamp}"
    _git(root, "update-ref", ref, commit)
    answer["ref"] = ref
    return answer


def _blobs(folder: Path, rev: str, names: list[str]) -> dict[str, str]:
    """{path: blob} of `names` as `rev` holds them. A path it lacks is absent."""
    out = _git(folder, "ls-tree", "-z", "--full-tree", rev, "--", *[f":(literal){n}" for n in names],
               check=False)
    found = {}
    for entry in out.split(b"\0"):
        if entry:
            meta, name = entry.split(b"\t", 1)
            found[os.fsdecode(name)] = meta.split()[2].decode()
    return found


def _merge_base(root: Path, rev: str) -> str | None:
    """The newest commit that both `rev` and the folder's current commit come from, or None."""
    r = subprocess.run([GIT, "-C", str(root), "merge-base", rev, "HEAD"], capture_output=True, timeout=TIMEOUT)
    return r.stdout.decode().strip() or None if r.returncode == 0 else None


def _blob_id(data: bytes, like: str) -> str:
    """The id git gives a file of these bytes, in the repository's hash (told by the length of `like`)."""
    h = hashlib.sha1() if len(like) == 40 else hashlib.sha256()
    h.update(b"blob %d\0" % len(data) + data)
    return h.hexdigest()


def restore(folder: str | os.PathLike, ref: str | None = None, *, into: str | os.PathLike | None = None,
            dry_run: bool = False) -> dict:
    """Write a copy's files back into `folder` (or into the folder `into`), the newest copy by default.

    A file in the folder is replaced only when it is missing or is as the current commit has it, and a
    file committed anew since the copy was taken is left as it is, so work done since is never written
    over. Deleted files are not deleted again. Answers {"ref", "written",
    "kept"}, where "kept" names each file left as it is and why.
    """
    root = _root(folder)
    if ref is None:
        found = copies(root)
        if not found:
            return {"ref": None, "written": [], "kept": []}
        ref = found[0]["ref"]
    wanted = [(mode, name) for state, mode, name in files(root, ref) if state != "D"]
    names = [name for _, name in wanted]
    theirs = _blobs(root, ref, names) if names else {}
    base = Path(into) if into else root
    head = {} if into or not names else _blobs(root, "HEAD", names)
    newer: set[str] = set()
    if not into and names:
        # measured from where the two histories part, so a rebase or another branch is seen as well as a plain new
        # commit. After a reset to an older commit that point is HEAD itself, and nothing counts as newer.
        base_rev = _merge_base(root, f"{ref}^")
        base_tree = _blobs(root, base_rev, names) if base_rev else {}
        # the branch's own commits from before the copy differ from that point too, so HEAD must also differ from the
        # commit the copy was made on
        parent = _blobs(root, f"{ref}^", names) if base_rev else {}
        newer = {n for n in names if base_rev and head.get(n) not in (base_tree.get(n), theirs.get(n), parent.get(n))}
    written: list[str] = []
    kept: list[tuple[str, str]] = []
    for mode, name in wanted:
        target = base / name
        if mode == "160000" or name not in theirs:
            continue
        if os.path.realpath(target.parent) != os.path.join(os.path.realpath(base), *Path(name).parent.parts):
            kept.append((name, "a folder on its way is a link"))
            continue
        if name in newer:
            kept.append((name, "committed since the copy"))
            continue
        if os.path.lexists(target):
            now = os.fsencode(os.readlink(target)) if target.is_symlink() else (
                target.read_bytes() if target.is_file() else None)
            # compared by git's id of the bytes, so a dry run starts no git program for each file
            blob = _blob_id(now, theirs[name]) if now is not None else ""
            if blob == theirs[name]:
                continue
            if into or blob != head.get(name):
                kept.append((name, "it holds other work now"))
                continue
        written.append(name)
        if dry_run:
            continue
        content = _git(root, "cat-file", "blob", theirs[name])
        target.parent.mkdir(parents=True, exist_ok=True)
        if mode == "120000" or target.is_symlink():
            target.unlink(missing_ok=True)
        if mode == "120000":
            os.symlink(os.fsdecode(content), target)
        else:
            target.write_bytes(content)
            target.chmod(0o755 if mode == "100755" else 0o644)
    return {"ref": ref, "written": written, "kept": kept}


def _committed(root: Path, ref: str) -> bool:
    """Every file of the copy is as the current commit, or the remote's default branch, has it."""
    held = files(root, ref)
    if not held:
        return False
    names = [name for _, _, name in held]
    theirs = _blobs(root, ref, names)
    saved = [_blobs(root, rev, names) for rev in ("HEAD", "refs/remotes/origin/HEAD")
             if _text(root, "rev-parse", "--verify", "-q", rev, check=False)]
    return all(any(tree.get(n) == theirs.get(n) for tree in saved) for n in names)


def prune(folder: str | os.PathLike, *, days: float = KEEP_DAYS, now: float | None = None,
          dry_run: bool = False) -> list[dict]:
    """Delete the copies of `folder`'s repository that are no longer needed, and name each with why."""
    where = _root(folder)
    now = time.time() if now is None else now
    deleted = []
    for found in copies(where, every=True):
        own = Path(found["folder"])
        root = own if found["folder"] and own.is_dir() else where
        if now - found["when"] > days * 86400:
            why = f"older than {days:g} days"
        elif _committed(root, found["ref"]):
            why = "every file in it is committed"
        else:
            continue
        if not dry_run:
            _git(where, "update-ref", "-d", found["ref"])
        deleted.append({"ref": found["ref"], "folder": found["folder"], "why": why})
    return deleted
