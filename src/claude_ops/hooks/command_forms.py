"""Flows for calls that a shell or a tool reads differently from what was meant (see `claude_ops.hooks.flows`).

Where the right form is certain, the answer holds it (`new_input`), so a flow that holds writes the call anew and it
runs. Where it is not certain, the answer is a sentence.

The shell traps are those of zsh and of the BSD tools of macOS. Each is for a machine where that is the shell or the
tool, so name in the settings only the ones that fit:

    "log-builtin": {"function": "claude_ops.hooks.command_forms:log_builtin", "tools": "Bash"}

- `log_builtin`: `log show` in zsh is a builtin that prints nothing.
- `colon_modifier`: `$H:universal` in zsh reads `:u` as a modifier.
- `path_variable`: in zsh the variable `path` is the search path.
- `sed_word_boundary`: BSD sed has no `\\b`.
- `sed_alternation`: in a basic pattern of BSD sed `\\|` is a plain `|`.
- `log_follow`: `git log` of one file stops at its last rename without `--follow`. Wire it after the call.
- `port_test`: `lsof -t` can print nothing while a port is in use.
- `search_account`: a search tool that takes an account answers for nothing or for a part without one. Its `tools`
  name the tools, and `settings.accounts` the accounts.
- `signed_in_site`: a browser that holds no sign-in is sent to a site that needs one. `settings.hosts` names them.
"""
from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

from claude_ops.hooks import commandline
from claude_ops.hooks.flows import Call, Hold, Pass


def _anew(call: Call, command: str, say: str) -> Hold:
    return Hold(say, {**call.input, "command": command})


def _programs(call: Call, *names: str):
    for cmd, here in call.steps():
        words = cmd["words"]
        # a program of the system by either name, never one of the same name from elsewhere (GNU sed knows \\b)
        if words and (words[0] in names or os.path.dirname(words[0]) in ("/bin", "/usr/bin", "/usr/sbin")
                      and os.path.basename(words[0]) in names):
            yield words, here


def _bare(call: Call) -> str:
    return commandline.without_quoted(call.command)


def _replaced(call: Call, pattern: str, new: str, wanted: int) -> str | None:
    """The command with `pattern` written as `new`, only when the line holds it exactly `wanted` times both as typed
    and outside quotes, so that no quoted text is changed."""
    if len(re.findall(pattern, call.command)) == wanted == len(re.findall(pattern, _bare(call))):
        return re.sub(pattern, new, call.command)
    return None


def log_builtin(call: Call):
    said = [w for w, _ in _programs(call, "log", "/usr/bin/log") if w[1:2] in (["show"], ["stream"])]
    if not said or re.search(r"\blog[ \t]*\(\)|\balias[ \t]+log=|\bfunction[ \t]+log\b", call.command):
        return None
    bad = sum(w[0] == "log" for w in said)
    if not bad:
        return Pass()
    say = "In zsh `log` is a builtin that prints nothing. The program is /usr/bin/log."
    new = _replaced(call, r"(?<![\w./-])log(?=[ \t]+(?:show|stream)\b)", "/usr/bin/log", bad)
    return _anew(call, new, say) if new else Hold(say)


def _expanded(command: str, found: re.Pattern) -> tuple[list[int], bool]:
    """Where `found` stands at a `$` that the shell expands, and whether the quoting is plain enough to write there."""
    places: list[int] = []
    quote = ""
    plain = "<<" not in command and "`" not in command
    i = 0
    while i < len(command):
        c = command[i]
        if quote == "'":
            quote = "" if c == "'" else quote
        elif quote == "$'":  # here a backslash does count
            if c == "\\":
                i += 1
            elif c == "'":
                quote = ""
        elif c == "\\":
            i += 1
        elif c == '"':
            quote = "" if quote else '"'
        elif c == "'" and not quote:
            quote = "$'" if command[i - 1:i] == "$" else "'"
        elif c == "#" and not quote and (i == 0 or command[i - 1] in " \t\n;&|("):
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
            continue
        elif c == "$":
            if quote and command[i + 1:i + 2] == "(":
                plain = False  # quotes start over inside a substitution
            if found.match(command, i):
                places.append(i)
        i += 1
    return places, plain


_MODIFIER = re.compile(r"\$([A-Za-z_]\w*):(?=[aAcefhlPqQrstuw][A-Za-z])")


