"""accounts: the Claude login a Mac's chats share, the usage of each account, and when to switch.

Every Claude Code chat on a Mac reads one login, a keychain item. A person with two accounts can keep
a copy of each account's login in an item of its own, read each account's usage with its own token,
and write the other copy into the live item when the one in use runs out. Running chats move to the
new account by themselves; their Remote Control sessions do not, and need `/remote-control` again.

⛔ NEVER RENEW THE LOGIN IN USE. A renewal replaces the refresh token, and the program holding the
old one is signed out. Renew only a saved copy nobody else is using.

⚠️ THE KEYCHAIN IS NOT THE WHOLE LOGIN. Claude Code also keeps who is signed in, without any secret,
in the `oauthAccount` block of its config file (`~/.claude.json`): the account and organization ids,
the email, the profile. `/login` writes both; a program that writes only the keychain item leaves the
config naming the old account, and Claude Code then records the old account as the owner of every new
Remote Control session while the session runs on the new one, and `config.login_digest` does not move.
`read_account` and `write_account` keep that block in step (see them for how the file is written while
running Claude Code processes rewrite it).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Iterable, Mapping

from . import __version__
from .config import CLAUDE_JSON

LIVE_SERVICE = "Claude Code-credentials"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
BETA = "oauth-2025-04-20"
#: every request names itself. The token endpoint sits behind Cloudflare, which refuses Python's own
#: "Python-urllib/3.x" with 403 (error code 1010, a banned client signature), so a renewal without
#: this header failed every time while usage and profile, on another host, still answered
USER_AGENT = f"claude-ops/{__version__}"
#: an account is spent at this percent of either its 5-hour or its weekly limit
THRESHOLD = 98.0
#: a share per limit at which one account counts as full, by account name, for example
#: {"north": {"weekly": 90.0}}; a limit without one stops at the threshold
Limits = dict[str, dict[str, float]]
_LIMIT = re.compile(r"hit your (?:(session|weekly) )?limit", re.I)
#: what Claude Code's own record of a stop calls the two limits (`quotaLimits.rateLimitType`, seen since 2.1.278)
_LIMIT_TYPES = {"five_hour": "session", "seven_day": "weekly"}


#: `security find-generic-password`'s exit code when no such item exists (errSecItemNotFound)
NOT_FOUND = 44


class Unreadable(RuntimeError):
    """The keychain did not answer (locked, access refused, the command failed). Nothing is known
    about the item, which is not the same as the item being missing."""


class RateLimited(RuntimeError):
    """Anthropic answered a usage or profile read with 429. `retry_after_s` is the Retry-After
    header in seconds (None when it was missing or unreadable), and `until(now)` the time the read
    is allowed again. A caller that keeps asking every few minutes keeps the limit going, and says
    nothing about when it ends; one that waits `retry_after_s` does neither."""

    def __init__(self, retry_after_s: "int | None", url: str = ""):
        self.retry_after_s = retry_after_s
        self.url = url
        after = f"retry after {retry_after_s} s" if retry_after_s is not None else "no Retry-After"
        super().__init__(f"HTTP Error 429: rate limited ({after})")

    def until(self, now: "dt.datetime | None" = None) -> "dt.datetime | None":
        if self.retry_after_s is None:
            return None
        return (now or dt.datetime.now(dt.timezone.utc)) + dt.timedelta(seconds=self.retry_after_s)


class LoginExpired(RuntimeError):
    """The token endpoint refused a renewal with `invalid_grant`: the refresh token has expired, was
    revoked, or was already used. No later renewal brings this login back, so a caller that retries
    it every few minutes only repeats the refusal. Only a new sign-in makes a new login
    (`sign_in.SignIn`). `detail` is the endpoint's own `error_description`, for a log."""

    def __init__(self, detail: str = ""):
        self.detail = detail
        said = f" ({detail})" if detail else ""
        super().__init__(f"the refresh token is no longer accepted{said}; only a new sign-in makes a new login")


def _grant_refused(raw: bytes) -> "LoginExpired | None":
    """LoginExpired when a token endpoint's error answer `raw` is OAuth's `invalid_grant`, else None.
    Any other refusal (a malformed request, a blocked client, an outage) may pass on a later try."""
    try:
        body = json.loads(raw or b"{}")
    except Exception:  # noqa: BLE001 - an answer that is not JSON says nothing about the grant
        return None
    if not isinstance(body, dict) or body.get("error") != "invalid_grant":
        return None
    return LoginExpired(str(body.get("error_description") or "")[:200])


def _read_answer(e: urllib.error.HTTPError) -> "tuple[bytes, urllib.error.HTTPError]":
    """The error answer's body, and an HTTPError with the same address, code, reason and headers whose
    body can still be read. Reading an HTTPError's body uses it up, and setting its `fp` afterwards
    does not give it back, because the error reads through a wrapper that keeps the first file. An
    error made with no file has no body, and Python 3.9 keeps no address on it, so it is given back
    as it is."""
    if e.fp is None:
        return b"", e
    try:
        raw = e.read() or b""
    except Exception:  # noqa: BLE001 - a body that cannot be read is an empty one
        raw = b""
    return raw, urllib.error.HTTPError(e.url, e.code, e.msg, e.hdrs, io.BytesIO(raw))


