"""Flows that keep a password or a key out of texts, and that see a sign-in that has ended (see `claude_ops.hooks.flows`).

    "key-in-a-text": {"function": "claude_ops.hooks.secrets_shown:key_in_text", "mode": "holds", "meant": false},
    "secret-printed": {"function": "claude_ops.hooks.secrets_shown:secret_printed", "tools": "Bash"},
    "sign-in-first": {"function": "claude_ops.hooks.secrets_shown:sign_in_first", "tools": "mcp__.*",
                      "events": ["PostToolUse", "PostToolUseFailure"]}

- `key_in_text`: a key stands in what a call would write, send or run. The forms are those of `claude_ops.secret_lines`,
  which a key's issuer chose, and a password inside a web address, so no saved value is read and none is compared. The answer names the kind and the field,
  never a letter of the key. With `settings.named` true, a name with a value (`password: ...`) counts too, which also
  finds things that are no secret.
- `secret_printed`: a command prints a saved secret, and nothing takes its output, so it would stand in the
  conversation. It knows the macOS keychain, the Bitwarden programs, `gh auth token`, `gcloud secrets versions access`,
  `printenv` and `env` alone, and showing a `.env` file. `settings.files` holds patterns for more files. What goes to a
  file, a variable or another program passes, unless that program only hands it on (`sort`, `head`, `grep KEY`). A
  `grep` counts when it looks for a name that sounds like a secret or for every line.
- `sign_in_first`: a tool answered that its sign-in has ended. `settings.say` says what to do. It reads only an answer
  that is short or marked as an error, because a long text may only speak about such an error.

⛔ A password without a known form, standing in a text with no name beside it, is not seen by any of them.
"""
from __future__ import annotations

import os
import re

from claude_ops import secret_lines
from claude_ops.hooks import commandline
from claude_ops.hooks.flows import Call, Hold

#: what an edit takes out of a file: a key there is on its way out
LEAVES = ("old_string",)
#: the kind that a name beside a value makes, and all others in one pattern, since most texts hold none of them
NAMED = "password or key value"
FORMS = re.compile("|".join(f"(?:{p})" for k, p in secret_lines.SECRETS.items() if k != NAMED))
KEYCHAIN = {"find-generic-password", "find-internet-password"}
BITWARDEN = {"bw": {"password", "item", "notes", "totp"}, "rbw": None}
#: `xxd` and `base64` show it in other letters, which anybody turns back
CODED = {"xxd", "od", "hexdump", "strings", "base64"}
SHOWS = {"cat", "bat", "head", "tail", "less", "more", "nl", "diff", "sort", "uniq", "tac", "column"} | CODED
#: a file of settings with values in it, and not the sample of one that a repository holds
ENV_FILE = re.compile(r"^\.env(?!.*(?:example|sample|template|dist)$)(?:\.[\w.-]+)?$")
ENDED = re.compile(r"(?i)\binvalid_grant\b|\bexpired[_ ]token\b|\btoken (?:has )?(?:been )?(?:expired|revoked)\b|\bre-?authenticate\b"
                   r"|\baccount \"[^\"]{1,80}\" not found\b|\b401\b.{0,40}\bunauthori[sz]ed\b|\bunauthori[sz]ed\b.{0,40}\b401\b")
SHORT = 1500
#: a name that says its value is a secret, and a pattern that finds every line
SOUNDS = re.compile(r"(?i)key|token|secret|pass|pw|auth|cred|dsn|_url|^[\W_]*$")
NO_SECRET = re.compile(r"(?i)_(?:sock|file|path|dir|id)$")
#: programs that hand on what they read, and what in a filter for `jq` or `sed` leaves the values out
HANDS_ON = {"cat", "bat", "sort", "head", "tail", "less", "more", "nl", "uniq", "tee", "tac", "column", "tr"} | CODED
NO_VALUES = re.compile(r"\b(?:keys|length|has|type|paths)\b|\bto_entries\[\]\.key$")
#: an `echo` in front, in the same command: what it says is shown
SAID = re.compile(r"\b(?:echo|printf)\b[^;&|\n]*\Z")
VARIABLE = re.compile(r"(?:^|(?<=[\s;&|(]))\w{1,80}=\"?\$\(")
#: what may follow a host that is let through. The address ends there, so no list of hosts, no second `@`, no `host=` in
#: the query and no text that the shell joins to it can name another place.
ADDRESS_END = (r"(?=$|[/:?#\s;)\]}>|]|[\"'](?=[\s,)}\];]|$)|`(?!\.?[a-z]|\$\())"
               r"(?![^/?#\s\"'`]*[,@])(?!\S{0,500}[?&]host(?:addr)?=)")
#: a password in the address of a program on this machine, as a test database has it
LOCAL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]{0,20}://[^/\s:@\"'<>{}$*]{1,100}:[^/\s@\"'<>{}$*]{1,200}@(?:localhost|127\.0\.0\.1|\[::1\])"
                   + ADDRESS_END)
