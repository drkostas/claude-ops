"""The token the GitHub CLI holds, or why it gave none.

`gh auth token` says "no oauth token found" in two different cases. Nobody is signed in, or the
account is signed in and the system's keychain did not answer within the three seconds gh waits for
it, which happens on a busy machine. gh drops the keychain's error, so its words and its exit code
are the same in both. A program that reads them as "not signed in" sends the user to sign in again
for nothing.

    read(host="github.com") -> (token, "") or (None, why)
    signed_in(host)         -> whether gh's own settings name an account for that host

`read` asks gh again when its settings name an account, and gives a reason that fits the case. Only
the case where no account is named advises a sign-in. The token is returned and never printed, no
reason holds it, and no reason holds the account's name. `env` is passed to gh like in every function
of this package that starts a process, and gh's settings are looked for where that environment puts
them (`GH_CONFIG_DIR`, then `XDG_CONFIG_HOME`, then `~/.config/gh`).
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

#: the host a token is asked for
HOST = "github.com"
#: how often gh is asked while its settings name an account, and the pause between two tries in seconds
TRIES, WAIT_S = 3, 2.0
#: how long one call of gh may take, in seconds
TIMEOUT_S = 20.0


def settings(env: dict | None = None) -> Path:
    """The file in which gh keeps its hosts and accounts, for this environment."""
    e = os.environ if env is None else env
    if e.get("GH_CONFIG_DIR"):
        return Path(e["GH_CONFIG_DIR"]) / "hosts.yml"
    base = Path(e["XDG_CONFIG_HOME"]) if e.get("XDG_CONFIG_HOME") else Path(e.get("HOME") or Path.home()) / ".config"
    return base / "gh" / "hosts.yml"


def signed_in(host: str = HOST, env: dict | None = None) -> bool:
    """Whether gh's settings name an account for `host`. The file holds one unindented line for each
    host with its fields indented under it, and `user` names the account in use."""
    try:
        lines = settings(env).read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    inside = False
    for line in lines:
        if line[:1] not in ("", " ", "\t", "#"):
            inside = line.strip().rstrip(":").strip("\"'").lower() == host.lower()
        elif inside and line.strip().startswith("user:") and line.split(":", 1)[1].strip().strip("\"'"):
            return True
    return False


def read(host: str = HOST, *, env: dict | None = None, run=subprocess.run, tries: int = TRIES,
         wait_s: float = WAIT_S, timeout_s: float = TIMEOUT_S, sleep=time.sleep) -> tuple[str | None, str]:
    """(gh's token for `host`, "") or (None, why it gave none). A call that gives nothing is repeated, up
    to `tries` in all, only when gh's settings name an account. One that runs into `timeout_s` is not."""
    said = ""
    for n in range(1, max(1, tries) + 1):
        try:
            p = run(["gh", "auth", "token", "--hostname", host], capture_output=True, text=True,
                    timeout=timeout_s, env=env)
        except subprocess.TimeoutExpired:
            return None, f"gh did not hand out its token within {timeout_s:g} s"
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            return None, f"gh could not run ({type(e).__name__})"
        found = (p.stdout or "").strip()
        if p.returncode == 0 and found:
            return found, ""
        said = f"exit {p.returncode}, " + ((p.stderr or "").strip().splitlines() or ["no words"])[0]
        if not signed_in(host, env):
            return None, f"no account is signed in to {host} with gh ({said}). Sign in with gh auth login"
        if n < tries:
            sleep(wait_s)
    asked = f"{tries} tries" if tries > 1 else "1 try"
    return None, (f"gh gave no token for {host} in {asked} ({said}), though its settings name a signed-in "
                  f"account. Its keychain did not answer in time, or no longer holds the token. Try again before you sign "
                  f"in again")