def retry_after_seconds(value: "str | None", now: "dt.datetime | None" = None) -> "int | None":
    """The seconds a Retry-After header asks for: a number of seconds, or an HTTP date read against
    `now` (never negative). None when the header is missing or unreadable."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return int(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    now = now or dt.datetime.now(dt.timezone.utc)
    return max(0, int((when - now).total_seconds()))


def read_item(service: str, account: str, *, run=subprocess.run,
              env: Mapping[str, str] | None = None, strict: bool = False) -> dict | None:
    """A keychain item's JSON, or None when it is missing or not JSON.

    With `strict`, a read that fails for any reason other than the item not existing raises
    Unreadable, so a caller can tell "there is no such login" from "the keychain did not answer".
    A monitor that reads the second as the first says a login is gone when it only could not look."""
    r = run(["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True, text=True, env=env)
    if r.returncode != 0:
        if strict and r.returncode != NOT_FOUND:
            raise Unreadable((r.stderr or "").strip()[:200] or f"security exited {r.returncode}")
        return None
    try:
        return json.loads(r.stdout)
    except ValueError:
        return None


#: the longest line `security -i` reads whole; a longer one is cut, and the item is saved cut
STDIN_LIMIT = 4032


def write_item(service: str, account: str, data: dict, *, run=subprocess.run,
               env: Mapping[str, str] | None = None) -> bool:
    """Create or replace a keychain item, and read it back. The secret goes to `security -i` on
    stdin, so it is never on a command line another process can read.

    It is sent as quoted text, not hex: a Claude login is about 2,000 characters of JSON, twice that
    in hex, and `security -i` cuts a line longer than STDIN_LIMIT, which saved a cut login. A login
    too long even as text is refused (ValueError), never sent on a command line instead."""
    text = json.dumps(data, separators=(",", ":"))
    quoted = text.replace("\\", "\\\\").replace('"', '\\"')
    line = f'add-generic-password -U -s "{service}" -a "{account}" -w "{quoted}"\n'
    if len(line) > STDIN_LIMIT:
        raise ValueError(f"the item is {len(text)} characters, too long for security -i; "
                         "it is never written on a command line")
    r = run(["security", "-i"], input=line, capture_output=True, text=True, env=env)
    return r.returncode == 0 and read_item(service, account, run=run, env=env) == data


def _get(url: str, token: str, fetch) -> dict:
    """One authenticated GET. A 429 is raised as RateLimited with its Retry-After, so the caller can
    wait that long instead of asking again; every other HTTP error is raised as it came."""
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "anthropic-beta": BETA,
                                                  "User-Agent": USER_AGENT})
    try:
        with fetch(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 429:
            header = e.headers.get("Retry-After") if e.headers is not None else None
            raise RateLimited(retry_after_seconds(header), url) from None
        raise


def _when(s: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(s) if s else None


#: the response's own keys for the two account-wide limits, and the names this module gives them
WIDE = (("five_hour", "session"), ("seven_day", "weekly"))
#: the kinds of row in the response's limits list that are those same account-wide limits
WIDE_KINDS = {"five_hour": "session", "session": "session", "weekly_all": "weekly", "weekly": "weekly"}


def usage(token: str, *, fetch=urllib.request.urlopen) -> dict:
    """Every limit the token's account reports, by name: {"session": (percent, resets_at), "weekly":
    (percent, resets_at), ...}. "session" and "weekly" are always present. One the account does not
    report now is (None, None): a limit that does not bind (the read worked, there is no such limit),
    which is not a failed read. Every further row of the response's limits list is an entry of its
    own, named by `limit_name` ("weekly/fable" for a weekly limit on one model), so no row goes
    unread. Raises RateLimited (with the seconds to wait) when Anthropic answers 429."""
    return limits_in(_get(USAGE_URL, token, fetch))


def _limit(w: dict, key: str) -> tuple:
    pct = w.get(key)
    return (None, None) if pct is None else (float(pct), _when(w.get("resets_at")))


def limits_in(d: dict) -> dict:
    """The limits of one usage response (see `usage`)."""
    out = {}
    for key, name in WIDE:
        w = d.get(key)
        out[name] = _limit(w, "utilization") if isinstance(w, dict) else (None, None)
    for row in d.get("limits") or []:
        if not isinstance(row, dict):
            continue
        name = limit_name(row)
        if name in out and out[name][0] is not None:
            continue                      # the account-wide limit, already read from its own key
        out[name] = _limit(row, "percent")
    return out


def limit_name(row: dict) -> str:
    """The name of one row of the response's limits list: "session" or "weekly" for the account-wide
    limits, else the row's group (or the first word of its kind) and its scope, lower case, joined by
    a slash ("weekly/fable" for a weekly limit on one model, "weekly/cowork" for one on a surface).
    The group is in front so a reader can tell a scoped limit's account-wide limit, and every row
    gets a name, so a kind this module does not know is still read."""
    kind = str(row.get("kind") or "")
    scope = row.get("scope") if isinstance(row.get("scope"), dict) else {}
    if kind in WIDE_KINDS and not scope:
        return WIDE_KINDS[kind]
    group = str(row.get("group") or kind.split("_", 1)[0] or "limit").lower()
    model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
    part = model.get("display_name") or model.get("id") or scope.get("surface") or kind or "scoped"
    return f"{group}/{str(part).lower().replace(' ', '-')}"


def wide_rows(u: "dict | None") -> dict:
    """The limits of `u` that can stop the whole account: the ones it reports, without the scoped ones. A
    (None, None) entry is a limit it does not report now, and a row scoped to one model or surface
    limits that model or surface only, so it must not move or pause work on another."""
    return {n: (p, r) for n, (p, r) in (u or {}).items() if p is not None and "/" not in n}


def scoped_rows(u: "dict | None") -> dict:
    """The rows of `u` scoped to one model or surface that the account reports, by name. They are for a
    caller to show, or to warn about when work actually runs on that model. Nothing here acts on them."""
    return {n: (p, r) for n, (p, r) in (u or {}).items() if p is not None and "/" in n}


def login_for(account: str, items: list[tuple[str, str]], *, run=subprocess.run,
              fetch=urllib.request.urlopen, env: Mapping[str, str] | None = None) -> dict | None:
    """The first saved login among `items` ((service, account name) keychain pairs, in order) whose
    profile is the account with uuid `account`, or None. A missing item, or a token the profile
    refuses (expired), is passed over; nothing is renewed here."""
    for service, name in items:
        login = read_item(service, name, run=run, env=env)
        token = ((login or {}).get("claudeAiOauth") or {}).get("accessToken")
        if not token:
            continue
        try:
            if profile(token, fetch=fetch)["uuid"] == account:
                return login
        except Exception:  # noqa: BLE001 - a refused token says nothing about whose it is
            continue
    return None


def profile(token: str, *, fetch=urllib.request.urlopen) -> dict:
    """{"email", "uuid", "org"} of the token's account. Raises RateLimited on a 429, as `usage` does."""
    d = _get(PROFILE_URL, token, fetch)
    account, org = d.get("account") or {}, d.get("organization") or {}
    return {"email": account.get("email"), "uuid": account.get("uuid"), "org": org.get("uuid")}


