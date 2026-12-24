"""folder_history — keep a git history of a folder of text files, and a private copy of it on GitHub.

A folder that many programs write (notes, plans, reports) keeps only its newest state. This saves
every changed text file into a git history whose own folder sits outside the saved one, so nothing
new appears among the files. Run it every few minutes from a scheduler.

    claude-ops folder-history run   --config history.json   # save, upload, then check (exit 1 on a problem)
    claude-ops folder-history check --config history.json   # read only: is every file in the history?
    claude-ops folder-history scan  --config history.json   # every text file that looks like it holds a secret

The configuration is a JSON file:

    {"folder": "~/notes", "history": "~/notes-history.git",
     "remote": "https://github.com/you/notes-history.git",
     "leave_out": ["private-folder"],
     "any_size": [".md"], "text": [".txt", ".py"], "max_bytes": 1000000,
     "late_after_minutes": 30, "upload_late_after_minutes": 120}

What it promises:

- A file that looks like it holds a password, a key, or an account or card number is not saved. Its
  name and the kind of the match are reported, never the value. A version saved earlier stays.
- A name in `leave_out` (without a slash, any folder or file of that name; with one, that path from
  the top) is never saved.
- A file that matches a pattern in `hold` ({"label": "regex"}), or quotes the name of a file listed by
  `hold_names_of` ({"label": "/path/*.ext"}), is held back under that label.
- Nothing goes up unless GitHub answers, at that moment, that the repository is private.
- It never forces a push, rewrites a commit or deletes a file in the folder.
"""
from __future__ import annotations

import argparse
import fcntl
import fnmatch
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import github_remote

DEFAULTS = {"leave_out": [], "any_size": [".md"],
            "text": [".txt", ".tex", ".bib", ".svg", ".py", ".sh", ".sql", ".yaml", ".yml", ".toml", ".json",
                     ".csv", ".html", ".css", ".js", ".ts", ".mmd", ".dot"],
            "max_bytes": 1_000_000, "late_after_minutes": 30, "upload_late_after_minutes": 120,
            "hold": {}, "hold_names_of": {}, "remote": "", "branch": "main"}

SECRET_NAMES = ("*.pem", "*.key", "*.p12", "*.pfx", ".env", ".env.*", "id_rsa*", "id_ed25519*", "*.keychain*",
                "*credentials*.json", "*client_secret*.json", ".netrc", ".pgpass")

#: kind -> pattern. A value that is a placeholder or a variable does not count.
SECRETS = {
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "AWS access key": r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    "GitHub token": r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})",
    "Google API key": r"\bAIza[0-9A-Za-z_\-]{35}",
    "Slack token": r"\bxox[abposr]-[0-9A-Za-z\-]{20,}",
    "API secret key": r"\bsk-(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Z])[A-Za-z0-9_\-]{24,}",
    "signed token": r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
    "password in a web address": r"\b[a-z][a-z0-9+.\-]*://[^/\s:@\"'<>{}$*]+:(?![<{$*])[^/\s@\"'<>{}$*]{6,}@",
    "password or key value": r"(?i)(?:password|passwd|passphrase|secret|api[_\-]?key|token)[\"']?\s*[:=]\s*[\"']?"
                             r"(?=[^\s\"'`,;()]*\d)(?=[^\s\"'`,;()]*[A-Za-z])(?![<{$*\[./~%])[^\s\"'`,;()<>{}]{10,}",
    "labelled account or tax number": r"(?i)(?:\baccount (?:number|no\.?)|\brouting number|\bssn\b|\btax id\b|"
                                      r"\bamka\b|\bafm\b|ΑΦΜ|ΑΜΚΑ)[^\n\d]{0,20}\d[\d \-]{6,}\d",
}
COMPILED = {k: re.compile(v) for k, v in SECRETS.items()}
IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")
CARD = re.compile(r"(?<![\w.,\-])[3-6]\d{3}(?:([ \-]?)\d{4}\1\d{4}\1\d{1,4}|\d{9,11})(?![\w.,\-])")
#: the coordinates of a drawing, whose groups of four digits pass the card checksum one time in ten
DRAWING = re.compile(r"\s(?:d|points)=(\"[^\"]*\"|'[^']*')")
RULES = hashlib.sha1(repr((SECRETS, IBAN.pattern, CARD.pattern, DRAWING.pattern, SECRET_NAMES)).encode()).hexdigest()[:12]


