"""Which GitHub repository a remote address names, which one a folder's remote names, and which
repositories a free text links to.

A tool that works on a checkout often needs its repository as `owner/name`, to pass to `gh` or to
compare with a list. Each tool used to read the remote address with its own regular expression,
and the copies disagreed on ordinary addresses: one read nothing for an address with a user name
before the host or for `git://`, one read nothing for an address ending in a slash, one read a
doubled slash and the others did not, one lowercased the name. A search for `github.com` followed
by `:` or `/` anywhere in the text also reads `https://notgithub.com/owner/name` as a GitHub
address. This module is the one reading, and its tests hold every form.

    slug(address)                -> "owner/name" or None, the pure reading of one address
    read(folder, remote="origin") -> ("owner/name", "") or (None, why), from git
    of_folder(folder)             -> "owner/name" or None, the same without the reason
    ask(folder)                   -> as read, and raises NoAnswer when git gave no answer
    named_in(text)                -> ["owner/name", ...], every repository a text links, each once

The rule. An address is either a URL (`https://`, `http://`, `ssh://`, `git://`, `git+ssh://`,
`git+https://`, with any user name, password or port) or git's short ssh form `[user@]host:path`.
Its host must be `github.com` (letters in any case), and its path, with empty parts dropped, must be
exactly two parts, the owner and the name, where a `.git` at the end of the name is dropped. A
query or a fragment is ignored. The owner and the name keep their case, because GitHub shows a
repository with the case its owner gave it, and a caller that compares names without case lowers
them itself. A web address of a page inside a repository (`/owner/name/pull/3`) is not a remote and
reads as None, as does a local path or any other host.

`read` runs `git -C folder remote get-url <remote>`, so it follows git's own rules (`insteadOf`
applies, `pushurl` is not used), and takes `env` for the process like every function in this
package that starts one. A folder git cannot read, a remote that does not exist and an address that
is not GitHub's each give their own reason, and a reason never prints a user name or password that
a remote address carries.
"""
from __future__ import annotations

import re
import subprocess
from urllib.parse import urlsplit

#: the host whose addresses are read
HOST = "github.com"
#: the URL schemes a git remote on that host is written with
SCHEMES = frozenset({"https", "http", "ssh", "git", "git+ssh", "ssh+git", "git+https"})
#: git's short ssh form, `[user@]host:path`, which has no scheme and no slash before its colon
_SHORT = re.compile(r"^(?:[^@/\s]+@)?(?P<host>[^:/\s@]+):(?P<path>[^\s]*)$")
#: what an owner or a repository name may hold
_PART = re.compile(r"^[A-Za-z0-9_.-]+$")
#: how long one git call may take, in seconds
TIMEOUT_S = 15.0


def _path_of(address: str) -> tuple[str | None, str]:
    """(the host, the path) of a URL or of git's short ssh form, or (None, "") when it is neither."""
    if "://" in address:
        try:
            parts = urlsplit(address)
            host = parts.hostname
        except ValueError:
            return None, ""
        if parts.scheme.lower() not in SCHEMES or not host:
            return None, ""
        return host, parts.path
    m = _SHORT.match(address)
    return (m.group("host"), m.group("path").split("#", 1)[0].split("?", 1)[0]) if m else (None, "")


def slug(address: str | None, *, host: str = HOST) -> str | None:
    """`owner/name` of the repository on `host` that a remote address names, with its case kept, or
    None when the address is not one (another host, a local path, a page inside a repository)."""
    text = (address or "").strip()
    if not text:
        return None
    found, path = _path_of(text)
    if found is None or found.lower() != host.lower():
        return None
    parts = [p for p in path.split("/") if p]
    if len(parts) != 2:
        return None
    owner, name = parts[0], parts[1].removesuffix(".git")
    if not name or name in (".", "..") or not _PART.match(owner) or not _PART.match(name):
        return None
    return f"{owner}/{name}"