def renew(login: dict, *, fetch=urllib.request.urlopen, now: dt.datetime | None = None) -> dict:
    """The login renewed with its refresh token (never the login in use, see the module's note).
    Raises LoginExpired when the endpoint refuses the refresh token itself (`invalid_grant`), which no
    retry changes. Any other refusal is raised as an HTTPError with its code, headers and body."""
    o = dict(login["claudeAiOauth"])
    body = json.dumps({"grant_type": "refresh_token", "refresh_token": o["refreshToken"],
                       "client_id": CLIENT_ID, "scope": " ".join(o.get("scopes") or [])}).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
    try:
        with fetch(req, timeout=15) as r:
            t = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code not in (400, 401):
            raise
        raw, kept = _read_answer(e)
        gone = _grant_refused(raw)
        if gone is not None:
            raise gone from e
        raise kept.with_traceback(e.__traceback__) from None
    now = now or dt.datetime.now(dt.timezone.utc)
    o.update(accessToken=t["access_token"], refreshToken=t.get("refresh_token", o["refreshToken"]),
             expiresAt=int((now.timestamp() + int(t.get("expires_in", 0))) * 1000))
    return {**login, "claudeAiOauth": o}


def expired(login: dict, now: dt.datetime, margin_s: int = 600) -> bool:
    """Whether the login's access token has expired, or will within `margin_s`."""
    exp = (login.get("claudeAiOauth") or {}).get("expiresAt") or 0
    return exp / 1000 <= now.timestamp() + margin_s


def _moment(ms) -> "dt.datetime | None":
    """A time in milliseconds since the epoch as an aware UTC datetime, or None for anything else,
    including a number no datetime can hold (1e20, infinity, NaN), so a corrupt field never stops a read."""
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not ms > 0:
        return None
    try:
        return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc)
    except (OverflowError, ValueError, OSError):
        return None


def refresh_ends(login: "dict | None") -> "dt.datetime | None":
    """When the login's refresh token stops being accepted, from its `refreshTokenExpiresAt`
    (milliseconds since the epoch), or None when the login does not say.

    Renewing the access token does not move this time. After it, the token endpoint refuses the
    refresh token (`LoginExpired`) and only a new sign-in makes a new login. A caller that knows the
    time can ask for that sign-in a day or two before it, rather than after the login has stopped."""
    return _moment(((login or {}).get("claudeAiOauth") or {}).get("refreshTokenExpiresAt"))


def renewable(login: "dict | None", now: dt.datetime) -> "bool | None":
    """Whether a renewal can still give the login a new access token: it holds a refresh token, and
    that token's end (`refresh_ends`) is after `now`. False without a refresh token or once the end
    has passed, and None when it holds one but does not say when it ends."""
    if not ((login or {}).get("claudeAiOauth") or {}).get("refreshToken"):
        return False
    ends = refresh_ends(login)
    return None if ends is None else ends > now


def describe(login: "dict | None", now: dt.datetime) -> dict:
    """What a person may read about a saved login, never a token: whether there is one, when its
    access token and its refresh token end (ISO 8601 in UTC, or None when the login does not say),
    and whether it can be renewed (`renewable`)."""
    o = (login or {}).get("claudeAiOauth") or {}
    access, refresh = _moment(o.get("expiresAt")), refresh_ends(login)
    return {"login": bool(o.get("accessToken") or o.get("refreshToken")),
            "access_ends": access.isoformat() if access else None,
            "refresh_ends": refresh.isoformat() if refresh else None,
            "renewable": renewable(login, now) if login else False}


def stop_for(limits: "Limits | None", account: str, name: str, threshold: float = THRESHOLD) -> float:
    """The share at which `account`'s `name` limit ("session" or "weekly") counts as full: its own
    in `limits`, else `threshold`."""
    return float(((limits or {}).get(account) or {}).get(name, threshold))


def usable_at(u: dict | None, now: dt.datetime, threshold: float = THRESHOLD,
              stops: dict[str, float] | None = None) -> dt.datetime | None:
    """When the account can next be used: now while every limit that binds it (`wide_rows`) is under
    `threshold` (or under the limit's own share in `stops`, by limit name), otherwise the latest reset
    among the limits at or over it. None when its usage is unknown."""
    if not u:
        return None
    full = [resets for name, (pct, resets) in wide_rows(u).items() if pct >= (stops or {}).get(name, threshold)]
    if not full:
        return now
    if any(r is None for r in full):
        return None
    return max(full)


#: an account is switched to only while its weekly limit is under this share: one near its weekly
#: limit would be spent by the switch and then locked for days. Its session limit needs only to be
#: usable (under the threshold), since that limit resets within hours either way
FLOOR = 90.0
#: a block on the session limit alone that resets within this is waited out, not switched away from:
#: a switch moves every chat, and an hour's pause costs less than that
SHORT_WAIT = dt.timedelta(minutes=60)
#: a share of the weekly limit at which an account counts as held, the value this module suggests for
#: `decide`'s `holds`. A user who slows the sessions down from some share onwards, to make the rest of
#: the week last, gets little from the account's last points while another account has a week to
#: spend. Nothing is held unless the caller names the account in `holds`
HOLD = 80.0


@dataclass(frozen=True)
class Decision:
    """What to do about the account in use. `action` is "stay", "switch" (to `account`) or "pause"
    (until `until`, the reset waited for; `account` is then the one whose reset it is, the one to
    switch to at that time when it is not the one in use). `reason` says why in one line."""
    action: str
    account: str | None = None
    until: dt.datetime | None = None
    reason: str = ""


def _share(pct: float, resets: dt.datetime | None, now: dt.datetime) -> float:
    """A limit's share now: a reset that has passed empties it, whatever the last reading said."""
    return 0.0 if resets is not None and resets <= now else pct


def _bar(name: str, floor: float, threshold: float, stops: dict[str, float] | None = None) -> float:
    """What a limit must be under for the account to count as having room: the floor on the weekly
    limit, the threshold on the session one, and never more than the limit's own share in `stops`."""
    bar = floor if name == "weekly" else threshold
    return min(bar, (stops or {}).get(name, bar))


def _room(u: dict, now: dt.datetime, floor: float, threshold: float,
          stops: dict[str, float] | None = None) -> bool:
    return all(_share(pct, r, now) < _bar(name, floor, threshold, stops) for name, (pct, r) in wide_rows(u).items())


def _wide(u: dict, name: str) -> tuple:
    """An account-wide limit of `u` for sorting: one it does not report reads as empty."""
    pct, r = u.get(name) or (None, None)
    return (0.0, None) if pct is None else (pct, r)


def _words(u: dict) -> str:
    """The limits that bind an account, in a line: "6% session, 40% weekly"."""
    return ", ".join(f"{pct:.0f}% {name}" for name, (pct, _r) in wide_rows(u).items()) or "no limit reported"


