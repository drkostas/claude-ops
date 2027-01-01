"""Take one step out of a hook chain, and put it back.

A check that refuses what it should let through stops every session that meets it, and a session in that
state should not have to edit the chain's file by hand. This marks the step `off` in the file
(`claude_ops.hooks.chain` does not run such a step), so its place and its settings stay where they are, and
no other step is touched:

    claude-ops chain-step list [--config FILE]
    claude-ops chain-step off STEP --why "..." [--config FILE]
    claude-ops chain-step on STEP [--config FILE]

STEP is the last part of a module's name (`held_devices`), the whole name, or the file name of a command
step's program. `off` wants a reason, because a check that is out looks the same as one that found nothing,
and `list` and the chain's own `--broken` show it with the time. A chain reads its file at every call, so both
count from the next one.

A step can hold `keep`, a sentence that says who may take it out. `off` then refuses with that sentence and
changes nothing. It is for the checks a session must not switch off by itself, however wrong they seem to it.

The file is the one the chain itself would read: `--config`, else `CLAUDE_OPS_HOOK_CHAIN_CONFIG`, else
`~/.config/claude-ops/hook-chain.json`. Exit 0 says that the step is now as asked, also when it was before,
2 a wrong command line, a name that fits no step or several, a step with `keep`, or a file that could not be read or written. The
file is then as it was.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import sys

from claude_ops.hooks import chain


class Refused(Exception):
    """Nothing was changed, and why."""


def read(path: str) -> tuple[str, dict]:
    """(the file's text, what it holds)."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        data = json.loads(text)
    except (OSError, ValueError) as e:
        raise Refused(f"{path} could not be read ({type(e).__name__}).") from e
    if not isinstance(data, dict) or not isinstance(data.get("steps"), list):
        raise Refused(f"{path} holds no list of steps.")
    return text, data


def steps(data: dict) -> list[dict]:
    return [s for s in data["steps"] if isinstance(s, dict)]


def find(data: dict, name: str) -> dict:
    """The one step called `name`."""
    names = [(chain.step_name(s), s) for s in steps(data)]
    fits = [s for n, s in names if n == name] or [s for n, s in names if n.rsplit(".", 1)[-1] == name]
    if len(fits) == 1:
        return fits[0]
    known = ", ".join(n.rsplit(".", 1)[-1] if "module" in s else n for n, s in names)
    raise Refused(f"{len(fits)} steps are called {name}, so none was changed. " if fits else
                  f"No step is called {name}. The steps are {known}.")


def write(path: str, before: str, data: dict) -> None:
    """Replace the file in one move, unless somebody changed it since it was read."""
    path = os.path.realpath(path)              # a link stays a link
    tmp = f"{path}.{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
        with open(path, encoding="utf-8") as f:
            if f.read() != before:
                raise Refused(f"{path} was changed by somebody else at the same moment. Run it again.")
        os.replace(tmp, path)
    except OSError as e:
        raise Refused(f"{path} could not be written ({type(e).__name__}).") from e
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


def switch(path: str, name: str, why: str | None) -> tuple[dict, bool]:
    """(the step, whether anything changed). With `why` it goes out, without it comes back."""
    before, data = read(path)
    step = find(data, name)
    if bool(step.get("off")) == bool(why):
        return step, False
    if why:
        if step.get("keep"):
            raise Refused(f"{chain.step_name(step)} stays on. {kept(step)}")
        step["off"] = {"since": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "why": why}
    else:
        del step["off"]
    write(path, before, data)
    return step, True


def kept(step: dict) -> str:
    """The sentence a step with `keep` holds."""
    return step["keep"] if isinstance(step["keep"], str) else "Its settings do not say who may take it out."


def line(step: dict) -> str:
    off = step.get("off")
    if not off:
        return f"on   {chain.step_name(step)}" + (f" (stays on: {kept(step)})" if step.get("keep") else "")
    said = off if isinstance(off, dict) else {}
    return f"off  {chain.step_name(step)}, since {said.get('since', 'an unknown time')}: {said.get('why', 'no reason given')}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops chain-step", description=(__doc__ or "").split("\n\n", 1)[0])
    ap.add_argument("do", choices=("list", "off", "on"))
    ap.add_argument("step", nargs="?", metavar="STEP")
    ap.add_argument("--why", default="", help="the reason, which `off` wants")
    ap.add_argument("--config", metavar="FILE", help="the chain's file")
    a = ap.parse_args(argv)
    why = " ".join(a.why.split())
    if (a.do == "list") == bool(a.step):
        ap.error("list takes no step" if a.step else f"{a.do} wants the name of a step")
    if (a.do == "off") != bool(why):
        ap.error("off wants --why" if a.do == "off" else "only off takes --why")
    path = chain.config_path(["--config", a.config] if a.config else [])
    try:
        if a.do == "list":
            for s in steps(read(path)[1]):
                print(line(s))
            return 0
        step, changed = switch(path, a.step, why or None)
    except Refused as e:
        print(e, file=sys.stderr)
        return 2
    print(line(step) + ("" if changed else " (it was so before, nothing changed)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