#: a password in an address whose host is reserved for examples (RFC 2606). The host is what stands after the last `@`
#: and ends the address there, so neither a user part nor `example.com.elsewhere` passes for it. A list of hosts, a
#: `host=` in the query and a text that the shell joins to the host name another place, so none of these passes.
EXAMPLE_HOST = re.compile(r"(?i)\b[a-z][a-z0-9+.-]{0,30}://[^/\s:@\"'<>{}$*]{1,200}:[^/\s@\"'<>{}$*]{1,200}@"
                          r"(?:(?:[a-z0-9-]{1,63}\.){0,8}example\.(?:com|org|net)|(?:[a-z0-9-]{1,63}\.){1,8}(?:example|invalid|test))"
                          + ADDRESS_END)


def _spared(address: re.Match) -> str:
    """What stands for an address of no real place: nothing, unless a key of a known form is any part of it."""
    return address[0] if FORMS.search(address[0].split("://", 1)[1]) else " "


#: `env` with nothing after it, which the reading of a line takes for a wrapper and drops, so it is read as `printenv`
ENV_ALONE = re.compile(r"((?:^|[;&|(\n])[ \t]*)env(?=[ \t]*(?:$|[;|)\n>]|&&))")
#: a command without one of these words prints nothing that is known here
WORTH = re.compile(r"\b(?:security|bw|rbw|gh|env|printenv|gcloud)\b|\.env\b")
#: an assignment or a group over several lines, which is read as if it stood on one
GROUP = re.compile(r"(?:^|(?<=[;&(\n]))\s{0,20}\{\s+([^{}\n]{1,300}?);?\s*\}(?=\s*[|>])")
SAYS = {"echo", "printf"}
#: the name that stands for the output of a `<(...)`
MADE_FILE = "/dev/fd/made-"
DEPTH = 2


def _texts(value, at: str = ""):
    """Each text in the input with the name of the field that it stands in, however deep."""
    if isinstance(value, str):
        yield at, value
    elif isinstance(value, dict):
        for k, v in value.items():
            if k not in LEAVES:
                yield from _texts(v, at or str(k))
    elif isinstance(value, list):
        for v in value:
            yield from _texts(v, at)


def key_in_text(call: Call):
    named = call.settings.get("named")
    for field, text in _texts(call.input):
        if not named and not FORMS.search(text):
            continue
        judged = EXAMPLE_HOST.sub(_spared, LOCAL.sub(_spared, text))
        for line, kind in secret_lines.secret_lines(judged):
            if kind == NAMED and not named:
                continue
            # a field's name comes from the caller, so an unusual one is not repeated
            where = field if re.fullmatch(r"[A-Za-z_]{1,30}", field) else "a field"
            return Hold(f"{kind} in {where}, line {line}. Leave the value out and name where it is kept. A program reads it "
                        "from there by itself.")
    return None


def _prints(words: list[str], files: list[re.Pattern], reads: list[str] = ()) -> str | None:
    program, args = os.path.basename(words[0]), words[1:]
    plain = [a for a in args if not a.startswith("-")]
    if program == "security" and plain[:1] and plain[0] in KEYCHAIN and any(re.fullmatch(r"-[a-z]*[wg][a-z]*", a) for a in args):
        return "the keychain"
    if program in BITWARDEN and plain[:1] == ["get"]:
        kinds = BITWARDEN[program]
        return "the password manager" if kinds is None or plain[1:2] and plain[1] in kinds else None
    if program == "gh" and plain[:2] == ["auth", "token"]:
        return "GitHub's sign-in"
    if program == "gcloud" and plain[:3] == ["secrets", "versions", "access"] and not any(a.startswith("--out-file") for a in args):
        return "the secret store"
    if program == "printenv" and (not plain or any(SOUNDS.search(a) and not NO_SECRET.search(a) for a in plain)):
        return "the environment"
    if program in SHOWS or program in ("grep", "rg", "egrep", "sed", "jq"):
        if not _hands_on(words):
            return None
        for path in [*plain, *reads]:
            whole = os.path.expanduser(path)
            if ENV_FILE.match(os.path.basename(whole)) or any(p.search(whole) for p in files):
                return "a file with secrets"
    return None


def _hands_on(words: list[str]) -> bool:
    """Whether the values that go into this program come out of it again, where the conversation shows them."""
    program, args = os.path.basename(words[0]), words[1:]
    plain = [a for a in args if not a.startswith("-")]
    if program in ("grep", "egrep", "rg"):
        quiet = any(re.fullmatch(r"-[a-zA-Z]*[cqlLo][a-zA-Z]*|--(?:count|quiet|files-with-matches|only-matching)", a) for a in args)
        return not quiet and bool(plain) and bool(SOUNDS.search(plain[0]) or any(re.fullmatch(r"-[a-zA-Z]*v[a-zA-Z]*", a) for a in args))
    if program == "sed":                                          # `sed -n '1,20p'` shows lines, `s/=.*//` may hide them
        return bool(plain) and bool(re.fullmatch(r"[\d,$ ]*p|[\d,$ ]*q", plain[0]))
    if program == "jq":
        return bool(plain) and not NO_VALUES.search(plain[0])
    if program == "diff":
        return not {"-q", "--brief"} & set(args)
    return program in HANDS_ON