def _room_at(u: dict, now: dt.datetime, floor: float, threshold: float,
             stops: dict[str, float] | None = None) -> dt.datetime | None:
    """When the account has room: now, or the latest reset among the limits at or over their bar;
    None when such a reset is unknown."""
    full = [r for name, (pct, r) in wide_rows(u).items() if _share(pct, r, now) >= _bar(name, floor, threshold, stops)]
    if not full:
        return now
    return None if any(r is None for r in full) else max(full)


def _clock(at: dt.datetime | None) -> str:
    """A time of day for a reason a person reads, in this machine's own time zone. The usage API gives its resets in
    UTC, and a reason that named the hour as it came sent people away for the wrong hours."""
    return at.astimezone().strftime("%H:%M") if at else "an unknown time"


def _next_reset(u: dict, now: dt.datetime) -> dt.datetime | None:
    """The soonest reset still ahead among an account's limits, or None when none is known."""
    ahead = [r for _name, (_pct, r) in wide_rows(u).items() if r is not None and r > now]
    return min(ahead) if ahead else None


def _most_room_first(others: dict[str, dict], names: Iterable[str], now: dt.datetime) -> list[str]:
    """`names` in the order a switch prefers them: the lowest weekly share first, then the lowest session share."""
    return sorted(names, key=lambda n: (_share(*_wide(others[n], "weekly"), now), _share(*_wide(others[n], "session"), now)))


def _held_move(current: str, mine: dict, usages: dict[str, dict | None], now: dt.datetime, *, threshold: float,
               floor: float, limits: Limits | None, not_yet: set, holds: Mapping[str, float]) -> Decision:
    """`decide`'s answer for an account in use none of whose limits is spent: stay, or, when it is held
    (`holds` in `decide`), switch to the account with the most room among those under their own share."""
    hold = holds.get(current)
    weekly = wide_rows(mine).get("weekly")
    share = _share(*weekly, now) if weekly else None
    if hold is None or share is None or share < hold:
        return Decision("stay", reason=f"{current} has room")
    held = f"{current} is held at {share:g}% of its weekly limit (held from {hold:g}%)"
    others = {n: u for n, u in usages.items() if n != current and u is not None}
    room = _most_room_first(others, (n for n, u in others.items() if n not in not_yet and _room(
        u, now, min(floor, holds.get(n, floor)), threshold, (limits or {}).get(n))), now)
    if room:
        return Decision("switch", room[0], None, f"{held}; {room[0]} has room ({_words(others[room[0]])})")
    return Decision("stay", reason=f"{held}, and no other account is under its own share")


def decide(current: str, usages: dict[str, dict | None], now: dt.datetime, *, hit: "bool | str" = False,
           threshold: float = THRESHOLD, floor: float = FLOOR,
           short_wait: dt.timedelta = SHORT_WAIT, limits: "Limits | None" = None,
           not_yet: "Iterable[str]" = (), holds: Mapping[str, float] | None = None) -> Decision:
    """The action for the account in use, decided against every account's usage, never from its own
    alone. It is spent when a limit of its is at `threshold`, or a chat hit its limit (`hit`: True,
    or the limit's name, "session" or "weekly", when the stop said which). `limits` gives an account
    a share of its own per limit, for example {"north": {"weekly": 90.0}}: that account is spent at
    it, and has room only under it, while every other limit keeps `threshold`.

    Then, in this order: a block on the session limit alone that resets within `short_wait` is
    waited out (pause); an account with room (its weekly limit under `floor`, its session limit
    under `threshold`) is switched to, the one with the most weekly room first; with none, the wait is for the earliest time any account has
    room again, and that account is the one to switch to then. An account whose usage is unknown
    is never switched to, and one in use whose usage is unknown is left alone unless a chat hit
    its limit.

    `not_yet` names accounts that are not switched to now even when their usage reads as room, for
    example one the chats were just moved off because it refused them while it still read under its
    limits. Their reset still counts when the wait is chosen: the time an account reads as having room
    again, or for one that already reads as room, its soonest reset ahead, since that is the first time a
    new reading can show the refusal is over. Leaving such an account out of `usages` instead drops its
    reset from the wait, so a pause can name a later reset than the one that actually ends it.

    `holds` gives an account a share of its weekly limit at which it counts as held, for example
    {"north": HOLD, "south": HOLD}. The account in use is held while its weekly limit is at or above
    its share and no limit of its is spent. A held account is left for another that reads under its
    own share (its weekly limit under that share and under `floor`, its session limit under the
    threshold), the one with the most weekly room first. An account named in `holds` and at or above
    its share is never switched to on that account's behalf, so two held accounts stay where they are
    rather than move the sessions back and forth. The stop works as before for a held account that
    reaches it. An account not named in `holds` is never held, which keeps a caller that passes no
    `holds` exactly where it was."""
    not_yet = set(not_yet or ())
    mine = usages.get(current)
    if mine is None and not hit:
        return Decision("stay", reason=f"{current}'s usage is unknown")
    spent = {name: r for name, (pct, r) in wide_rows(mine or {}).items()
             if _share(pct, r, now) >= stop_for(limits, current, name, threshold)}
    if hit and not spent:
        kind = hit if hit in ("session", "weekly") else "session"
        spent = {kind: ((mine or {}).get(kind) or (None, None))[1]}
    if not spent:
        return _held_move(current, mine, usages, now, threshold=threshold, floor=floor, limits=limits,
                          not_yet=not_yet, holds=holds or {})
    blocked = ", ".join(f"{k} limit" for k in spent)
    others = {n: u for n, u in usages.items() if n != current and u is not None}
    room = _most_room_first(others, (n for n, u in others.items()
                                     if n not in not_yet and _room(u, now, floor, threshold, (limits or {}).get(n))), now)
    session_only = set(spent) == {"session"}
    reset = spent.get("session")
    if session_only and reset is not None and reset <= now + short_wait:
        return Decision("pause", current, reset,
                        f"{current}'s session limit resets at {_clock(reset)}, within the hour")
    if room:
        u = others[room[0]]
        return Decision("switch", room[0], None,
                        f"{current} is at its {blocked}; {room[0]} has room ({_words(u)})")
    # nowhere has room: wait for the earliest time an account has it, the one in use included
    waits = {}
    own = reset if session_only else max((r for r in spent.values() if r is not None), default=None)
    if own is not None:
        waits[current] = own
    for n, u in others.items():
        at = _room_at(u, now, floor, threshold, (limits or {}).get(n))
        if n in not_yet and (at is None or at <= now):
            at = _next_reset(u, now)
        if at is not None:
            waits[n] = at
    if not waits:
        return Decision("pause", current, None, f"{current} is at its {blocked}, and no reset time is known")
    name = min(waits, key=waits.get)
    at = waits[name]
    what = "the same account" if name == current else f"{name}, to switch to then"
    return Decision("pause", name, at,
                    f"{current} is at its {blocked} and no account has room; the earliest reset is "
                    f"{what} at {_clock(at)}")