#: first path parts of github.com that are GitHub's own pages, never an owner
RESERVED = frozenset({
    "about", "account", "apps", "blog", "codespaces", "collections", "contact", "customer-stories",
    "dashboard", "education", "enterprise", "events", "explore", "features", "issues", "join", "login",
    "logout", "marketplace", "mobile", "new", "nonprofit", "notifications", "organizations", "orgs",
    "pricing", "pulls", "readme", "search", "security", "settings", "signup", "site", "sponsors", "stars",
    "team", "topics", "trending", "users", "watching",
})
#: a link to github.com in free text: the host must start a word, so notgithub.com and gist.github.com
#: are not read, and the two path parts after it are the owner and the name
_IN_TEXT = re.compile(r"(?<![A-Za-z0-9.-])(?:[A-Za-z+]+://)?(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)",
                      re.IGNORECASE)


def named_in(text: str | None) -> list[str]:
    """Every repository a free text links to on github.com, as `owner/name` with its case kept, in the
    order of its first mention, each once (names that differ only in case are one repository).

    A link to a page inside a repository names that repository (`github.com/owner/name/pull/3` reads
    `owner/name`), a scheme and `www.` are optional, a `.git` and the full stops that end a sentence are
    dropped, and a link whose first part is one of GitHub's own pages (`github.com/orgs/x/people`,
    `github.com/settings/keys`) is skipped. Another host, a subdomain such as gist.github.com or
    api.github.com, and a profile link with no second part name no repository. Unlike `slug`, which reads
    one remote address, this reads text such as an email or a comment."""
    found: dict[str, str] = {}
    for m in _IN_TEXT.finditer(text or ""):
        owner, name = m.group(1), m.group(2).removesuffix(".git").rstrip(".")
        name = name.removesuffix(".git")
        if owner.lower() in RESERVED or owner in (".", "..") or not name or not _PART.match(owner) \
                or not _PART.match(name):
            continue
        found.setdefault(f"{owner}/{name}".lower(), f"{owner}/{name}")
    return list(found.values())


class NoAnswer(Exception):
    """git did not say what the remote is: it took too long, a signal ended it, or it did not start."""


def read(folder: str, remote: str = "origin", *, env: dict | None = None, run=subprocess.run,
         timeout_s: float = TIMEOUT_S, host: str = HOST) -> tuple[str | None, str]:
    """(`owner/name`, "") of the repository the folder's `remote` names, or (None, why): git could not
    run or read the folder, the remote does not exist, or its address is not one on `host`."""
    try:
        return ask(folder, remote, env=env, run=run, timeout_s=timeout_s, host=host)
    except NoAnswer as e:
        return None, str(e)


def ask(folder: str, remote: str = "origin", *, env: dict | None = None, run=subprocess.run,
        timeout_s: float = TIMEOUT_S, host: str = HOST) -> tuple[str | None, str]:
    """As `read`, for a caller that must not take no answer for "no repository": NoAnswer is raised then."""
    try:
        p = run(["git", "-C", str(folder), "remote", "get-url", remote], capture_output=True, text=True,
                timeout=timeout_s, env=env)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        raise NoAnswer(f"git could not read the remote {remote} of {folder}: {e}") from e
    if p.returncode < 0:
        raise NoAnswer(f"git could not read the remote {remote} of {folder}: signal {-p.returncode} ended it")
    if p.returncode != 0:
        said = ((p.stderr or "").strip().splitlines() or [f"git exited {p.returncode}"])[0]
        return None, f"git could not read the remote {remote} of {folder}: {said}"
    address = (p.stdout or "").strip()
    found = slug(address, host=host)
    if found is None:
        return None, f"the remote {remote} of {folder} is {shown(address) or 'empty'}, which names no repository on {host}"
    return found, ""


def shown(address: str) -> str:
    """The address as it may be printed: a URL's user name and password are left out, since a
    remote can carry a token there."""
    if "://" not in address or "@" not in address.split("://", 1)[1].split("/", 1)[0]:
        return address
    scheme, rest = address.split("://", 1)
    netloc, _, path = rest.partition("/")
    return f"{scheme}://{netloc.rsplit('@', 1)[1]}" + (f"/{path}" if path else "")


def of_folder(folder: str, remote: str = "origin", *, env: dict | None = None, run=subprocess.run,
              timeout_s: float = TIMEOUT_S, host: str = HOST) -> str | None:
    """`owner/name` of the repository the folder's `remote` names, or None (`read` says why, and `ask` tells no answer
    from no repository)."""
    return read(folder, remote, env=env, run=run, timeout_s=timeout_s, host=host)[0]