def load(path: str | Path) -> dict:
    cfg = {**DEFAULTS, **json.loads(Path(path).read_text(encoding="utf-8"))}
    for key in ("folder", "history"):
        cfg[key] = Path(os.path.expanduser(cfg[key])).resolve()
    if cfg["history"] == cfg["folder"] or cfg["folder"] in cfg["history"].parents:
        raise ValueError("the history must sit outside the folder it saves")
    return cfg


def _iban(text: str) -> bool:
    s = text.replace(" ", "")
    if not 15 <= len(s) <= 34:
        return False
    return int("".join(str(int(c, 36)) for c in s[4:] + s[:4])) % 97 == 1


def _luhn(text: str) -> bool:
    digits = [int(c) for c in text if c.isdigit()]
    if len(set(digits)) < 2:
        return False
    total = sum(digits[-1::-2]) + sum(sum(divmod(2 * d, 10)) for d in digits[-2::-2])
    return total % 10 == 0


def kinds_in(name: str, text: str) -> list[str]:
    """Pure. The kinds of secret a file's name and text show, never the values."""
    found = ["a file name that holds secrets"] if any(fnmatch.fnmatch(name, p) for p in SECRET_NAMES) else []
    found += [kind for kind, rx in COMPILED.items() if rx.search(text)]
    if any(_iban(m.group(0)) for m in IBAN.finditer(text)):
        found.append("bank account number (IBAN)")
    if any(_luhn(m.group(0)) for m in CARD.finditer(DRAWING.sub(" ", text))):
        found.append("card number")
    return found


def names_of(globs: dict) -> dict[str, set[str]]:
    """label -> the names (without suffix, 16 characters or more) of the files each pattern matches."""
    return {label: {Path(p).stem for p in glob.glob(os.path.expanduser(g)) if len(Path(p).stem) >= 16}
            for label, g in globs.items()}


def held_by_config(text: str, hold: dict, names: dict[str, set[str]]) -> list[str]:
    """The labels of the configured patterns the text matches, and of the listed names it quotes."""
    found = [label for label, rx in hold.items() if re.search(rx, text)]
    if any(names.values()):
        words = re.findall(r"[A-Za-z0-9_\-]{16,}", text)
        for label, known in names.items():
            sizes = {len(n) for n in known}
            if any(w[i:i + n] in known for w in words for n in sizes for i in range(len(w) - n + 1)):
                found.append(label)
    return found


def left_out(rel: str, patterns: list[str]) -> bool:
    parts = rel.split("/")
    for p in patterns:
        if "/" in p:
            if any(fnmatch.fnmatch("/".join(parts[:i]), p.strip("/")) for i in range(1, len(parts) + 1)):
                return True
        elif any(fnmatch.fnmatch(part, p) for part in parts):
            return True
    return False


def walk(folder: Path):
    """(relative path, stat) of every plain file, with no links and nothing inside a `.git`."""
    stack = [""]
    while stack:
        base = stack.pop()
        with os.scandir(folder / base) as entries:
            for e in entries:
                rel = f"{base}{e.name}"
                if e.name == ".git" or e.is_symlink():
                    continue
                if e.is_dir():
                    stack.append(rel + "/")
                elif e.is_file():
                    yield rel, e.stat()


def _text_of(p: Path, limit: int = 30_000_000) -> str | None:
    """The file's text, or None for a file that is not text."""
    with p.open("rb") as f:
        data = f.read(limit)
    return None if b"\0" in data[:65536] else data.decode("utf-8", "replace")