#: how far back `burn` measures the pace of the weekly limits
BURN_WINDOW = dt.timedelta(hours=3)
#: points of an account's weekly share that `pace` keeps clear of the account's own stop
PACE_MARGIN = 5.0


def burn(readings: Mapping[str, Iterable[tuple[float, dt.datetime]]], now: dt.datetime,
         window: dt.timedelta = BURN_WINDOW) -> float | None:
    """Points of weekly share spent per hour over the `window` before `now`, across every account.

    `readings` maps an account to its weekly shares, each with the time it was first read, in any
    order. A share stands from that time until the next reading, so a store that writes a reading
    only when it changes is read as it is. Each account adds its rises over the window, measured from
    the share it stood at when the window began (its newest reading at or before the window's start).
    A fall is a reset and spends nothing. An account with no reading that old adds only the rises
    between its readings inside the window. Readings after `now` are left out.

    None when no account has a reading at or before the window's start: the window is then not
    covered, and a pace from part of it would be a guess."""
    start = now - window
    covered, spent = False, 0.0
    for rows in readings.values():
        seen = sorted((at, float(share)) for share, at in rows if at <= now)
        before = [share for at, share in seen if at <= start]
        steps = [share for at, share in seen if at > start]
        if before:
            covered = True
            steps = [before[-1], *steps]
        spent += sum(b - a for a, b in zip(steps, steps[1:]) if b > a)
    return spent / (window.total_seconds() / 3600) if covered else None


@dataclass(frozen=True)
class NextSwitch:
    """`next_switch`'s answer: when `decide` first says "switch", and to which `account`. `estimated` is True when that
    moment rests on the pace the account in use is spent at, and False when it follows from a reset alone."""
    at: dt.datetime
    account: str
    estimated: bool = False


def next_switch(current: str, usages: dict[str, dict | None], now: dt.datetime, *, burn: float | None = None,
                not_yet: "Iterable[str]" = (), moments: "Iterable[dt.datetime]" = (),
                settings: "Mapping | Callable[[dt.datetime], Mapping] | None" = None) -> NextSwitch | None:
    """The first moment ahead at which `decide` says "switch", from the readings of now, or None when that does not come
    before the weekly reset of the account in use. It is for a person or a program that wants to know when the sessions
    move, and it asks `decide` itself at each moment where the answer can change, so it holds no rule of its own.

    Those moments are the resets of every account, the session reset of the account in use among them, the times at which
    the account in use reaches its hold and its stop at `burn` (points of its weekly limit an hour, as the function `burn`
    gives it), and any further `moments` the caller knows of. Without `burn` the account in use counts as standing still.

    `settings` holds the `threshold`, `floor`, `short_wait`, `limits` and `holds` that `decide` is called with. When they
    change at a known time, give a function that takes a moment and returns the settings of that moment, and name the
    time in `moments`. An account in `not_yet` is switched to only after a reset of its own.

    None as well when the weekly limit or the weekly reset of the account in use is unknown or its reset has passed, and
    when a switch is due now, since the next look makes it. An account whose usage is unknown, or whose weekly reset has
    passed since it was read, is never the one that is named."""
    def weekly(u: dict | None) -> tuple:
        return wide_rows(u or {}).get("weekly") or (None, None)

    share, ends = weekly(usages.get(current))
    if share is None or ends is None or ends <= now:
        return None
    known = {n: u for n, u in usages.items() if u and not ((r := weekly(u)[1]) is not None and r <= now)}
    resets = {n: [r for _pct, r in wide_rows(u).values() if r is not None and r > now] for n, u in known.items()}
    rule = settings if callable(settings) else lambda _at: settings or {}

    def says(at: dt.datetime, spent: float) -> Decision:
        """`decide` at that moment, with the account in use at `spent` of its week."""
        wait = [n for n in not_yet if not any(r <= at for r in resets.get(n, ()))]
        mine = {**known[current], "weekly": (spent, ends)}
        return decide(current, {**known, current: mine}, at, not_yet=wait, **rule(at))

    def pace(at: dt.datetime) -> float:
        # rounded, so that the time at which a share is reached reads as that share and not as a hair under it
        return share if not burn or burn < 0 else round(share + burn * ((at - now).total_seconds() / 3600), 6)

    if says(now, share).action == "switch":
        return None
    # its own too: with its session limit full, `decide` waits for that reset and switches there when it is near
    ahead = {r for times in resets.values() for r in times} | {m for m in moments if m > now}
    if burn and burn > 0:
        for s in [rule(at) for at in {now, *ahead}]:
            for bar in ((s.get("holds") or {}).get(current),
                        stop_for(s.get("limits"), current, "weekly", s.get("threshold", THRESHOLD))):
                if bar is not None and bar > share:
                    ahead.add(now + dt.timedelta(hours=(bar - share) / burn))
    for at in sorted(m for m in ahead if m < ends):
        d = says(at, share)
        if d.action == "switch":
            return NextSwitch(at, d.account)
        d = says(at, pace(at))
        if d.action == "switch":
            return NextSwitch(at, d.account, estimated=True)
    return None


@dataclass(frozen=True)
class Pace:
    """`pace`'s answer. `hold` is True when the room cannot cover the burn until `until`, False when
    it can, and None when that cannot be told, with `reason` saying why in a line. `room` is the points
    every account can still spend before its stop less the margin, added up, and `need` is `burn`
    times the hours until `until`, the soonest weekly reset ahead of any account. `left` gives each
    account's weekly room left (100 minus its share) and `resets` each account's weekly reset."""
    hold: bool | None
    reason: str
    room: float | None = None
    need: float | None = None
    burn: float | None = None
    until: dt.datetime | None = None
    left: Mapping[str, float] | None = None
    resets: Mapping[str, dt.datetime | None] | None = None