def _on_one_line(line: str) -> str:
    line = ENV_ALONE.sub(r"\1printenv", line.replace("\\\n", " "))
    if "<<" in line:                                              # a here-document keeps its lines
        return _caught(line)
    line = re.sub(r"\$\([ \t]*\n\s*", "$(", line)
    line = re.sub(r"[ \t]*\n\s*\)", ")", line)
    return GROUP.sub(r"(\1)", _caught(line))


def _files_made(line: str) -> tuple[str, list[str]]:
    """The line with a name in place of each `<(...)`, and what stood inside them."""
    out, inside, i = [], [], 0
    read = commandline.without_heredoc_bodies(line)               # an apostrophe in a body opens no quote
    while (at := line.find("<(", i)) >= 0 and (end := commandline.end_of_substitution(read, at + 2)) is not None:
        out += [line[i:at], f"{MADE_FILE}{len(inside)}"]
        inside.append(line[at + 2:end])
        i = end + 1
    return "".join(out) + line[i:], inside


def _caught(line: str) -> str:
    """The line without each `NAME=$(...)`, whose output the variable takes, unless an `echo` says it."""
    out, i = [], 0
    read = commandline.without_heredoc_bodies(line)
    while m := VARIABLE.search(line, i):
        end = commandline.end_of_substitution(read, m.end())
        if end is None:
            break
        j = end + 1
        said = SAID.search(line, max(0, m.start() - 300), m.start())
        out += [line[i:j]] if said else [line[i:m.end() - 2], "x"]
        i = j
    return "".join(out) + line[i:]


def _shown(line: str, here: str, files: list[re.Pattern], depth: int = 0) -> str | None:
    """Where a secret comes from that this line puts on the screen, or None."""
    line, inside = _files_made(line)
    steps = list(commandline.steps(line, here))
    for i, (cmd, folder) in enumerate(steps):
        words = commandline.unwrap(cmd["words"])
        if not words:
            continue
        end = i
        while steps[end][0]["after"] == "|" and not steps[end][0]["writes"] and end + 1 < len(steps):
            end += 1
            taker = commandline.unwrap(steps[end][0]["words"])
            if not taker or not _hands_on(taker):
                break
        else:
            if steps[end][0]["writes"]:
                continue
            if where := _prints(words, files, cmd["reads"]):
                return where
            for w in [*words[1:], *cmd["reads"]] if _hands_on(words) and depth < DEPTH else ():
                number = w.rpartition(MADE_FILE)[2] if MADE_FILE in w else ""
                if number.isdigit() and int(number) < len(inside) and (where := _shown(inside[int(number)], folder, files, depth + 1)):
                    return where
            inner = commandline.inner_line(cmd) if depth < DEPTH else None
            if inner and inside:                                  # a line in quotes gets its own `<(...)` back
                inner = re.sub(re.escape(MADE_FILE) + r"(\d+)", lambda m: f"<({inside[int(m[1])]})" if int(m[1]) < len(inside) else m[0], inner)
            if inner and (where := _shown(_on_one_line(inner), folder, files, depth + 1)):
                return where
            if os.path.basename(words[0]) in SAYS:                # `echo $(program)`, `echo "it is $(program)"`
                at = next((i for i, w in enumerate(words) if w == "$" or w.endswith("=$")), None)
                told = [] if at is None else [" ".join(words[at + 1:])]
                told += [t for t in re.findall(r"\"[^\"'\n]{0,300}\$\(([^()\n]{1,300})\)", line) if any(f"$({t})" in w for w in words)]
                for inner in told:
                    if depth < DEPTH and (where := _shown(inner, folder, files, depth + 1)):
                        return where
    return None


def secret_printed(call: Call):
    files = [re.compile(p) for p in call.settings.get("files", [])]
    if not WORTH.search(call.command) and not any(p.search(w) for p in files for w in call.command.split()):
        return None
    where = _shown(_on_one_line(call.command), call.cwd, files)
    if not where:
        return None
    return Hold(f"This prints a secret from {where} into the conversation. Hand it to the program that needs it with a "
                "pipe, a file that only the user can read, or a substitution.")


def sign_in_first(call: Call):
    answer = call.payload.get("tool_response", call.payload.get("error"))
    text = "\n".join(t for _, t in _texts(answer))
    failed = "error" in call.payload or isinstance(answer, dict) and bool(answer.get("isError") or answer.get("is_error"))
    if (failed or len(text) <= SHORT) and ENDED.search(text):
        return Hold(str(call.settings.get("say") or "The sign-in of this service has ended. Sign in again before anything else, "
                        "and do not get the same data another way."))
    return None