def wanted(cfg: dict, rel: str, size: int) -> bool:
    ext = os.path.splitext(rel)[1].lower()
    if ext not in cfg["any_size"] and not (ext in cfg["text"] and size <= cfg["max_bytes"]):
        return False
    return not left_out(rel, cfg["leave_out"])


def files(cfg: dict) -> tuple[dict, dict]:
    """(files to save: path -> stat, files held back: path -> kinds). Unchanged files are not read
    again: each verdict is kept beside the history with the file's size and times."""
    memo_path = cfg["history"] / "folder-history-scan.json"
    rules = f"{RULES} {json.dumps([cfg['hold'], cfg['hold_names_of']], sort_keys=True)}"
    names = names_of(cfg["hold_names_of"])
    try:
        memo = json.loads(memo_path.read_text())
        memo = memo["files"] if memo.get("rules") == rules else {}
    except (OSError, ValueError, KeyError):
        memo = {}
    save, held, seen = {}, {}, {}
    for rel, st in walk(cfg["folder"]):
        if not wanted(cfg, rel, st.st_size):
            continue
        key = [st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        old = memo.get(rel)
        if old and old[0] == key:
            kinds = old[1]
        else:
            text = _text_of(cfg["folder"] / rel)
            kinds = None if text is None else (kinds_in(os.path.basename(rel), text)
                                              + held_by_config(text, cfg["hold"], names))
        seen[rel] = [key, kinds]
        if kinds:
            held[rel] = kinds
        elif kinds is not None:
            save[rel] = st
    if cfg["history"].is_dir() and seen != memo:
        tmp = memo_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"rules": rules, "files": seen}))
        tmp.replace(memo_path)
    return save, held


def scan(cfg: dict) -> dict:
    """Every text file of the folder, left out or not, that shows a kind of secret: path -> kinds."""
    out = {}
    for rel, _ in walk(cfg["folder"]):
        text = _text_of(cfg["folder"] / rel)
        kinds = kinds_in(os.path.basename(rel), text or "")
        if kinds:
            out[rel] = kinds
    return out


def git(cfg: dict, *args: str, data: bytes | None = None, ok=(0,), timeout: int = 300) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    r = subprocess.run(["git", "--git-dir", str(cfg["history"]), "--work-tree", str(cfg["folder"]),
                        "-c", "core.autocrlf=false", *args],
                       input=data, capture_output=True, env=env, cwd=cfg["folder"], timeout=timeout)
    if r.returncode not in ok:
        raise RuntimeError(f"git {args[0]} exited {r.returncode}: {r.stderr.decode(errors='replace').strip()[:400]}")
    return r.stdout


def _names(out: bytes) -> list[str]:
    return [n.decode("utf-8", "surrogateescape") for n in out.split(b"\0") if n]


def _nul(names) -> bytes:
    return b"".join(n.encode("utf-8", "surrogateescape") + b"\0" for n in names)


def ready(cfg: dict) -> None:
    if not (cfg["history"] / "HEAD").exists():
        cfg["history"].mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", cfg["branch"], str(cfg["history"])], check=True,
                       capture_output=True)
        git(cfg, "config", "core.bare", "false")
    if cfg["remote"]:
        have = git(cfg, "config", "--get", "remote.origin.url", ok=(0, 1)).decode().strip()
        if not have:
            git(cfg, "remote", "add", "origin", cfg["remote"])
        elif have != cfg["remote"]:
            git(cfg, "remote", "set-url", "origin", cfg["remote"])


def commit(cfg: dict) -> dict:
    """Save what changed. A file that left the folder leaves the newest version and stays in the
    older ones. A held file keeps the version saved before it was held."""
    ready(cfg)
    save, held = files(cfg)
    if save:
        git(cfg, "update-index", "--add", "-z", "--stdin", data=_nul(sorted(save)))
    gone = [n for n in _names(git(cfg, "ls-files", "-z")) if not os.path.lexists(cfg["folder"] / n)]
    if gone:
        git(cfg, "update-index", "--remove", "-z", "--stdin", data=_nul(gone))
    changed = _names(git(cfg, "diff", "--cached", "--name-only", "--no-renames", "-z"))
    if changed:
        first = ", ".join(changed[:3]) + (" and more" if len(changed) > 3 else "")
        git(cfg, "commit", "-q", "-m", f"Save {len(changed)} file{'s' if len(changed) != 1 else ''}: {first}"[:200])
    return {"saved": len(changed), "held": held}