def pace(usages: dict[str, dict | None], now: dt.datetime, *, burn: float | None,
         limits: Limits | None = None, threshold: float = THRESHOLD, margin: float = PACE_MARGIN,
         not_yet: Iterable[str] = ()) -> Pace:
    """Whether the weekly room left on every account lasts until the next weekly reset at the present
    pace, so sessions are slowed only when it does not.

    Each account's room is its weekly stop (its own share in `limits`, else `threshold`) less `margin`
    less its weekly share now, never below 0, and the room is the sum over the accounts. An account in
    `not_yet` adds none, since the sessions cannot move to it now. The need is `burn` (points an hour,
    see `burn`) times the hours until the soonest weekly reset ahead of any account, the first time
    any account has a week to spend again. `hold` is True when the room is less than the need.

    A point is one percent of an account's own week, so accounts whose weeks differ in size are added
    up as if they were the same size.

    Nothing is held on a guess. `hold` is None when `burn` is None, when an account's usage is
    unknown or does not report its weekly limit, or when no weekly reset ahead is known."""
    if burn is None:
        return Pace(None, "the pace is not known, because no weekly reading is old enough to measure it from")
    not_yet = set(not_yet or ())
    left: dict = {}
    resets: dict = {}
    room = 0.0
    for name, u in usages.items():
        weekly = wide_rows(u).get("weekly")
        if weekly is None:
            return Pace(None, f"{name}'s weekly usage is unknown", burn=burn)
        share = _share(*weekly, now)
        left[name], resets[name] = 100.0 - share, weekly[1]
        if name not in not_yet:
            room += max(0.0, stop_for(limits, name, "weekly", threshold) - margin - share)
    ahead = {n: r for n, r in resets.items() if r is not None and r > now}
    if not ahead:
        return Pace(None, "no weekly reset ahead is known", room=room, burn=burn, left=left, resets=resets)
    first = min(ahead, key=ahead.get)
    until = ahead[first]
    hours = (until - now).total_seconds() / 3600
    need = burn * hours
    hold = room < need
    words = (f"{room:.1f} points of weekly room before the stops, and {burn:.1f} points an hour for the "
             f"{hours:.1f} hours until {first}'s weekly reset at {_clock(until)} needs {need:.1f}")
    return Pace(hold, f"{words}, {'more than' if hold else 'within'} the room", room=room, need=need,
                burn=burn, until=until, left=left, resets=resets)


#: points before the weekly stop at which `level` rises to 1, 2 and 3: a first warning, a time to finish
#: what is open, and a last margin in which only what is already done is delivered
LEVELS = (25.0, 10.0, 3.0)


@dataclass(frozen=True)
class Level:
    """`level`'s answer. `level` is 0 while another account can still take the sessions at the hold,
    then 1 up to len(points) as the weekly room left comes within each of the points, and None when
    that cannot be told, with `reason` saying why in a line. `left` is the points of weekly room the
    sessions can still use before the stops, `counted` the accounts that room is on, and `to` the
    account the sessions move to at the hold when the level is 0 for that reason."""
    level: int | None
    reason: str
    left: float | None = None
    counted: tuple[str, ...] = ()
    to: str | None = None


def level(current: str, usages: dict[str, dict | None], now: dt.datetime, *,
          holds: Mapping[str, float] | None = None, limits: "Limits | None" = None,
          threshold: float = THRESHOLD, floor: float = FLOOR, points: Iterable[float] = LEVELS,
          not_yet: Iterable[str] = ()) -> Level:
    """How close the sessions are to the end of the weekly room they can still use, as a level, so a
    caller can slow down in steps rather than at a projected pace.

    The level is 0 while `decide`'s held switch would move the sessions now, which is when the account in
    use is at or over its share in `holds` and another account has room under its own share (its weekly
    limit under that share and `floor`, and its session limit under `threshold`). That answer is asked of
    the same code `decide` uses, so `Level.to` is always the account `decide` would switch to.
    Otherwise the room left is the points before the weekly stop (its share in `limits`, else
    `threshold`) of the account in use, plus those of every other account still under its own share
    in `holds` (and under `floor`). An account past its hold is room the user keeps back, so once no
    other account is under its hold the levels count the account in use alone, and reach each mark
    at that account's own stop minus the points. An account with no share in `holds` counts while
    its weekly limit is under `floor`, the room `decide` still switches to at the stop. The level is
    then how many of `points` the room is at or under: with the default LEVELS, 1 at 25 points, 2
    at 10 and 3 at 3. When `decide` does switch at the stop to an account past its hold, the room
    that account still has is counted from then on, so the level can step back down once.

    Only the weekly limit counts, since the session limit resets within hours either way. An account
    whose usage is unknown, or in `not_yet`, adds no room, as `decide` never switches to it. The level
    is None when the account in use has no known weekly usage."""
    marks = sorted((float(p) for p in points), reverse=True)
    not_yet = set(not_yet or ())
    holds = holds or {}
    weekly = wide_rows(usages.get(current)).get("weekly")
    if weekly is None:
        return Level(None, f"{current}'s weekly usage is unknown")
    others = {n: wide_rows(u).get("weekly") for n, u in usages.items() if n != current and n not in not_yet}
    shares = {n: _share(*w, now) for n, w in others.items() if w is not None}
    move = _held_move(current, usages.get(current) or {}, usages, now, threshold=threshold, floor=floor,
                      limits=limits, not_yet=not_yet, holds=holds)
    if move.action == "switch":
        return Level(0, f"{move.reason}, so the sessions move there now", counted=(current, move.account),
                     to=move.account)
    room = {current: _share(*weekly, now),
            **{n: sh for n, sh in shares.items() if sh < min(floor, holds.get(n, floor))}}
    left = sum(max(0.0, stop_for(limits, n, "weekly", threshold) - sh) for n, sh in room.items())
    reached = sum(1 for m in marks if left <= m)
    unknown = sorted(n for n, w in others.items() if w is None)
    words = f"{left:.1f} points of weekly room before the stops, on {', '.join(room)}"
    if unknown:
        words += f" ({', '.join(unknown)} not counted, since its usage is unknown)"
    return Level(reached, f"{words}, level {reached}", left=left, counted=tuple(room))