def colon_modifier(call: Call):
    if not _MODIFIER.search(call.command):
        return None
    command = commandline.without_heredoc_bodies(call.command) if "<<" in call.command else call.command
    places, plain = _expanded(command, _MODIFIER)
    if not places:
        return Pass()
    say = "In zsh a colon and a letter after $name is a modifier of the value. Write ${name}: instead."
    if not plain:
        return Hold(say)
    new = call.command
    for i in reversed(places):
        m = _MODIFIER.match(new, i)
        new = f"{new[:i]}${{{m[1]}}}:{new[m.end():]}"
    return _anew(call, new, say)


def path_variable(call: Call):
    if "path" not in call.command:
        return None
    at = r"(?:^|[;&|({][ \t]*|\b(?:do|then|while)[ \t]+)"
    if re.search(rf"(?m){at}(?:for[ \t]+path[ \t]+in\b|read[ \t]+(?:-\w+[ \t]+)*path(?=[ \t]*(?:$|[;&|<])|[ \t]+\w)"
                 r"|path=(?!\())", _bare(call)):
        return Hold("In zsh the variable `path` is the search path, so later commands are not found. Use another name.")
    return None


def _sed_scripts(call: Call):
    """The scripts each `sed` of the line runs: the values of -e, else its first word that is no option."""
    for words, _ in _programs(call, "sed"):
        args = words[1:]
        given = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "-e"]
        if not given:
            given = [a for a in args if a and not a.startswith("-")][:1]
        yield args, [s for s in given if "$(" not in s]  # what a substitution prints is not known here


def sed_word_boundary(call: Call):
    said = list(_sed_scripts(call))
    if not said:
        return None
    # `\\b` is a backslash and then a b, which works, so only an odd number of backslashes counts
    if any(re.search(r"(?<!\\)(?:\\\\)*\\b", s) for _, scripts in said for s in scripts):
        return Hold("BSD sed has no \\b, so the pattern matches nothing. Use [[:<:]] and [[:>:]], or perl.")
    return Pass()


def sed_alternation(call: Call):
    said = list(_sed_scripts(call))
    if not said:
        return None
    for args, scripts in said:
        if any(re.match(r"-[A-Za-z]*[Er]", a) or a == "--regexp-extended" for a in args):
            continue
        if any(re.search(r"(?<!\\)(?:\\\\)*\\\|", s) for s in scripts):
            return Hold("In a basic pattern of BSD sed \\| is a plain |, not a choice between patterns. Use -E and write |.")
    return Pass()


def log_follow(call: Call):
    """A sentence only, never a new command: with merges in the history `--follow` also drops commits. Set its events
    to `PostToolUse`, where the sentence comes with the result and nothing is refused."""
    if "log" not in call.command:
        return None
    seen = False
    for words, here in _programs(call, "git"):
        git = commandline.parse_git(words[1:], here)
        if not git or git.get("sub") != "log" or "--" not in words:
            continue
        paths = words[words.index("--") + 1:]
        if len(paths) != 1 or not os.path.isfile(os.path.join(git.get("folder") or here, paths[0])):
            continue
        if "--reverse" in words:
            continue  # git shows next to nothing with both
        if "--follow" not in words and not any(w.startswith("-L") for w in words):
            return Hold("This log of one file stops where the file was last renamed, and does not say so. Compare with "
                        "--follow, which in turn can leave out commits of merged branches.")
        seen = True
    return Pass() if seen else None


def port_test(call: Call):
    asked = False
    for cmd, _ in call.steps():
        words = cmd["words"]
        if not words or words[0] not in ("lsof", "/usr/sbin/lsof"):
            continue
        # -i and -s take the rest of their word, so a t after them is part of the value
        if any(re.match(r"-[^is]*t", a) for a in words[1:]) and any(re.match(r"-[^is]*i", a) for a in words[1:]) \
                and not any(a.startswith("-s") for a in words[1:]):
            if cmd["after"] != "|":  # what is piped on is used as numbers
                asked = True
    if not asked:
        return None
    if re.search(r"\bkill\b", _bare(call)):
        return Pass()  # the numbers are for ending the process
    return Hold("`lsof -t` can print nothing while the port is in use. To see whether it is, run "
                "`lsof -nP -iTCP:<port>`.")


def search_account(call: Call):
    if call.input.get("account"):
        return Pass()
    accounts = ", ".join(call.settings.get("accounts", []))
    return Hold("This search has no account, and without one it can answer zero for things that are there. "
                "Search each account on its own" + (f": {accounts}." if accounts else "."))


def signed_in_site(call: Call):
    url = call.input.get("url")
    if not isinstance(url, str):
        return None
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return None
    if any(host == h or host.endswith("." + h) for h in call.settings.get("hosts", [])):
        return Hold(str(call.settings.get("say") or
                        f"{host} needs a sign-in, and this browser has none. Use the signed-in browser."))
    return None
