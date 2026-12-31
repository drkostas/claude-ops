"""Start a detached job through the settings' wrapper, which wakes the session when the job ends.

A PreToolUse hook on Bash: `claude-ops detach --log LOG -- CMD ARGS` with a listed CMD is rewritten to
start through the wrapper. Other lines and unreadable settings stay as written. The hook never refuses.
"""

import json
import os
import re
import shlex
import sys

from . import ending
STOPS = set(";&|<>`$()\\\n")  # the shell acts on these outside single quotes, and a backslash is never read
GLOBS = set("*?[~#{")  # outside all quotes the shell expands these or starts a comment
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
#: one leading `cd <folder> &&`, the folder one plain word, `~` allowed at its start (as rtk_rewrite)
_CD = re.compile(r"^cd[ \t]+(~?[A-Za-z0-9_./@+,:=%][A-Za-z0-9_./@+,:=%-]*|~)[ \t]*&&[ \t]*")
NOTE = ("This job starts through the wrapper of your settings, which wakes the session when it ends, "
        "so set no second wake.")

def settings(path):
    try:
        with open(path, encoding="utf-8") as f:
            c = json.load(f)
        out = {"programs": c["programs"], "wrapper": c["wrapper"], "cwd_flag": c.get("cwd_flag", "--cwd"),
               "wrapper_env": c.get("wrapper_env", {})}
        good = all(isinstance(out[k], list) and out[k] and all(isinstance(x, str) for x in out[k])
                   for k in ("programs", "wrapper"))
        good = good and isinstance(out["cwd_flag"], str) and out["cwd_flag"] and isinstance(out["wrapper_env"], dict)
        good = good and all(isinstance(k, str) and isinstance(v, str) for k, v in out["wrapper_env"].items())
        return out if good else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None

def _plain(command):
    quote = ""
    for c in command:
        if quote == "'":
            quote = "" if c == "'" else quote
        elif c in STOPS or (not quote and c in GLOBS):
            return False
        elif not quote and c in "'\"":
            quote = c
        elif quote and c == quote:
            quote = ""
    return True

def _assignments(words, i, env):
    while i < len(words) and ASSIGN.match(words[i]):
        k, _, v = words[i].partition("=")
        env[k] = v
        i += 1
    return i

def parts(command):
    try:
        if not isinstance(command, str) or not _plain(command):
            return None
        words = shlex.split(command)
        if set(command.split("claude-ops")[0]) & set("'\""):
            return None  # a quoted word in front is a command to the shell, never an assignment
    except ValueError:
        return None
    env, opts = {}, {}
    i = _assignments(words, 0, env)
    if words[i:i + 2] != ["claude-ops", "detach"]:
        return None
    i += 2
    while i < len(words) and words[i] != "--":
        name, eq, val = words[i].partition("=")
        if name not in ("--log", "--cwd") or name in opts or (not eq and i + 1 >= len(words)):
            return None
        if not eq:
            val, i = words[i + 1], i + 1
        if val.startswith("--"):
            return None
        opts[name], i = val, i + 1
    if i >= len(words) or not opts.get("--log"):
        return None
    i += 1  # detach runs what follows -- without a shell, so a VAR=val there is a setting only behind env
    if words[i:i + 1] == ["env"]:
        i = _assignments(words, i + 1, env)
    elif i < len(words) and ASSIGN.match(words[i]):
        return None
    if i >= len(words):
        return None
    return {"env": env, "log": opts["--log"], "cwd": opts.get("--cwd"), "argv": words[i:]}

def rewrite(command, cwd, conf):
    try:
        m = _CD.match(command) if isinstance(command, str) else None
        lead = command[:m.end()] if m else ""
        cd_folder = os.path.expanduser(m.group(1)) if m else None
        if cd_folder and not os.path.isabs(cd_folder):
            cd_folder = os.path.normpath(os.path.join(cwd, cd_folder)) if cwd else None
        if conf is None or (p := parts(command[len(lead):])) is None:
            return None
        argv, log = p["argv"], p["log"]
        prog = os.path.basename(argv[1] if argv[0] in ("bash", "sh") and len(argv) > 1 else argv[0])
        folder = p["cwd"] or cd_folder or cwd
        if prog not in conf["programs"] or not folder or (not p["env"] and argv[0] == "env"):
            return None
        line_names = {os.path.basename(w) for w in shlex.split(command)}
        names = {os.path.basename(w) for w in conf["wrapper"]}
        if names & line_names or ("file_new_line:" in command and log in command):
            return None
        head = ["env", *[f"{k}={v}" for k, v in conf["wrapper_env"].items()], *conf["wrapper"],
                "--log", log, conf["cwd_flag"], folder, "--"]
        if p["env"]:
            head += ["env", *[f"{k}={v}" for k, v in p["env"].items()]]
        return lead + shlex.join(head + argv)
    except (ValueError, KeyError, TypeError, OSError, IndexError):
        return None

def answer(payload, conf):
    tool_input = payload.get("tool_input") if isinstance(payload, dict) else None
    if not isinstance(tool_input, dict) or payload.get("tool_name") != "Bash":
        return None
    new = rewrite(tool_input.get("command"), str(payload.get("cwd") or ""), conf)
    if new is None:
        return None
    spec = {"hookEventName": "PreToolUse", "updatedInput": {**tool_input, "command": new}, "additionalContext": NOTE}
    return {"hookSpecificOutput": spec}

@ending.ends
def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    conf = settings(args[args.index("--config") + 1]) if "--config" in args[:-1] else None
    payload = json.loads(sys.stdin.read())
    out = answer(payload, conf) if isinstance(payload, dict) else None
    if out is not None:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