#: the share of a model's own limit at which sessions leave that model. The points above it stay for
#: what the person asks of that model themselves, as FLOOR keeps an account's last points
MODEL_STOP = 90.0
#: sessions that left a model go back to it only once its limit is this far under the stop, so a
#: reading that falls by a point does not move every session twice
MODEL_BACK = 5.0
#: words of a model's name that do not say which model it is
_NO_MODEL_WORDS = frozenset({"claude", "anthropic", "1m"})


def _model_words(name: str) -> list[str]:
    return [w for w in re.split(r"[^a-z0-9]+", str(name).lower()) if w and w not in _NO_MODEL_WORDS]


def same_model(a: str | None, b: str | None) -> bool:
    """Whether two model names mean one model: the same words, or one is the other cut short, as an
    alias is ("sonnet" for "claude-sonnet-5-6", and "claude-fable-5-2[1m]" for "claude-fable-5-2").
    Two versions of one family are two models."""
    x, y = _model_words(a or ""), _model_words(b or "")
    short, long = sorted((x, y), key=len)
    return bool(short) and long[:len(short)] == short


def model_row(u: dict | None, model: str) -> tuple[str, float, dt.datetime | None] | None:
    """The limit of `u` that binds the model `model` alone, as (name, percent, resets_at), or None
    when the account reports none for it. A scoped row binds a model when the words of its scope
    are the first words of the model's name, in order, so "weekly/fable" and "weekly/fable-5.2"
    both bind "claude-fable-5-2". A row scoped to another model or to a surface binds nothing, and
    neither does a row for another version whose numbers are among the model's: "weekly/opus-6"
    does not bind "claude-opus-5-6". A scope with no word, or of numbers alone, names no model.
    When several rows bind the model, the fullest one is returned."""
    want = _model_words(model)
    rows = []
    for name, (pct, resets) in scoped_rows(u).items():
        scope = _model_words(name.split("/", 1)[1])
        if any(not w.isdigit() for w in scope) and want[:len(scope)] == scope:
            rows.append((name, float(pct), resets))
    return max(rows, key=lambda r: r[1], default=None)


@dataclass(frozen=True)
class ModelLevel:
    """`model_level`'s answer. `level` is 0 up to len(points) as the model's own limit comes within
    each of the points before its stop, and None when the account's usage is unknown. `full` says the
    limit is at or over the stop. `used` is its share now, `left` the points before the stop, `row`
    the limit's name and `resets` when it empties. Those four are None when the account reports no
    limit of its own for the model, which is level 0. `reason` says it in a line."""
    level: int | None
    reason: str
    full: bool = False
    used: float | None = None
    left: float | None = None
    row: str | None = None
    resets: dt.datetime | None = None


def model_level(u: dict | None, model: str, now: dt.datetime, *, stop: float = MODEL_STOP,
                points: Iterable[float] = LEVELS) -> ModelLevel:
    """How close the model `model` is to the stop of its own limit on the account whose usage is `u`,
    in the steps `level` uses for the week: with the defaults, 1 at 65%, 2 at 80% and 3 at 87% of a
    stop at 90%. A limit whose reset has passed is empty, whatever its last reading said."""
    if not u:
        return ModelLevel(None, "the account's usage is unknown")
    row = model_row(u, model)
    if row is None:
        return ModelLevel(0, f"the account reports no limit of its own for {model}")
    name, pct, resets = row
    used = _share(pct, resets, now)
    left = max(0.0, stop - used)
    reached = sum(1 for m in points if left <= float(m))
    full = used >= stop
    words = f"{name} is at {used:g}%, {left:g} points before its stop at {stop:g}%"
    return ModelLevel(reached, words + (", so it is full" if full else f", level {reached}"), full=full,
                      used=used, left=left, row=name, resets=resets)


@dataclass(frozen=True)
class ModelChoice:
    """`model_for`'s answer. `model` is the model the sessions should run on. It is None with `known`
    True when every model of the ladder is at its stop, where only the person can choose between
    waiting and paying, and None with `known` False when the account's usage is unknown, where
    nothing should move. `passed` names the models passed over, the most wanted first, and `reason`
    says why in a line."""
    model: str | None
    reason: str
    known: bool = True
    passed: tuple[str, ...] = ()


def model_for(ladder: Iterable[str], u: dict | None, now: dt.datetime, *, current: str | None = None,
              stop: float = MODEL_STOP, back: float = MODEL_BACK,
              stops: Mapping[str, float] | None = None) -> ModelChoice:
    """The model a session should run on, from `ladder`, its models with the most wanted first: the
    first whose own limit on the account is under its stop (its own in `stops`, else `stop`). A
    model the account reports no limit for always has room.

    `current` is the model the session runs on now. A model more wanted than `current` is chosen
    only while its limit is at least `back` points under its stop. So a session that left a model
    at its stop does not go back for a reading that fell by a point, and it goes back once the limit
    has reset. Without `current`, or with one that is not on the ladder, the first model with room is
    chosen."""
    ladder = list(ladder)
    if not u:
        return ModelChoice(None, "the account's usage is unknown, so no model is chosen", known=False)
    at = next((i for i, m in enumerate(ladder) if same_model(m, current)), None)
    passed: list[str] = []
    why: list[str] = []
    for i, m in enumerate(ladder):
        lv = model_level(u, m, now, stop=float((stops or {}).get(m, stop)))
        going_back = at is not None and i < at
        if lv.full:
            passed.append(m)
            why.append(f"{lv.row} is at {lv.used:g}%")
            continue
        if going_back and lv.left is not None and lv.left < back:
            passed.append(m)
            why.append(f"{lv.row} is at {lv.used:g}%, less than {back:g} points under its stop")
            continue
        words = f"{m} has room" + (f" ({lv.row} at {lv.used:g}%)" if lv.row else " (no limit of its own)")
        return ModelChoice(m, words + (f", after {', '.join(why)}" if why else ""), passed=tuple(passed))
    return ModelChoice(None, "every model of the ladder is at its stop: " + ", ".join(why) if why else
                       "the ladder names no model", passed=tuple(passed))