def is_private(remote: str, run=subprocess.run) -> bool:
    """True only when GitHub says, now, that the repository is private."""
    name = github_remote.slug(remote)
    gh = shutil.which("gh") or "/opt/homebrew/bin/gh"
    if not name:
        return False
    try:
        r = run([gh, "api", f"repos/{name}", "--jq", ".private"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and r.stdout.strip() == "true"


def waiting(cfg: dict) -> list[int]:
    """The times of the saves GitHub does not have yet."""
    if not git(cfg, "rev-parse", "-q", "--verify", "HEAD", ok=(0, 1)).strip():
        return []
    up = f"refs/remotes/origin/{cfg['branch']}"
    since = [f"{up}..HEAD"] if git(cfg, "rev-parse", "-q", "--verify", up, ok=(0, 1)).strip() else ["HEAD"]
    return [int(t) for t in git(cfg, "log", "--format=%ct", *since).split()]


def upload(cfg: dict, private=is_private) -> str:
    """'nothing to upload', 'uploaded', or why it did not go."""
    if not cfg["remote"] or not waiting(cfg):
        return "nothing to upload"
    if not private(cfg["remote"]):
        return "not uploaded: GitHub did not say that the repository is private"
    gh = shutil.which("gh") or "/opt/homebrew/bin/gh"
    try:
        git(cfg, "-c", "credential.helper=", "-c", f"credential.helper=!{gh} auth git-credential",
            "push", "-q", "origin", f"HEAD:refs/heads/{cfg['branch']}", timeout=600)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        return f"not uploaded: {str(e)[:300]}"
    return "uploaded"


def check(cfg: dict, now: float | None = None) -> dict:
    """Compare the folder with the history itself, so a saver that runs and saves nothing is seen."""
    now = time.time() if now is None else now
    save, held = files(cfg)
    saved = {}
    if (cfg["history"] / "HEAD").exists() and git(cfg, "rev-parse", "-q", "--verify", "HEAD", ok=(0, 1)).strip():
        for row in _names(git(cfg, "ls-tree", "-r", "-z", "--full-tree", "HEAD")):
            meta, name = row.split("\t", 1)
            saved[name] = meta.split()[2]
    late = []
    for rel, st in save.items():
        if now - max(st.st_mtime, st.st_ctime) < cfg["late_after_minutes"] * 60:
            continue
        data = (cfg["folder"] / rel).read_bytes()
        if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != saved.get(rel):
            late.append(rel)
    up = waiting(cfg) if cfg["remote"] and saved else []
    upload_late = bool(up) and now - min(up) > cfg["upload_late_after_minutes"] * 60
    return {"files": len(save), "late": sorted(late), "held": held, "saves_waiting_for_upload": len(up),
            "upload_late": upload_late, "ok": not late and not upload_late}


def run(cfg: dict, private=is_private) -> dict:
    """Save, upload and check. One run at a time; a second one leaves at once."""
    ready(cfg)
    with open(cfg["history"] / "folder-history.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": True, "skipped": "another run is saving"}
        out = commit(cfg)
        out["upload"] = upload(cfg, private)
        out.update(check(cfg))
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="claude-ops folder-history", description=__doc__.splitlines()[0])
    p.add_argument("action", choices=("run", "check", "scan"))
    p.add_argument("--config", required=True)
    a = p.parse_args(argv)
    cfg = load(a.config)
    out = {"run": run, "check": check, "scan": scan}[a.action](cfg)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if a.action == "scan" or out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