def choose(current: str, usages: dict[str, dict | None], now: dt.datetime, *, hit: bool = False,
           threshold: float = THRESHOLD) -> str | None:
    """The account to switch to now, or None, by the rule before `decide`: the one in use is spent
    when it is at the threshold or a chat hit its limit (`hit`), and any other account usable now is
    taken, the one usable soonest first. `decide` is the newer rule (a weekly floor, a wait for a
    near reset); this one stays as it was for callers that have not moved to it, since a caller's
    own tests pin it."""
    mine = usable_at(usages.get(current), now, threshold)
    if not hit and (mine is None or mine <= now):
        return None                  # usable, or unknown: nothing says it is spent
    best = None
    for name, u in usages.items():
        if name == current:
            continue
        at = usable_at(u, now, threshold)
        if at is not None and at <= now and (best is None or at < best[1]):
            best = (name, at)
    return best[0] if best else None


def _stop_kind(d: dict, text: str) -> "str | None":
    """Which limit of the account an API error record says was hit ("session", "weekly", "limit"), or None. Claude
    Code writes the limit beside the sentence in `quotaLimits`, and that is read first, because the sentence is
    reworded between versions ("monthly spend limit" for the weekly one). Older records have only the sentence. A
    limit this module has no name for is left to the sentence too, since it may be one model's and not the account's."""
    q = d.get("quotaLimits")
    kind = q.get("rateLimitType") if isinstance(q, dict) and q.get("status") == "rejected" else None
    if isinstance(kind, str) and kind in _LIMIT_TYPES:      # a list or an object is no key to look up
        return _LIMIT_TYPES[kind]
    m = _LIMIT.search(text)
    return (m.group(1) or "limit").lower() if m else None


def limit_hit(transcript: Path, scan: int = 400) -> dict | None:
    """{"kind", "text", "at"} when the conversation's newest message is a usage-limit stop: Claude
    Code's API error record saying the session, the weekly or the plain limit was hit (_stop_kind)."""
    from claude_ops.update import ACTIVITY, _lines_from_end, _text_of
    try:
        for n, line in enumerate(_lines_from_end(Path(transcript))):
            if n >= scan:
                return None
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("type") not in ACTIVITY or d.get("isSidechain"):
                continue
            if d.get("type") != "assistant" or not d.get("isApiErrorMessage"):
                return None
            text = _text_of(d)
            kind = _stop_kind(d, text)
            return {"kind": kind, "text": text.strip(), "at": d.get("timestamp")} if kind else None
    except OSError:
        return None
    return None


#: the key of a Claude Code config file that names the account signed in (no secret in it)
ACCOUNT_KEY = "oauthAccount"
#: how a block built from `profile` names the account: the config's names for the profile's fields
_FROM_PROFILE = (("accountUuid", "uuid"), ("emailAddress", "email"), ("organizationUuid", "org"))


class ConfigChanged(RuntimeError):
    """The config file changed under every try to write it. Nothing was written."""


def _read_bytes(path: Path) -> bytes:
    """The file's bytes, read in one call. One name, so a test can stand in another writer."""
    return path.read_bytes()


def read_account(path: "os.PathLike | str" = CLAUDE_JSON) -> "dict | None":
    """The account a Claude Code config file says is signed in: its `oauthAccount` block, a copy.
    None when the file is missing, is not a JSON object, or holds no such block."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    block = data.get(ACCOUNT_KEY) if isinstance(data, dict) else None
    return dict(block) if isinstance(block, dict) else None


def account_block(profile: dict) -> dict:
    """An `oauthAccount` block built from `profile(token)`, for an account whose block was never
    kept: the ids and the email, which is what names the account. Claude Code fills in the rest of
    the profile when it next fetches it."""
    return {key: profile.get(field) for key, field in _FROM_PROFILE}


def account_email(block: "dict | None") -> "str | None":
    """The email an `oauthAccount` block names, or None."""
    return (block or {}).get("emailAddress") or None


def write_account(path: "os.PathLike | str", block: dict, *, backup: "os.PathLike | str | None" = None,
                  tries: int = 3) -> dict:
    """Make the config file's `oauthAccount` block equal to `block`, and leave every other key as it
    is. Returns {"changed": whether anything was written, "backup": the copy taken or None,
    "mtime_ns": the file's time afterwards}.

    ⚠️ RUNNING CLAUDE CODE PROCESSES REWRITE THIS FILE EVERY MINUTE OR TWO, so it is written the way
    they could not break: read whole, the block replaced in the parsed object, the result written to
    a temporary file beside it, and only when the file still holds the bytes that were read is the
    temporary file renamed over it (one atomic step, with the original's mode). A file that changed
    in between is read again and the write tried again, `tries` times, then ConfigChanged is raised
    with nothing written. A file whose block already equals `block` is not written at all, and no
    backup is taken. The result is read back before returning, so a "changed" answer means the file
    on disk now holds the block.

    `backup`, when given, receives a copy of the file as it was before the first write (not before
    a write that did not happen). A caller writing a person's real config keeps one.

    A file that is missing or not a JSON object raises ValueError: this writes an account into an
    existing config, it does not make one."""
    path = Path(path)
    for _ in range(max(1, tries)):
        try:
            raw = _read_bytes(path)
        except OSError as e:
            raise ValueError(f"{path} cannot be read: {e.strerror or type(e).__name__}") from None
        try:
            data = json.loads(raw)
        except ValueError:
            raise ValueError(f"{path} is not JSON") from None
        if not isinstance(data, dict):
            raise ValueError(f"{path} does not hold a JSON object")
        if data.get(ACCOUNT_KEY) == block:
            return {"changed": False, "backup": None, "mtime_ns": path.stat().st_mtime_ns}
        data[ACCOUNT_KEY] = dict(block)
        text = json.dumps(data, indent=2) + ("\n" if raw.endswith(b"\n") else "")
        if backup is not None:
            shutil.copy2(path, backup)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, path.stat().st_mode & 0o7777)
            if _read_bytes(path) != raw:
                os.unlink(tmp)
                continue            # another program wrote meanwhile: start from what it wrote
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        if read_account(path) != block:
            raise ConfigChanged(f"{path} does not hold the account just written")
        return {"changed": True, "backup": None if backup is None else str(backup),
                "mtime_ns": path.stat().st_mtime_ns}
    raise ConfigChanged(f"{path} changed under each of {tries} tries; nothing was written")


def changed_since(path: "os.PathLike | str", mtime_ns: int) -> "bool | None":
    """Whether the file has been written since a `write_account` whose result said `mtime_ns`, so
    a caller can read the block again after the next rewrite by a running Claude Code and see
    whether it was kept. None when the file cannot be read."""
    try:
        return Path(path).stat().st_mtime_ns != mtime_ns
    except OSError:
        return None
