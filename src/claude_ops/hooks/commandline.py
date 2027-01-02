"""Read a shell command line the way the shell will run it, and what a `git commit` on it records.

Two hooks share this: `no_session_links` and `public_voice` both need the simple commands on a line
(split on `&&`, `||`, `;`, `|`, `&` and newlines, with line continuations joined, here-document
bodies set aside and redirections dropped), the folder each one runs in (`cd`, `pushd`, `popd`,
`git -C`), and, for a `git commit`, every line and file name it would record: the staged changes,
the tracked changes for `-a`, what a `git add` on the same line would stage (untracked files read
from the working tree, since the add has not run yet when a hook runs), and the paths the commit
names. `writes` gives the text a line writes into files through here-documents, `echo` or
`printf` redirected to a file or piped into `tee`, and the substitutions of a `sed -i` or a
`perl -i -p` (`in_place`), and `push_plans` with `pushed` give what a `git push` would publish: the
commits no remote-tracking ref has yet.

Everything here fails soft: a line that cannot be read gives nothing, and a git call that fails gives
nothing. When git gave no answer (it took longer than GIT_TIMEOUT_S, a signal ended it, or it did not
start), the hook that asked has not judged the call (`ending.fault`).
"""
from __future__ import annotations

import ast
import functools
import glob
import json
import os
import re
import shlex
import subprocess
import warnings

from . import ending

#: a shell assignment that may stand before a command (`VAR=value git ...`)
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
#: a redirection operator, as the shell splitter hands it over (its target word is dropped too)
REDIRECT = re.compile(r"^(\d*[<>]{1,3}&?|&>>?|<&|>&|>\|)$")
#: a whole word that is a filesystem path (where things go, not what is said about them)
PATH_WORD = re.compile(r"(?<![^\s'\"=])(?:/|~/|\$HOME/)[^\s'\"]*")
#: the characters whose runs separate simple commands (a newline is one of them)
SEPARATORS = set(";&|\n")
#: the characters the shell splitter hands over as punctuation, apart from the words
PUNCTUATION = ";&|<>()\n"
#: a backslash before a newline is a line continuation, which the shell removes (an even run of
#: backslashes before the newline is not one)
CONTINUATION = re.compile(r"(?<!\\)((?:\\\\)*)\\\n")
#: a here-document: its body is data, never shell words, so it is set aside before splitting
HEREDOC = re.compile(r"((?<!<)<<-?[ \t]*\\?(['\"]?)([^\s'\"<>|&;()]+)\2[^\n]*\n)(?:.*?\n)?\t*\3(?=\n|$)", re.S)
#: a here-document in parts: the operator, the delimiter, the rest of the line it starts on, the body
HEREDOC_PARTS = re.compile(r"((?<!<)<<-?)[ \t]*\\?(['\"]?)([^\s'\"<>|&;()]+)\2([^\n]*\n)(.*?\n)?\t*\3(?=\n|$)", re.S)
#: the word that stands for a set-aside here-document body while the line is split
#: stands in the line where a here-document was set aside. Its character is taken out of every line first, so no text
#: of a command can look like one
MARKS = "\ue000"
HEREDOC_MARK = re.compile(MARKS + r"([0-9]+)" + MARKS)
#: redirections whose target is a file the command writes (a duplication such as `2>&1` is not)
WRITE_REDIRECTS = {">", ">>", ">|", "&>", "&>>"}
#: targets that are not files in a folder
NOT_FILES = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "-"}
#: `git ... commit|tag|notes` seen in the text, for a line that could not be read as words
GIT_PUBLISHING = re.compile(r"\bgit\b[^\n;&|]*\b(commit|tag|notes)\b")
#: words that may stand before `git` on a command line without changing what it does
#: programs that run the command after them, with the options of theirs that take a value and how
#: many plain words of theirs come before the command (`timeout 60 git ...`)
WRAPPER_PROGRAMS = {
    "timeout": ({"-s", "--signal", "-k", "--kill-after"}, 1),
    "gtimeout": ({"-s", "--signal", "-k", "--kill-after"}, 1),
    "nice": ({"-n", "--adjustment"}, 0),
    "sudo": ({"-u", "--user", "-g", "--group", "-C", "-h", "--host", "-p", "--prompt", "-U"}, 0),
    "caffeinate": ({"-t", "-w"}, 0),
    "stdbuf": ({"-i", "-o", "-e"}, 0),
    "ionice": ({"-c", "-n", "-p"}, 0),
    "time": ({"-o", "-f"}, 0),                    # by its path, `/usr/bin/time -p`. The shell's own `time` is in WRAPPERS
    "doas": ({"-u", "-C"}, 0),
}
WRAPPERS = {"command", "exec", "nohup", "time", "builtin", "{", "}",
            "if", "elif", "then", "else", "while", "until", "do", "!"}
#: rtk's subcommands that run the command after them unfiltered (`bypass` since rtk 1.1, `proxy`
#: before it and still accepted)
RTK_PASS_THROUGH = {"proxy", "bypass"}

#: how long one git call may take, how much of a diff or a file is read, and how many files one
#: `git add` is followed into
GIT_TIMEOUT_S = 15
READ_LIMIT = 1_000_000
DIFF_LIMIT = 20_000_000
MAX_FILES = 2000

#: git options before the subcommand that take the next word as their value
GIT_GLOBAL_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix",
                         "--config-env"}
#: git options before the subcommand that are not passed on when git is run again
GIT_GLOBAL_DROPPED = {"-p", "--paginate", "-P", "--no-pager"}
#: `git commit` options that take the next word as their value (so it is not a pathspec)
COMMIT_WITH_VALUE = {"-m", "--message", "-F", "--file", "-C", "--reuse-message", "-c",
                     "--reedit-message", "--author", "--date", "-t", "--template", "--fixup",
                     "--squash", "--cleanup", "--trailer", "--pathspec-from-file"}
#: short `git commit` options that take a value, attached (`-mtext`) or as the next word, so the
#: letters after them are the value and not more options; and those whose value is only ever
#: attached (`-Skey`), so a bare one takes nothing
COMMIT_SHORT_REQUIRED = set("mFCct")
COMMIT_SHORT_ATTACHED = set("Su")
#: `git add` options that take the next word as their value
ADD_WITH_VALUE = {"--pathspec-from-file", "--chmod"}
#: `git add` forms that take every change in the tree
ADD_SWEEPING = {"-A", "--all", "-u", "--update", "--no-ignore-removal"}


# --- the command line -----------------------------------------------------------------------------

class _Runs:
    """The text shlex reads, handed over in one piece up to the next quote or backslash while it is inside quotes. It adds
    each piece to its token by copying the token, so character by character a long message costs the square of its length."""

    def __init__(self, text: str, lex: shlex.shlex):
        self.text, self.lex, self.at = text, lex, 0

    def read(self, _size: int = 1) -> str:
        began, state = self.at, self.lex.state
        if state in ("'", '"'):
            ends = [i for c in {state, "\\"} if (i := self.text.find(c, began, began + 65536)) >= 0]
            self.at = max(min(ends, default=began + 65536), began + 1)
        else:
            self.at += 1
        return self.text[began:self.at]

    def readline(self) -> str:                # shlex asks for it at a comment only, and none is read here
        return ""


@functools.lru_cache(maxsize=256)
def _tokens(command: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """(the tokens of the line, the bodies of its here-documents), or None for an unfinished quote. Kept, because
    several hooks in one process read the same line, and one of them many times."""
    command = CONTINUATION.sub(r"\1", command.replace(MARKS, "\ufffd"))
    bodies: list[str] = []

    def set_aside(m: re.Match) -> str:
        bodies.append(m.group(5) or "")
        return f"<< {MARKS}{len(bodies) - 1}{MARKS}{m.group(4)}"

    command = _walked(HEREDOC_PARTS.sub(set_aside, command), flat=True)
    lex = shlex.shlex(command, posix=True, punctuation_chars=PUNCTUATION)
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = ""
    lex.instream = _Runs(command, lex)
    try:
        return tuple(part for t in lex for part in split_punctuation(t)), tuple(bodies)
    except ValueError:
        return None


#: what ends a branch of a `case`, so a pattern or `esac` comes next
_BRANCH_ENDS = {";;", ";&", ";;&", ";|"}


def _names_a_function(words: list[str], before: tuple[str, ...]) -> bool:
    """Whether `words` with the two tokens that follow them are the head of a function, `f()` or `function f`."""
    named = words[1:] if words[:1] == ["function"] else words
    return len(named) == 1 and (named is not words or before == ("(", ")"))


def parse(command: str) -> list[dict]:
    """The command line as simple commands (split on &&, ||, ;, |, & and newlines), each as
    {"words": [...], "writes": [files its output is redirected into],
    "errors": [where its errors are redirected, a file or the descriptor of `2>&1`],
    "appends": [those of them it only adds to], "reads": [files `<` gives it],
    "heredoc": the body of a here-document, or the text of a here-string (`<<<`), or None,
    "piped": whether a pipe feeds it, "after": the operator that ends it (`&&`, `||`, `|`, `;`, `&`,
    a newline as "\\n", or "" for the last command), "frames": the subshells it runs in, each `(` or
    `$(` as its own number, outermost first}, and "inside", the bodies of the here-documents inside its words, where there are any.
    "output_at", where it stands, says where the words of a bracket begin and end, as in `bash <(echo x)`, both counted from
    the last word, so that it holds when words in front are taken off. "compared" stands in what is no
    command: a part of a `[[ ... ]]`, of a `(( ... ))` or of an array.
    A command of a `case` branch is one of its own: the patterns in front of it are no words of it, and
    those of the first branch stay with the `case`. The commands of a function's body are commands of the line, and its
    name is no word of the first one.
    Line continuations are joined, here-document bodies are kept apart from the words, and
    redirections and subshell parentheses are not words. A quote whose end is not found gives [], and the hook that
    asked has then not judged the call (`ending.fault`): the shell reads some such lines all the same, since the `)` of a
    `case` inside `"$(...)"` ends nothing there."""
    read = _tokens(command)
    if read is None:
        ending.fault("a quote of the command line has no end here, so put a long text into a file and name the file")
        return []
    tokens, bodies = read

    values: list[int] = []                    # for each open array and `((`, how many subshells were open around it
    test = False                              # whether a `[[` is open

    def fresh(piped: bool = False) -> dict:
        return {"words": [], "writes": [], "appends": [], "errors": [], "reads": [], "heredoc": None,
                "piped": piped, "after": "", "frames": (), **({"compared": True} if test or values else {})}

    out = [fresh()]
    opened: list[int] = []                    # the subshells open at this token, outermost first
    count = 0
    pending: str | None = None                # the redirection whose target word comes next
    cases: list[int] = []                     # for each open `case`, how many subshells were open around it
    asked: int | None = None                  # the same for a `case` whose `in` has not come yet
    pattern: int | None = None                # how many words stood before the pattern being read, or None
    for at, t in enumerate(tokens):
        if MARKS in t and pending != "<<":       # a here-document inside a word: "$(cat <<EOF ...)"
            out[-1].setdefault("inside", []).extend(bodies[int(n)] for n in HEREDOC_MARK.findall(t))
            t = HEREDOC_MARK.sub(lambda m: bodies[int(m.group(1))], t)
        if pending is not None:
            mark = HEREDOC_MARK.fullmatch(t)
            if pending == "<<" and mark:
                out[-1]["heredoc"] = bodies[int(mark.group(1))]
            elif pending in WRITE_REDIRECTS or pending == ">&" and not (t.isdigit() or t == "-"):
                out[-1]["writes"].append(t)
                if pending.endswith(">>"):
                    out[-1]["appends"].append(t)
                if "&" in pending:            # `&>` and `>&` in front of a file send the errors there too
                    out[-1]["errors"].append("1")
            elif pending == "<":
                out[-1]["reads"].append(t)
            elif pending == "2":
                out[-1]["errors"].append(t)
            elif pending == "<<<":
                out[-1]["heredoc"] = t + "\n"
            pending = None
            continue
        if pattern is not None and len(opened) == cases[-1]:
            words = out[-1]["words"]
            if t == ")":                         # the pattern ends here, and the branch begins
                out[-1]["after"] = ";"
                if pattern == 0:
                    out.pop()
                out.append(fresh())
                pattern = None
                continue
            if t == "|" or t == "\n" or t == "(" and len(words) == pattern:
                continue
            if t in ("esac", "}") and len(words) == pattern:
                pattern = None
                if t == "}":                     # zsh closes a `case $x { ... }` with it
                    cases.pop()
        if t in ("{", "(") and _names_a_function(out[-1]["words"], tokens[max(at - 2, 0):at]):
            out[-1] = fresh()
        if t and set(t) <= SEPARATORS:
            if cases and t.replace("\n", "") in _BRANCH_ENDS:
                pattern = 0
            op = t.replace("\n", "") or "\n"     # shlex joins `;` and the newline after it in one token
            if op == "|&":                       # a pipe that carries the errors too
                op = "|"
                out[-1]["errors"].append("1")
            if out[-1]["words"]:
                out[-1]["after"] = op
                out.append(fresh(piped=op == "|"))
            elif not test and not values:         # nothing of what stood in brackets is left, and a command begins
                out[-1].pop("compared", None)
        elif REDIRECT.match(t):
            words = out[-1]["words"]
            fd = ""
            if words and words[-1].isdigit() and len(words[-1]) <= 2:
                fd = words.pop()              # the descriptor of `2>&1` or `1>file`
            pending = t if fd in ("", "1") or t == "<<" or (fd == "0" and t.startswith("<")) else (
                "2" if fd == "2" and ">" in t else "fd")
        elif t == "(":
            words = out[-1]["words"]
            if at and tokens[at - 1] == "(" or words and re.fullmatch(r"\w+\+?=", words[-1]):
                values.append(len(opened))
                out[-1]["compared"] = True
            elif words and words[-1] != "$":
                out[-1].setdefault("output_at", [len(words), None, len(opened)])  # `bash <(...)`: the words of its command follow
            count += 1
            opened.append(count)
        elif t == ")":
            if opened:
                opened.pop()
            if values and values[-1] >= len(opened):
                values.pop()
            if out[-1].get("output_at", [0])[1:] == [None, len(opened)]:
                out[-1]["output_at"][1] = len(out[-1]["words"])
        else:
            # a command belongs to the deepest subshell any of its words is in: `X=$(cd a` is the cd's
            if len(opened) >= len(out[-1]["frames"]):
                out[-1]["frames"] = tuple(opened)
            words = out[-1]["words"]
            if asked == len(opened) and not words and t != "in":
                asked = None                     # another command begins, so no `in` of a later loop belongs to that `case`
            if t in ("case", "esac", "in", "{"):
                leads = all(w in WRAPPERS or ASSIGNMENT.match(w) for w in words)
                if t == "case" and leads:
                    asked = len(opened)
                elif t == "esac" and leads and cases:
                    cases.pop()
                elif (t == "in" or t == "{" and len(words) > 1) and asked == len(opened):
                    cases.append(asked)
                    asked, pattern = None, len(words) + 1
            words.append(t)
            if t == "[[":                         # a command of its own, and no text that only looks like it
                test = test or all(w in WRAPPERS or ASSIGNMENT.match(w) for w in words[:-1])
            elif t == "]]":
                test = False
    for c in out:
        if "output_at" in c:
            begin, end, _ = c["output_at"]
            c["output_at"] = (len(c["words"]) - begin, 0 if end is None else len(c["words"]) - end)
    return [c for c in out if c["words"]]


def split_punctuation(token: str) -> list[str]:
    """A run of punctuation as its parts. shlex hands over a parenthesis and the separator after it
    as one token (`);`, `)&&`, `)|`, a `)` and a newline), and read as a word that token joins the
    next command to the one before it, so a `git` after `X=$(date);` was never seen. `>(` and `<(`
    open a process substitution, which is not a file the command writes."""
    if len(token) < 2 or not set(token) <= set(PUNCTUATION) or not set(token) & set("()"):
        return [token]
    parts = re.findall(r"[()]|[^()]+", token)
    out = []
    for i, part in enumerate(parts):
        if part[-1] in "<>" and parts[i + 1:i + 2] == ["("]:
            part = part[:-1]
        if part:
            out.append(part)
    return out


def without_heredoc_bodies(command: str) -> str:
    """The command line with every here-document body blanked out, character for character, so each
    position in the result names the same place in the original line. A body is data (a commit
    message, a script being written to a file), never shell words, so a hook that looks for a command
    word, or rewrites one in place, reads this instead of the raw line. Newlines stay, and so do the
    operator line and the closing delimiter."""
    out = list(command)
    for m in HEREDOC_PARTS.finditer(command):
        if m.group(5):
            for i in range(m.start(5), m.end(5)):
                if out[i] != "\n":
                    out[i] = " "
    return "".join(out)


def bracket_after(text: str, i: int) -> int | None:
    """The index of the `)` that ends what began just before `i`, as the shell finds it. A bracket in quotes, behind a
    backslash or in a comment is a letter, and a `$(...)` between double quotes has quotes of its own. None when it never ends."""
    depth, start = 0, i
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            ansi = i > start and text[i - 1] == "$"
            i += 1
            while i < len(text) and text[i] != "'":
                i += 2 if ansi and text[i] == "\\" else 1
        elif c == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                if text.startswith("$(", i):
                    end = bracket_after(text, i + 2)
                    if end is None:
                        return None
                    i = end
                i += 2 if text[i] == "\\" else 1
        elif c == "#" and (i == start or text[i - 1] in " \t\n;&|("):
            end = text.find("\n", i)
            if end < 0:
                return None
            i = end
        elif c == ")" and depth == 0:
            return i
        else:
            depth += (c == "(") - (c == ")")
        i += 1
    return None


def end_of_substitution(text: str, i: int) -> int | None:
    """Where the substitution ends whose text begins at `i`. When the quotes in it do not pair, the brackets alone are
    counted, so that it is still read."""
    try:
        end = bracket_after(text, i)
    except RecursionError:                         # a thousand `"$(` in each other
        end = None
    if end is not None:
        return end
    depth = 0
    for j in range(i, len(text)):
        if text[j] == ")" and depth == 0:
            return j
        depth += (text[j] == "(") - (text[j] == ")")
    return None


def strip_comments(command: str) -> str:
    """The command line without its comments: a `#` that starts a word, outside quotes, to the end
    of its line (the newline stays, so the next line is still a command of its own)."""
    return _walked(command)


def without_quoted(command: str) -> str:
    """The command line without its comments, with its here-document bodies and all text in quotes
    blanked, so a pattern that looks for a command does not find one that is only named in a message."""
    return _walked(without_heredoc_bodies(command), bare=True)


#: text that opens and ends nothing, so a walk over a line takes it in one step
_PLAIN_TEXT = re.compile(r"[^\\$`\"'#()]+")


def _walked(command: str, flat: bool = False, bare: bool = False) -> str:
    """The command line without its comments, read as a shell reads it: a quote inside `"$(...)"` starts anew
    there. With `flat` each quote and backslash of such an inner command gets a backslash, so shlex, which knows one
    level of quotes alone, reads the outer word whole and gives the inner command back as it was written. With `bare`
    each quoted text is blanked to spaces, keeping its newlines and the marks of a single quote, while a command
    inside `"$(...)"` or backquotes stays readable."""
    out: list[str] = []
    opened: list[str] = []                         # what is open here, outermost first: `"`, `(` or a backquote
    quotes = 0                                     # how many of them are a `"`, counted, since a search for each piece takes long in a deep line
    i, n = 0, len(command)

    def put(text: str) -> None:
        if bare and opened and opened[-1] == '"':  # the whole piece is quoted text
            text = re.sub(r"[^\n]", " ", text)
        elif bare and text.startswith("'"):        # keep the marks of a single quote, blank what is between
            closed = len(text) > 1 and text.endswith("'")
            body = text[1:-1] if closed else text[1:]
            text = "'" + re.sub(r"[^\n]", " ", body) + ("'" if closed else "")
        inner = flat and quotes > (opened[-1:] == ['"'])  # a quote is open around the one that is open now
        out.append(text.replace("\\", "\\\\").replace('"', '\\"') if inner else text)

    while i < n:
        c, top = command[i], opened[-1] if opened else ""
        plain = _PLAIN_TEXT.match(command, i)
        if plain:
            put(plain.group())
            i = plain.end()
        elif c == "\\":
            put(command[i:i + 2])
            i += 2
        elif command.startswith("$(", i):
            put("$(")
            opened.append("(")
            i += 2
        elif c == "`":
            if top == "`":
                opened.pop()
                put(c)
            else:
                put(c)
                opened.append(c)
            i += 1
        elif c == '"':
            if top == '"':
                opened.pop()                       # and then its end is written as the level outside it reads it
                quotes -= 1
                put(c)
            else:
                put(c)
                opened.append(c)
                quotes += 1
            i += 1
        elif top == '"':
            put(c)
            i += 1
        elif c == "'":
            ansi = command.startswith("$", i - 1) if i else False         # $'...', where a backslash keeps a quote
            end = _ANSI_END.match(command, i + 1).end() if ansi else command.find("'", i + 1)
            text = command[i:] if end < 0 else command[i:end + 1]
            if ansi and flat and not quotes:
                text = _ANSI_QUOTE.sub(lambda m: "'\\''" if m.group(1) == "'" else m.group(), text)
            put(text)
            i = n if end < 0 else end + 1
        elif c == "#" and (i == 0 or command[i - 1] in " \t\n;&|()"):
            end = command.find("\n", i)
            i = n if end < 0 else end
        else:
            if c == "(":
                opened.append(c)
            elif c == ")" and top == "(":
                opened.pop()
            put(c)
            i += 1
    return "".join(out)


#: the text of a `$'...'` up to its end, and one escape in it
_ANSI_END = re.compile(r"(?:[^'\\]|\\.)*", re.S)
_ANSI_QUOTE = re.compile(r"\\(.)", re.S)


def unescape(text: str) -> str:
    """Text with the escapes `\\n` and `\\t` written out, as printf, echo -e and $'...' would write
    them, so a word after one starts a word for a pattern too."""
    return text.replace("\\n", "\n").replace("\\t", "\t")


def simple_commands(command: str) -> list[list[str]]:
    """The command line as simple commands (split on &&, ||, ;, |, & and newlines), each a list of
    words with its redirections and subshell parentheses dropped. An unfinished quote gives []."""
    return [c["words"] for c in parse(command)]


#: an interpreter that runs a module with -m
PYTHON = re.compile(r"^python[0-9.]*$")
#: the interpreter's own options that take a value, so the word after one is not the module
PYTHON_WITH_VALUE = {"-W", "-X", "--check-hash-based-pycs"}


def module_run(words: list[str]) -> tuple[str, list[str]] | None:
    """(the module, its own arguments) when the words run a Python module (`python3 -P -m pkg.cli merge 7`,
    `/opt/homebrew/bin/python3 -mpkg merge 7`), else None. A guard that knows a tool by its program name
    reads this too, so the same tool run as a module is the same command, never a way past it."""
    if not words or not PYTHON.match(os.path.basename(words[0])):
        return None
    i = 1
    while i < len(words) and words[i].startswith("-"):
        w = words[i]
        if w == "-m":
            return (words[i + 1], words[i + 2:]) if i + 1 < len(words) else None
        if w.startswith("-m") and len(w) > 2:
            return w[2:], words[i + 1:]
        if w in ("-c", "-", "--"):
            return None
        i += 2 if w in PYTHON_WITH_VALUE else 1
    return None


def unwrap(words: list[str]) -> list[str]:
    """The command without the assignments and wrappers in front of it (`VAR=x env nohup git`)."""
    i = 0
    while i < len(words):
        w = words[i]
        if w in WRAPPERS or ASSIGNMENT.match(w):
            i += 1
        elif w == "env":
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 2 if words[i] in ("-u", "--unset", "-C", "--chdir") else 1
        elif w == "rtk":
            i += 2 if words[i + 1:i + 2] and words[i + 1] in RTK_PASS_THROUGH else 1
        elif os.path.basename(w) in WRAPPER_PROGRAMS:
            with_value, plain = WRAPPER_PROGRAMS[os.path.basename(w)]
            i += 1
            while i < len(words) and words[i].startswith("-") and words[i] != "--":
                i += 2 if words[i] in with_value else 1
            if i < len(words) and words[i] == "--":
                i += 1
            i += plain
        else:
            break
    return words[i:]


#: a variable in a word: $NAME or ${NAME}
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_DEFAULTED = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):[-=]([^{}]*)\}")
#: words that may stand before the assignments of a line that only sets variables
DECLARE = {"export", "local", "declare", "readonly", "typeset"}


def expand(path: str, names: dict | None = None) -> str:
    """`path` with ~ and its variables expanded: those the line assigned itself first (`names`),
    then the environment's. `${F:-word}` is the variable when it has a value, else the word."""
    if ":-" in path or ":=" in path:
        path = _DEFAULTED.sub(lambda m: (names or {}).get(m.group(1)) or os.environ.get(m.group(1)) or m.group(2), path)
    if names:
        path = VARIABLE.sub(lambda m: names.get(m.group(1) or m.group(2), m.group(0)), path)
    return os.path.expandvars(os.path.expanduser(path))


#: the output of a command inside a word, as `$(...)`. Backquotes are left out: a word is read without its shell
#: quotes, and backquotes inside single quotes are how a text marks code
SUBSTITUTION = re.compile(r"\$\(([^()]*(?:\([^()]*\)[^()]*)*)\)")


def filled(text: str, names: dict, here: str, written: dict | None = None) -> tuple[str, list[str]]:
    """(`text` with what the line itself says about it filled in, the parts nothing here can read).

    A variable the line assigned, or the environment holds, becomes its value, and `$(cat FILE)` the file's text, which an earlier command
    on the line may have written. The parts left are a variable set anywhere else and the output of
    any other command. `$(date ...)` is not one of them, since it reads the clock as it runs."""
    unread: list[str] = []

    def value(m: re.Match) -> str:
        name = m.group(1) or m.group(2)
        found = names.get(name, os.environ.get(name))
        if found is None:
            unread.append(m.group(0))
            return m.group(0)
        return found

    def output(m: re.Match) -> str:
        words = m.group(1).split()
        if words[:1] == ["cat"] and len(words) == 2:
            body, _source = _read_from(os.path.join(here, expand(words[1], names)), written)
            if body:
                return body
        if words[:1] != ["date"]:
            unread.append(m.group(0))
        return m.group(0)

    # the variables first, since a value may itself hold a command (T="$(cat note.txt)"), and what a file
    # holds is its own text, where a dollar sign means nothing
    text = VARIABLE.sub(value, text)
    return SUBSTITUTION.sub(output, text), unread


def change_dir(here: str, args: list[str], names: dict | None = None) -> str:
    """Where a `cd` leaves the shell. `cd -` and a target that cannot be read leave it where it was."""
    targets = [a for a in args if not a.startswith("-") or a == "-"]
    if not targets:
        return os.path.expanduser("~")
    if targets[0] == "-":
        return here
    target = expand(targets[0], names) if names else targets[0]
    if not any(c in target for c in "$`*?"):
        # a plain path is where the shell goes, even when it does not exist yet (`mkdir -p x && cd x`)
        return os.path.normpath(os.path.join(here, expand(target)))
    return folder(here, target)


def folder(here: str, target: str, names: dict | None = None) -> str:
    """The folder a `cd` or `-C` names, or `here` when it is not one (a `$(...)`, a variable the
    hook cannot read, a path that does not exist): the shell's own folder is the best guess."""
    cand = os.path.normpath(os.path.join(here, expand(target, names)))
    return cand if os.path.isdir(cand) else here


#: how many letters other variables may bring into the value of one, beside the longest of them, and how many all may hold
LONGEST_GROWTH = 10_000
LONGEST_IN_ALL = 100_000


def assignments(words: list[str], names: dict) -> dict | None:
    """The variables a command that only sets them assigns (`L=~/x`, `export A=1 B=$A`), each
    expanded with what the line set before; None for any other command. A line such as
    `L=~/repo; git -C "$L" ...` names its folder this way."""
    rest = words[1:] if words and words[0] in DECLARE else words
    if not rest or not all(ASSIGNMENT.match(w) for w in rest):
        return None
    out = dict(names)
    for w in rest:
        key, value = w.split("=", 1)
        full = expand(value, out)
        most = max((len(out.get(m.group(1) or m.group(2), "")) for m in VARIABLE.finditer(value)), default=0)
        if len(full) - len(value) - most > LONGEST_GROWTH or full != value and (
                sum(map(len, out.values())) + len(full) - max(map(len, out.values()), default=0)) > LONGEST_IN_ALL:
            # values that each hold all before them double every time
            ending.fault("a variable of the command line grows too long to read")
            full = value
        out[key] = full
    return out


def parse_git(args: list[str], here: str, names: dict | None = None) -> dict | None:
    """One git command: the folder it runs in (after `-C`), the global options to run git the same
    way again, its subcommand and the subcommand's words. None when there is no subcommand."""
    where, passed = here, []
    i = 0
    while i < len(args) and args[i].startswith("-"):
        a = args[i]
        if a in GIT_GLOBAL_WITH_VALUE:
            if i + 1 >= len(args):
                return None
            v = args[i + 1]
            if a == "-C":
                where = folder(where, v, names)
            elif a == "-c":
                passed += [a, v]
            else:
                passed += [a, expand(v, names)]
            i += 2
            continue
        if a not in GIT_GLOBAL_DROPPED:
            passed.append(a)
        i += 1
    if i >= len(args):
        return None
    return {"dir": where, "globals": passed, "sub": args[i], "args": args[i + 1:]}


#: the first word of `NAME=$(...)`, as parse leaves it
SUBSTITUTED = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=\$$")


def steps(command: str, cwd: str):
    """Each simple command on the line (as parse gives it, its words unwrapped) with the folder it
    runs in, `names`, the variables the line assigned before it, `at`, its place in what parse gives, and
    `negated`, whether a `!` in front turns its result around. `cd`, `pushd` and `popd` are
    followed and not given out, and neither is a command that only sets variables. `$PWD` is the
    folder the shell is in at that point, as the shell keeps it, not the hook's own. A subshell, `( ... )`
    or `$( ... )`, keeps its `cd` and its variables to itself: once it closes, what follows runs where
    the line was before it opened. `stdin` names the files whose text the command is given on its standard
    input, by a `<`, by an `exec <` before it or by what is piped into it, and `prints` those whose text it prints
    itself (see `_passed_on`), each as an absolute path. `fed` is the text it is given by a pipe, when the line holds it. A group, a loop and a subshell print what their steps print.
    The word that closes a group, a loop or a condition is a step of its own when its output goes to a file. It is
    given out with the folder and the names the line had where the group opened, since the shell opens that file before
    it runs the group, and `said` holds the text the group's own steps print (see `_said`), or None when none is known."""
    here, stack, names = cwd, [], {"PWD": cwd}
    handed: list[str] = []                    # the files whose text the step before this one prints
    groups: list[list[str]] = [[]]            # the same for each open group, loop or subshell, the line itself first
    texts: list[tuple] = [([], cwd, names)]   # beside each of them, the text it prints and where the line was then
    levels: list[int] = []                    # how many of them were open as each open subshell began
    standing: list[str] = []                  # what `exec < FILE` gives every step after it
    fed: str | None = None                    # the text the step before this one prints, when the line holds it
    frames: tuple = ()
    saved: list = []                          # the folder, pushd stack and names as each open subshell began
    assigned: dict = {}                       # a subshell's number -> the variable `NAME=$(...)` gives its output
    last: dict = {}                           # a subshell's number -> the words of the last command it ran
    for at, cmd in enumerate(parse(command)):
        inside = cmd.get("frames", ())
        same = 0
        while same < min(len(frames), len(inside)) and frames[same] == inside[same]:
            same += 1
        while len(saved) > same:
            number, reached = frames[len(saved) - 1], here
            here, stack, names = saved.pop()
            within = levels.pop()
            handed = [f for g in groups[within:] for f in g] + handed
            del groups[within:], texts[within:]
            name = assigned.pop(number, None)
            # `L=$(cd D && pwd)` prints the folder the subshell reached, so L names that folder
            if name and os.path.basename((last.get(number) or [""])[0]) == "pwd":
                names = dict(names, **{name: reached})
        if not cmd["piped"]:
            groups[-1] += handed
            handed = []
        for _ in inside[same:]:
            saved.append((here, list(stack), dict(names)))
            levels.append(len(groups))
            groups.append([])
            texts.append(([], here, names))
        frames = inside
        opens = SUBSTITUTED.match(cmd["words"][0]) if cmd["words"] and len(inside) > same else None
        if opens:
            assigned[inside[-1]] = opens.group(1)
        if inside:
            last[inside[-1]] = unwrap(cmd["words"])
        set_now = assignments(cmd["words"], names)
        if set_now is not None:
            names, fed = set_now, None
            continue
        words = unwrap(cmd["words"])
        front = cmd["words"][:len(cmd["words"]) - len(words)]
        for w in [*front, *words[:1]]:
            if w in _GROUP_OPENS:
                groups.append([])
                texts.append(([], here, names))
        closed = None
        reads = [os.path.join(here, expand(f, names)) for f in cmd["reads"]]
        if [*front, *words][0] in _GROUP_CLOSES and len(groups) > (levels[-1] + 1 if levels else 1):
            reads += groups.pop()
            handed = reads
            closed = texts.pop()
            if [*front, *words][0] == "esac":     # which branch ran is not known, so what one of them set is not either
                names = {k: v for k, v in names.items() if k == "PWD" or closed[2].get(k) == v}
            if not words and cmd["writes"]:       # a `}` runs nothing, and its output file is written all the same
                words, front = front[:1], []
            elif not words and cmd["after"] != "|":
                texts[-1][0].extend(closed[0])
        if not words:
            if front[-1:] == ["exec"] and reads:
                standing = reads
            continue
        name = os.path.basename(words[0])
        if name in ("cd", "pushd", "popd"):
            if name == "pushd":
                stack.append(here)
            if name == "popd":
                here = stack.pop() if stack else here
            else:
                here = change_dir(here, words[1:], names)
            names, fed = dict(names, PWD=here), None
        else:
            env = dict(w.split("=", 1) for w in front if ASSIGNMENT.match(w))
            stdin = reads or (handed if cmd["piped"] else standing)
            handed = _passed_on(words, stdin, here, names)
            said = ("\n".join(closed[0]) or None) if closed else _said(words, cmd["heredoc"])
            given = fed if cmd["piped"] else None
            fed = said if closed else given if name in ("cat", "tee") and cmd["heredoc"] is None and (
                name == "tee" or all(w == "-" for w in words[1:])) else _printed(words, cmd["heredoc"])
            if said and not cmd["writes"] and cmd["after"] != "|":
                texts[-1][0].append(said)         # it goes on to the group around this step
            there, known = closed[1:] if closed else (here, names)
            yield dict(cmd, words=words, env=env, names=dict(known), at=at, stdin=stdin, prints=handed,
                       said=said, negated=front.count("!") % 2 == 1, fed=given), there


#: the words that open a group of steps whose output goes on as one, and those that close it
_GROUP_OPENS = {"{", "for", "while", "until", "if", "case", "select"}
_GROUP_CLOSES = {"}", "done", "fi", "esac"}
#: the names a command's standard input has where a file is asked for
STDIN_NAMES = {"-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"}
#: programs that print the text of the files they name and of what they are given, whole or a part of it
PRINTS_ITS_FILES = {"cat", "head", "tail", "tac", "nl", "grep", "egrep", "fgrep", "rg", "sed", "awk", "sort", "uniq", "cut",
                    "tr", "jq", "paste", "join", "comm", "fold", "fmt", "column", "expand", "rev"}


def _said(words: list[str], heredoc: str | None) -> str | None:
    """The text a command prints, when the line itself holds it: a here-document given to `cat` or `tee`, or the words
    of `echo` and `printf`. None for any other command."""
    prog = os.path.basename(words[0])
    if prog in ("cat", "tee") and heredoc is not None:
        return heredoc
    return " ".join(words[1:]) if prog in ("echo", "printf") else None


_PLACE = re.compile(r"%(?:%|([-+ #0]*[0-9]*(?:\.[0-9]*)?)(?:l|ll|h|q|j|z|t)?([a-zA-Z]))")


def _printed(words: list[str], heredoc: str | None = None) -> str | None:
    """What `_said` gives, as a shell that is given it would read it: without the options of `echo`, and with the words
    of `printf` in the places of its format."""
    said, prog, rest = _said(words, heredoc), os.path.basename(words[0]) if words else "", words[1:]
    if prog == "echo":
        raw = False
        while rest and re.fullmatch(r"-[neE]+", rest[0]):
            raw, rest = "E" in rest[0] and "e" not in rest[0], rest[1:]
        return " ".join(rest) if raw else unescape(" ".join(rest))
    if prog != "printf" or not rest:
        return said
    if rest[0] == "-v":                                           # it gives the text to a variable
        return None
    rest = rest[1:] if rest[0] == "--" else rest
    form, values, out = unescape(rest[0]) if rest else "", rest[1:], ""
    most = LONGEST_GROWTH + sum(map(len, rest))                   # only what the format adds is growth

    def place(m: re.Match) -> str:
        if m.group() == "%%":
            return "%"
        value = values.pop(0) if values else ""
        # a great width brings nothing but blanks
        return f"%{m.group(1)}s" % value if m.group(2) in "sb" and not re.search(r"\d{3}", m.group(1)) else value

    while True:
        left = len(values)
        out += _PLACE.sub(place, form)
        if len(out) > most:
            ending.fault("the text of a printf grows too long to read")
            return out
        if not values or len(values) == left:
            return out


def _passed_on(words: list[str], stdin: list[str], here: str, names: dict | None = None) -> list[str]:
    """The files whose text this command prints, whole or in part: for a program of PRINTS_ITS_FILES those it names
    and what it is given (`cat` reads that only where no file is named or a `-` stands for it), and what a `tee` is
    given, or a group that ends here printed. Which part goes out is not known here, so the whole file counts. Any
    other program hands on none."""
    prog = os.path.basename(words[0])
    if prog == "tee" or prog in _GROUP_CLOSES:
        return stdin
    if prog not in PRINTS_ITS_FILES:
        return []
    named = [w for w in words[1:] if w in STDIN_NAMES or not w.startswith("-")]
    files = [f for w in named for f in (stdin if w in STDIN_NAMES else [os.path.join(here, expand(w, names))])]
    return files if prog == "cat" and named else list(dict.fromkeys([*stdin, *files]))


def walk(command: str, cwd: str):
    """Each simple command on the line, as its unwrapped words, with the folder it runs in."""
    for cmd, here in steps(command, cwd):
        yield cmd["words"], here


def writes(command: str, cwd: str, edits: bool = True) -> list[tuple[str, str]]:
    """(file, text) for the text the line writes into files, as absolute paths: a here-document
    given to a command whose output goes to a file or to `tee`, the words of `echo` or `printf`
    redirected to a file, all of these from inside a group, a loop or a condition whose own output goes
    there (`{ echo a; cat <<E ... } >> f`, while the text inside a subshell, `( ... ) > f`, is not read),
    and the new text of each substitution a `sed -i` or `perl -i -p` makes in the files it edits (see
    `in_place`; without `edits` those are left out, for a caller that takes a text as all the file will hold). Text a program makes itself is not known here and is not
    given out. A
    target's variables are expanded with those the line assigned (`D=/tmp/x && cat > $D/f`), so the
    file is judged where it really goes, not as a path under the current folder. A target that still
    starts with a variable after that (one the line did not assign and the environment does not
    hold, or a `$(...)`) is joined to the current folder, the cautious reading for a hook that keeps
    text out of a folder. `write_targets` gives each target as written, for a hook that must not
    guess where it goes."""
    return [(os.path.normpath(os.path.join(here, target)), text)
            for here, target, text in write_targets(command, cwd, edits)]


#: programs whose inline code, a here-document or the argument of `-c` or `-e`, can write a file itself
SCRIPT_PROGRAM = re.compile(r"^(?:python[0-9.]*|node|ruby|perl)$")
SCRIPT_FLAGS = ("-c", "-e")
#: a quoted string in code that is not Python (or Python that does not parse), on one line
QUOTED_LITERAL = re.compile(r"'([^'\n]*)'" + r'|"([^"\n]*)"')


def inline_programs(command: str, cwd: str) -> list[tuple[str, str, str]]:
    """(program, code, the folder it runs in) for each program on the line that is given its code
    inline: a here-document to `python3 -`, or `python3 -c CODE`, `node -e CODE`, `perl -e CODE`."""
    out = []
    for cmd, here in steps(command, cwd):
        words = cmd["words"]
        program = os.path.basename(words[0])
        if not SCRIPT_PROGRAM.match(program):
            continue
        if cmd.get("heredoc"):
            out.append((program, cmd["heredoc"], here))
        out += [(program, words[i + 1], here) for i, w in enumerate(words[:-1]) if w in SCRIPT_FLAGS]
    return out


def inline_scripts(command: str, cwd: str) -> list[tuple[str, str]]:
    """(code, the folder it runs in) for each program given its code inline (see inline_programs)."""
    return [(code, here) for _program, code, here in inline_programs(command, cwd)]


def _code_tree(code: str) -> ast.Module:
    """The syntax tree of code that stands on a line, without Python's warnings about it on a hook's own output."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(code)


def script_literals(code: str) -> list[str]:
    """The string literals in a piece of code: every str constant when it parses as Python (an
    f-string's fixed parts included), else every quoted string on one line."""
    try:
        tree = _code_tree(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        # code nested too deeply for the parser (RecursionError) is read the plain way too, so a hook never
        # stops on odd input
        return [a or b for a, b in QUOTED_LITERAL.findall(code)]
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def script_writes(command: str, cwd: str) -> list[tuple[str, str]]:
    """(file, text) for each file that a program's inline code names as a literal absolute or `~` path,
    with the code's other string literals as the text. What the code does with them is not known here,
    so this is for a hook that judges text a program may write into a file it names (a time in a note
    written by a Python here-document), never for one that must know what a file will hold."""
    out = []
    for code, here in inline_scripts(command, cwd):
        literals = script_literals(code)
        paths = [x for x in literals if x.startswith(("/", "~")) and "\n" not in x and " " not in x.strip()]
        text = "\n".join(x for x in literals if x not in paths)
        out += [(os.path.normpath(os.path.join(here, os.path.expanduser(x))), text) for x in paths]
    return out


#: Python calls that change the file their FIRST argument names, by module (`os.remove(p)`)
FIRST_ARG_WRITES = {
    "os": {"remove", "unlink", "rmdir", "removedirs", "mkdir", "makedirs", "truncate", "rename", "replace",
           "renames", "chmod", "chown", "utime"},
    "shutil": {"rmtree", "move", "chown"},
}
#: Python calls that change the file their SECOND argument names (`shutil.copy(src, dst)`)
SECOND_ARG_WRITES = {
    "os": {"rename", "replace", "renames", "symlink", "link"},
    "shutil": {"copy", "copy2", "copyfile", "copytree", "copymode", "copystat", "move"},
}
#: methods of a path object that change the file the path names (`Path(p).write_text(...)`)
PATH_METHOD_WRITES = {"write_text", "write_bytes", "mkdir", "touch", "unlink", "rmdir", "rename", "replace",
                      "chmod", "symlink_to", "hardlink_to"}
#: methods of a path object that change the file their first argument names (`p.rename(target)`)
PATH_METHOD_TARGETS = {"rename", "replace"}
#: functions that build a path from their first argument
PATH_BUILDERS = {"Path", "PurePath", "PosixPath", "expanduser", "abspath", "realpath", "normpath"}
#: a mode that opens a file to change it
WRITE_MODE = re.compile(r"[wax+]")
#: a write call in code that is not Python, with a literal path inside its own parentheses: Node's fs
#: writes (the destination of copyFile and rename too), Perl's open for writing, unlink and mkdir, and
#: Ruby's File writes
OTHER_WRITES = (
    # kept as texts: compiling them at import would cost every hook time at its start, and re caches each one on first use
    r"""\b(?:writeFile|appendFile|mkdir|rmdir|rm|unlink|truncate|chmod)(?:Sync)?\(\s*(['"`])([^'"`]+)\1""",
    r"""\b(?:copyFile|rename|cp|symlink)(?:Sync)?\(\s*(['"`])[^'"`]*\1\s*,\s*(['"`])([^'"`]+)\2""",
    r"""\bopen\s*\(?\s*(?:my\s+)?\\?[$\w]+\s*,\s*(['"])(?:\+?>>?|\+<)\1\s*,\s*(['"])([^'"]+)\2""",
    r"""\bopen\s*\(?\s*(?:my\s+)?\\?[$\w]+\s*,\s*(['"])\s*(?:\+?>>?|\+<)\s*([^'"]+)\1""",
    r"""\b(?:unlink|mkdir|rmdir)\s*\(?\s*(['"])([^'"]+)\1""",
    r"""\bFile(?:Utils)?\.(?:write|delete|unlink|mkdir_p|rm_rf|rm|touch)\(\s*(['"])([^'"]+)\1""",
)


def _python_write_targets(tree) -> list[str]:
    """The literal paths a parsed Python script writes: what each write call acts on, when that is a
    string literal, a path built from one (`Path('x')`, `Path('x') / 'y'`, `os.path.expanduser('x')`,
    `os.path.join('x', 'y')`), or a plain name assigned one of those. A literal the code only reads, or
    passes to anything else, is not a target."""
    names: dict[str, list[tuple[tuple, str, bool]]] = {}
    imported: dict[str, str] = {}

    def path_of(node) -> tuple[str, bool] | None:
        """(the literal path, whether it is a path object) that an expression stands for, or None."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value, False
        if isinstance(node, ast.Name):
            # the value the name holds on that line: the newest assignment above it (`p = 'a'` ... `p = 'b'`)
            where = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
            found = [(at, value, obj) for at, value, obj in names.get(node.id, []) if at <= where]
            return found[-1][1:] if found else None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left, right = path_of(node.left), path_of(node.right)
            if left and right:
                return left[0].rstrip("/") + "/" + right[0], True
            return None
        if isinstance(node, ast.Call) and node.args:
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if name == "join":
                parts = [path_of(a) for a in node.args]
                return (os.path.join(*[p[0] for p in parts]), False) if all(parts) else None
            if name in PATH_BUILDERS:
                inner = path_of(node.args[0])
                return (inner[0], name[0].isupper() or inner[1]) if inner else None
        return None

    def module_of(func) -> tuple[str, str]:
        """(module, function) a call names: `os.remove` and `from os import remove` both give os, remove."""
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            return imported.get(func.value.id, func.value.id), func.attr
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute):
            return func.value.attr, func.attr
        if isinstance(func, ast.Name):
            return imported.get("." + func.id, ""), func.id
        return "", ""

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update({a.asname or a.name: a.name for a in node.names})
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.update({"." + (a.asname or a.name): node.module.split(".")[0] for a in node.names})
    # a name keeps every path it is assigned, in the order the code assigns them
    for node in sorted((n for n in ast.walk(tree) if isinstance(n, ast.Assign)),
                       key=lambda n: (n.end_lineno, n.end_col_offset)):
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            value = path_of(node.value)
            if value:
                names.setdefault(node.targets[0].id, []).append(((node.end_lineno, node.end_col_offset), *value))

    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        module, name = module_of(node.func)
        args = node.args
        if name == "open" and module in ("", "io", "codecs") and args:
            mode = args[1] if len(args) > 1 else next((k.value for k in node.keywords if k.arg == "mode"), None)
            target = path_of(args[0])
            if target and isinstance(mode, ast.Constant) and isinstance(mode.value, str) \
                    and WRITE_MODE.search(mode.value):
                out.append(target[0])
            continue
        if module in FIRST_ARG_WRITES and name in FIRST_ARG_WRITES[module] and args and path_of(args[0]):
            out.append(path_of(args[0])[0])
        if module in SECOND_ARG_WRITES and name in SECOND_ARG_WRITES[module] and len(args) > 1 \
                and path_of(args[1]):
            out.append(path_of(args[1])[0])
        if isinstance(node.func, ast.Attribute) and node.func.attr in PATH_METHOD_WRITES | {"open"}:
            receiver = path_of(node.func.value)
            # a path object's own methods: a plain string's replace or a file object's write is not one
            if not receiver or not receiver[1]:
                continue
            if node.func.attr == "open":
                mode = args[0] if args else next((k.value for k in node.keywords if k.arg == "mode"), None)
                if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and WRITE_MODE.search(mode.value):
                    out.append(receiver[0])
                continue
            out.append(receiver[0])
            if node.func.attr in PATH_METHOD_TARGETS and args and path_of(args[0]):
                out.append(path_of(args[0])[0])
    return out


def _other_write_targets(code: str) -> list[str]:
    """The literal paths inside the parentheses of a write call in code that is not Python (OTHER_WRITES)."""
    return [m.group(m.lastindex) for pattern in OTHER_WRITES for m in re.finditer(pattern, code)]


def code_write_targets(program: str, code: str) -> list[str]:
    """The files a program's inline code writes, as the code names them literally (see script_write_targets)."""
    targets = None
    if program.startswith("python"):
        try:
            targets = _python_write_targets(ast.parse(code))
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            targets = None
    if targets is None:
        targets = _other_write_targets(code) + [
            m.group(2) for m in re.finditer(
                r"""\bopen\(\s*(['"])([^'"]+)\1\s*,\s*(?:mode\s*=\s*)?['"][^'"]*[wax+]""", code)]
    return [os.path.expanduser(t) for t in targets if t.strip() and "\n" not in t]


def script_write_targets(command: str, cwd: str) -> list[tuple[str, str]]:
    """(the folder the code runs in, the target as the code names it) for each file that inline code on
    the line writes, where the code names it as a literal (see inline_programs). Python is read by its
    syntax tree and only what a write call acts on counts, so code that reads one file and writes another
    names only the second. Code in another language counts a literal only inside a write call's own
    parentheses. Python that does not parse is read that way too, so a hook never stops on odd input. A
    target can still start with a shell variable (`$S/x`, the shell fills it in an unquoted
    here-document), so a caller judges it as it judges such a redirection (unknown_start)."""
    return [(here, t) for program, code, here in inline_programs(command, cwd)
            for t in code_write_targets(program, code)]


def script_write_paths(command: str, cwd: str) -> list[str]:
    """The files inline code on the line writes (script_write_targets), as absolute paths. A target that
    starts with a shell variable is joined to the folder, the cautious reading."""
    return [os.path.normpath(os.path.join(here, t)) for here, t in script_write_targets(command, cwd)]


def unknown_start(target: str) -> bool:
    """Whether a path, after expansion, still starts with a variable or a command substitution."""
    return target.startswith(("$", "`"))


def after_unknown(target: str) -> str:
    """The part of a path after the last piece the hook cannot read, from its first `/` on:
    `/worktrees/x` for `$T/worktrees/x`, and "" when nothing known follows."""
    rest = re.split(r"[$`]", target)[-1]
    return rest[rest.find("/"):] if "/" in rest else ""


def write_targets(command: str, cwd: str, edits: bool = True):
    """(folder, target with the line's variables expanded, text) for each write `writes` reads.
    Without `edits`, a `sed -i` or `perl -i -p` edit is left out, for a caller that takes each text
    as the whole of what the file will hold."""
    piped_text = None                        # what the command before a `|` printed, when known
    for cmd, here in steps(command, cwd):
        words = cmd["words"]
        prog = os.path.basename(words[0])
        edit = in_place(words) if edits else None
        if edit is not None:
            texts, files = edit
            for f in files:
                for text in texts or [""]:
                    yield here, expand(f, cmd.get("names")), text
            piped_text = None
            continue
        targets = list(cmd["writes"])
        if prog == "tee":
            targets += [w for w in words[1:] if not w.startswith("-")]
        text = cmd["said"]
        if text is None and prog == "tee" and cmd["piped"]:
            text = piped_text
        piped_text = text if not targets else None
        if text is None:
            continue
        for t in targets:
            if t not in NOT_FILES:
                yield here, expand(t, cmd.get("names")), text


def written_paths(command: str, cwd: str) -> set[str]:
    """Every file the line writes into or edits, as absolute paths, whether or not the text it puts
    there can be read: the target of an output redirection, the files `tee` writes, and the files a
    `sed -i` or `perl -i -p` edits."""
    out = set()
    for cmd, here in steps(command, cwd):
        words = cmd["words"]
        targets = list(cmd["writes"])
        if os.path.basename(words[0]) == "tee":
            targets += [w for w in words[1:] if not w.startswith("-")]
        edit = in_place(words)
        if edit is not None:
            targets += edit[1]
        out |= {os.path.normpath(os.path.join(here, expand(t, cmd.get("names"))))
                for t in targets if t not in NOT_FILES}
    return out


def read_note(path: str, command: str, cwd: str) -> str:
    """What a refusal says when the text it names was read from a file the command names (a body,
    notes, message or input file). A PreToolUse hook runs before the command, so it reads that file
    as it stands then. A command that rewrites the file and sends it in the same call is refused
    again for the old text, so the note says to change the file in a call of its own first, and says
    so plainly when the same line writes the file."""
    path = os.path.normpath(path)
    rel = os.path.relpath(path, cwd)
    shown = rel if not rel.startswith("..") else path
    if path in written_paths(command, cwd):
        return (f"This command also writes {shown}, but the check reads {shown} as it is now, before "
                f"the command runs. Write {shown} in a call of its own, then send the command again")
    return (f"That text was read from {shown} as it is now, before the command runs. Change {shown} "
            f"in a call of its own, then send the command again")


def read_notes(sources: list[str | None], payload: dict) -> str:
    """What to know about each file the refused texts of one call were read from, each with a space before it,
    or "" when every text stood in the call itself."""
    command = str((payload.get("tool_input") or {}).get("command", ""))
    cwd = payload.get("cwd") or os.getcwd()
    return "".join(f" {read_note(s, command, cwd)}." for s in dict.fromkeys(sources) if s)


def named(found: list[str], most: int = 6) -> str:
    """The findings of one refusal as one phrase, each once and at most `most` of them, with the count of the
    rest. A refusal that names one place of several costs one more try for each of the others."""
    each = list(dict.fromkeys(found))
    shown, left = each[:most], len(each) - most
    if left > 0:
        return ", ".join(shown) + f" and {left} more"
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


# --- edits in place -------------------------------------------------------------------------------

#: the sed command letters that take no argument, so the next command may follow on the same line
SED_BARE = set("dDgGhHlnNpPqQxzF=")
#: Perl's paired delimiters, for `s{...}{...}` and the like
PERL_PAIRS = {"{": "}", "(": ")", "[": "]", "<": ">"}
#: a Perl statement that is a substitution, up to its first delimiter
PERL_SUBST = re.compile(r"s\s*([^\w\s=,;)])")
#: Perl's flags after a substitution, and the digits after -0 or -l
PERL_FLAGS = re.compile(r"[a-z]*")
PERL_DIGITS = re.compile(r"x[0-9A-Fa-f]*|[0-7]*")


def in_place(words: list[str]) -> tuple[list[str], list[str]] | None:
    """(new texts, files) for a command that edits files in place with substitutions, or None for
    any other command. It reads `sed -i` (GNU's `-i[SUFFIX]` and `--in-place`, and the BSD form whose
    extension is the next word, `-i ''` or `-i .bak`) with its script as `-e` or the first plain word,
    and `perl -i[ext] -p` with its code in `-e`. The texts are the replacements of the script's `s`
    commands (sed's `s/OLD/NEW/flags`, with an address before it, and Perl's `s/OLD/NEW/`, `s{OLD}{NEW}`
    and the like), with their escapes read. Any other command in the script is skipped, a replacement
    Perl evaluates as code (the `e` flag) is left out, and a script from a file gives no text. The
    files are the words after the script, as written."""
    if not words:
        return None
    prog = os.path.basename(words[0])
    if prog in ("sed", "gsed"):
        found = _sed_in_place(words[1:])
        return found and ([t for s in found[0] for t in _sed_replacements(s)], found[1])
    if prog == "perl":
        found = _perl_in_place(words[1:])
        return found and (_perl_replacements(found[0]), found[1])
    return None


def _sed_in_place(args: list[str]) -> tuple[list[str], list[str]] | None:
    """(scripts, files) for a sed command that edits in place, else None."""
    edits, scripts, files = False, [], []
    given, rest, i = False, False, 0           # given: a script came from -e, -f or a plain word
    while i < len(args):
        a = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else None
        if rest or a == "-" or not a.startswith("-"):
            if given:
                files.append(a)
            else:
                scripts.append(a)
                given = True
        elif a == "--":
            rest = True
        elif a.startswith("--"):
            name, eq, value = a.partition("=")
            if name == "--in-place":
                edits = True
            elif name in ("--expression", "--file"):
                if not eq:
                    value, i = nxt, i + 1
                if name == "--expression" and value is not None:
                    scripts.append(value)
                given = True
            elif name == "--line-length" and not eq:
                i += 1
        else:
            for j, c in enumerate(a[1:], 1):
                tail = a[j + 1:]
                if c == "i":
                    edits = True
                    if not tail and nxt is not None and (nxt == "" or nxt.startswith(".")):
                        i += 1                 # BSD sed's extension, a word of its own
                    break                      # the rest of the word is GNU's suffix
                if c in "ef":
                    value = tail
                    if not tail:
                        value, i = nxt, i + 1
                    if c == "e" and value is not None:
                        scripts.append(value)
                    given = True
                    break
                if c == "l":
                    if not tail:
                        i += 1
                    break
        i += 1
    return (scripts, files) if edits and files else None


def _sed_replacements(script: str) -> list[str]:
    """The replacement of each `s` command in a sed script, with its escapes read."""
    out: list[str] = []
    i, n = 0, len(script)
    while i < n:
        c = script[i]
        if c in " \t\n;{}!,$~+" or c.isdigit():
            i += 1                             # separators and line addresses
        elif c in "/\\":                       # a regular expression address, /re/ or \cREc
            delim = c if c == "/" else script[i + 1:i + 2]
            end = _closing(script, i + (1 if c == "/" else 2), delim, delim) if delim else None
            if end is None:
                return out
            i = end + 1
            while i < n and script[i] in "IM":
                i += 1
        elif c in "sy":
            delim = script[i + 1:i + 2]
            if not delim or delim in "\\\n":
                return out
            middle = _closing(script, i + 2, delim, delim)
            end = None if middle is None else _closing(script, middle + 1, delim, delim)
            if end is None:
                return out
            if c == "s":
                out.append(_unescape(script[middle + 1:end], delim))
            i = _sed_command_end(script, end + 1, flags=True)
        elif c in SED_BARE:
            i = _sed_command_end(script, i + 1, flags=False)
        else:                                  # a, i, c, r, w, b and the rest take the line
            nl = script.find("\n", i)
            i = n if nl < 0 else nl + 1
    return out


def _sed_command_end(script: str, i: int, flags: bool) -> int:
    """Where the next sed command may start after one that ended at `i`: after its flags (and a
    `w file`, which takes the rest of the line), at the next `;`, `}` or newline."""
    n = len(script)
    while i < n and script[i] not in ";}\n":
        if flags and script[i] == "w":
            nl = script.find("\n", i)
            return n if nl < 0 else nl
        i += 1
    return i


def _perl_in_place(args: list[str]) -> tuple[str, list[str]] | None:
    """(code, files) for a perl command that edits in place and prints each line (`-i` with `-p`),
    with its code in `-e` or `-E`, else None."""
    edits = printing = False
    code: list[str] = []
    files: list[str] = []
    switches, i = True, 0
    while i < len(args):
        a = args[i]
        if not switches or a == "-" or not a.startswith("-"):
            if not code:
                return None                    # the program is a file
            switches = False
            files.append(a)
        elif a == "--":
            switches = False
        else:
            j = 1
            while j < len(a):
                c, tail = a[j], a[j + 1:]
                if c == "i":
                    edits = True
                    break                      # the rest of the word is the extension
                if c in "eE":
                    if tail:
                        code.append(tail)
                    elif i + 1 < len(args):
                        i += 1
                        code.append(args[i])
                    break
                if c in "0l":                  # -0777, -0x1ff, -l015: the digits are the value
                    m = PERL_DIGITS.match(tail)
                    j += 1 + len(m.group(0))
                    continue
                if c in "CDFIMmdx":            # the rest of the word is the value
                    break
                if c == "p":
                    printing = True
                j += 1
        i += 1
    return ("\n".join(code), files) if edits and printing and code and files else None


def _perl_replacements(code: str) -> list[str]:
    """The replacement of each statement of Perl code that is a substitution, with its escapes read.
    A statement that is something else is skipped to its `;`."""
    out: list[str] = []
    i, n = 0, len(code)
    while i < n:
        while i < n and code[i] in " \t\n;":
            i += 1
        m = PERL_SUBST.match(code, i)
        if m:
            open_ = m.group(1)
            close = PERL_PAIRS.get(open_, open_)
            middle = _closing(code, m.end(), open_, close)
            start, end = None, None
            if middle is not None and open_ in PERL_PAIRS:
                k = middle + 1
                while k < n and code[k].isspace():
                    k += 1
                if k < n:
                    second = code[k]
                    start = k + 1
                    end = _closing(code, start, second, PERL_PAIRS.get(second, second))
                    open_, close = second, PERL_PAIRS.get(second, second)
            elif middle is not None:
                start = middle + 1
                end = _closing(code, start, open_, close)
            if end is None:
                return out
            flags = PERL_FLAGS.match(code, end + 1).group(0)
            if "e" not in flags:
                out.append(_unescape(code[start:end], open_, close))
            i = end + 1 + len(flags)
        semicolon = code.find(";", i)
        i = n if semicolon < 0 else semicolon + 1
    return out


def _closing(text: str, i: int, open_: str, close: str) -> int | None:
    """The index of the delimiter that closes a part started just before `i`, skipping escaped
    characters and counting nested pairs when the delimiters differ, or None when it never closes."""
    depth = 0
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == close and depth == 0:
            return i
        if open_ != close:
            depth += (c == open_) - (c == close)
        i += 1
    return None


def _unescape(text: str, *delims: str) -> str:
    """A replacement as the text it writes: `\\n` and `\\t` are a newline and a tab, a backslash
    before a newline, a delimiter or another sign is that character, and a backslash before a letter
    or a digit (`\\1`, `\\U`) is kept as written."""
    out, i = [], 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in "nt":
                out.append("\n" if nxt == "n" else "\t")
            elif nxt in delims or not nxt.isalnum():
                out.append(nxt)
            else:
                out.append(text[i:i + 2])
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def git_invocations(command: str, cwd: str) -> list[dict]:
    """Every git command on the command line, in order, each as parse_git gives it, run from the
    folder a `cd` earlier on the line left the shell in."""
    found = []
    for cmd, here in steps(command, cwd):
        words = cmd["words"]
        if os.path.basename(words[0]) == "git":
            inv = parse_git(words[1:], here, cmd.get("names"))
            if inv:
                inv["stdin"] = cmd["heredoc"]
                inv["stdin_files"] = cmd["stdin"]
                inv["names"] = cmd.get("names") or {}
                found.append(inv)
    return found


def commit_plan(inv: dict) -> dict | None:
    """What a `git commit` takes from the working tree besides the index: `all` for -a/--all, and
    the pathspecs it names. None when the command is not a commit, or a dry run."""
    if inv["sub"] != "commit":
        return None
    plan: dict = {"all": False, "paths": [], "include": False}
    args = inv["args"]
    i, rest = 0, False
    while i < len(args):
        a = args[i]
        if rest:
            plan["paths"].append(a)
        elif a == "--":
            rest = True
        elif a in ("-a", "--all"):
            plan["all"] = True
        elif a in ("-i", "--include"):
            plan["include"] = True
        elif a == "--dry-run":
            return None
        elif a in COMMIT_WITH_VALUE:
            i += 1
        elif a.startswith("--") or a == "-":
            pass
        elif a.startswith("-"):
            for letter in a[1:]:                       # bundled short options: -am "text"
                if letter in COMMIT_SHORT_REQUIRED:
                    if letter == a[-1]:
                        i += 1                         # the value is the next word
                    break                              # or attached: the rest of the word
                if letter in COMMIT_SHORT_ATTACHED:
                    break                              # a key, when there is one, is attached
                if letter == "a":
                    plan["all"] = True
                if letter == "i":
                    plan["include"] = True
        else:
            plan["paths"].append(a)
        i += 1
    return plan


def add_plan(inv: dict) -> dict | None:
    """What a `git add` stages: `sweeping` for -A/-u/--all, else its pathspecs. None when the
    command is not an add, or a dry run."""
    if inv["sub"] != "add":
        return None
    plan: dict = {"sweeping": False, "paths": [], "force": False}
    args = inv["args"]
    i, rest = 0, False
    while i < len(args):
        a = args[i]
        if rest:
            plan["paths"].append(a)
        elif a == "--":
            rest = True
        elif a in ("-n", "--dry-run"):
            return None
        elif a in ADD_SWEEPING:
            plan["sweeping"] = True
        elif a in ("-f", "--force"):
            plan["force"] = True
        elif a in ADD_WITH_VALUE:
            i += 1
        elif a.startswith("--") or a == "-":
            pass
        elif a.startswith("-"):
            if "n" in a[1:]:
                return None
            if "A" in a[1:] or "u" in a[1:]:
                plan["sweeping"] = True
            if "f" in a[1:]:
                plan["force"] = True
        else:
            plan["paths"].append(a)
        i += 1
    return plan


# --- what a commit would record ------------------------------------------------------------------

Row = tuple[str, int, str]          # (path, line, text)


class Git:
    """Run git in one folder, with the global options the command line gave it."""

    def __init__(self, cwd: str, globals_: list[str]):
        self.cwd = cwd
        self.globals = list(globals_)
        self._top: str | None = None
        self._base: str | None = None

    def argv(self, *args: str) -> list[str]:
        """The words that start git with these arguments."""
        import shutil  # slow to load, and most hooks never run git, so import it only here
        return [shutil.which("git") or "/usr/bin/git", "--no-pager", *self.globals, "-c", "core.quotePath=false", *args]

    def run(self, *args: str, ok: tuple = (0,)) -> bytes | None:
        """git's output, or None when it says no, which is an exit not in `ok` or a folder that is not there yet or that
        nobody may enter. No answer gives None too, and the hook that asked has then not judged the call (`ending.fault`)."""
        try:
            p = subprocess.run(self.argv(*args), cwd=self.cwd, capture_output=True, timeout=GIT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            ending.fault("git did not answer in time")
            return None
        except (OSError, subprocess.SubprocessError, ValueError):
            if os.path.isdir(self.cwd) and os.access(self.cwd, os.X_OK):
                ending.fault("git did not start")
            return None
        if p.returncode < 0:
            ending.fault("git was ended before it answered")
            return None
        return p.stdout[:DIFF_LIMIT] if p.returncode in ok else None

    def toplevel(self) -> str | None:
        if self._top is None:
            out = self.run("rev-parse", "--show-toplevel")
            self._top = out.decode(errors="replace").strip() if out else ""
        return self._top or None

    def base(self) -> str:
        """HEAD, or the empty tree when the repository has no commit yet, so that a first commit's
        content is diffed like any other."""
        if self._base is None:
            if self.run("rev-parse", "--verify", "--quiet", "HEAD") is not None:
                self._base = "HEAD"
            else:
                out = self.run("hash-object", "-t", "tree", os.devnull)
                self._base = out.decode(errors="replace").strip() if out else "HEAD"
        return self._base

    def names(self, *args: str) -> list[str]:
        """The paths a diff touches."""
        out = self.run("diff", "--name-only", "-z", *args)
        return [p for p in out.decode(errors="replace").split("\0") if p] if out else []


def origin_slug(folder: str) -> str | None:
    """`owner/name` of the GitHub repository the folder's `origin` names, or None when it names none. No answer from git
    gives None too, and the hook that asked has then not judged the call (`ending.fault`)."""
    from .. import github_remote  # only the hooks that ask for a repository need it
    try:
        return github_remote.ask(folder, timeout_s=GIT_TIMEOUT_S)[0]
    except github_remote.NoAnswer:
        ending.fault("git did not say which repository the folder belongs to")
        return None


def added_lines(diff: bytes) -> list[Row]:
    """(path, line, text) for every line a unified diff without context adds. A `+++` row names
    the file only between `diff --git` and the first hunk: inside a hunk, a row that looks like
    one is a changed line of the file and is given out like any other."""
    out = []
    path, line, in_header = None, 0, False
    for row in diff.decode(errors="replace").splitlines():
        if row.startswith("diff --git "):
            in_header, path = True, None
        elif in_header and row.startswith("+++ "):
            path = row[6:] if row.startswith("+++ b/") else None
        elif row.startswith("@@"):
            in_header = False
            m = re.search(r"\+(\d+)", row)
            line = int(m.group(1)) if m else 0
        elif row.startswith("+") and path and not in_header:
            out.append((path, line, row[1:]))
            line += 1
    return out


def diff_rows(g: Git, *args: str) -> list[Row]:
    """The lines a diff adds."""
    out = g.run("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--text", "-U0",
                "--src-prefix=a/", "--dst-prefix=b/", *args)
    return added_lines(out) if out else []


def untracked_files(g: Git, specs: list[str], force: bool = False) -> list[str]:
    """The untracked files a `git add` of these pathspecs would stage (ignored ones too when it is
    forced), as paths from the top of the work tree."""
    listed = g.run("ls-files", "--others", *([] if force else ["--exclude-standard"]),
                   "--full-name", "-z", "--", *specs)
    return [p for p in listed.decode(errors="replace").split("\0") if p] if listed else []


def untracked_rows(g: Git, specs: list[str], force: bool = False) -> list[Row]:
    """The lines of the untracked files a `git add` of these pathspecs would stage, read from the
    working tree."""
    top = g.toplevel()
    if not top:
        return []
    out: list[Row] = []
    for rel in untracked_files(g, specs, force)[:MAX_FILES]:
        try:
            with open(os.path.join(top, rel), "rb") as fh:
                text = fh.read(READ_LIMIT).decode(errors="replace")
        except OSError:
            continue
        out += [(rel, n, row) for n, row in enumerate(text.splitlines(), 1)]
    return out


def commit_lines(command: str, cwd: str, repo: str | None = None) -> list[Row]:
    """Every line a `git commit` on this command line would record: the staged changes, the tracked
    changes for -a or after a `git add` on the same line, the untracked files such an add names,
    and the paths the commit itself names. Sorted by file and line, each line once. With `repo` (a
    work tree's top folder, as commit_repos gives it), only the commits into that repository."""
    return recorded(command, cwd, repo)[0]


def commit_repos(command: str, cwd: str) -> list[str]:
    """The top folders of the repositories the line commits into (a dry run is not a commit)."""
    tops = set()
    for inv in git_invocations(command, cwd):
        if inv["sub"] == "commit" and commit_plan(inv) is not None:
            top = Git(inv["dir"], inv["globals"]).toplevel()
            if top:
                tops.add(top)
    return sorted(tops)


def recorded(command: str, cwd: str, repo: str | None = None) -> tuple[list[Row], list[str]]:
    """What a `git commit` on this command line would record: its lines (as commit_lines) and the
    paths of the files, which a commit records even when they add no line. With `repo`, only the
    commits into that repository."""
    invs = git_invocations(command, cwd)
    commits = [(inv, commit_plan(inv)) for inv in invs if inv["sub"] == "commit"]
    adds = [(inv, add_plan(inv)) for inv in invs if inv["sub"] == "add"]
    rows: set[Row] = set()
    paths: set[str] = set()
    for inv, plan in commits:
        if plan is None:
            continue
        g = Git(inv["dir"], inv["globals"])
        if repo is not None and g.toplevel() != repo:
            continue
        if not plan["paths"] or plan["include"]:
            # `git commit <paths>` records only those paths, not the rest of the index
            rows.update(diff_rows(g, "--cached"))
            paths.update(g.names("--cached"))
        if plan["all"]:
            rows.update(diff_rows(g, g.base()))
        if plan["paths"]:
            rows.update(diff_rows(g, g.base(), "--", *plan["paths"]))
            paths.update(g.names(g.base(), "--", *plan["paths"]))
        for ainv, aplan in adds:
            if aplan is None:
                continue
            ga = Git(ainv["dir"], ainv["globals"])
            same = ga.toplevel() == g.toplevel() if g.toplevel() and ga.toplevel() else True
            specs = [":/"] if aplan["sweeping"] else aplan["paths"]
            if not same or not specs:
                continue
            rows.update(diff_rows(ga, ga.base(), "--", *specs))
            rows.update(untracked_rows(ga, specs, aplan["force"]))
            paths.update(ga.names(ga.base(), "--", *specs))
            paths.update(untracked_files(ga, specs, aplan["force"]))
    paths.update(p for p, _, _ in rows)
    return sorted(rows), sorted(paths)


#: programs that run a command given to them as a string
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "eval", "xargs", "ssh"}


#: `git push` options that take the next word as their value
PUSH_WITH_VALUE = {"-o", "--push-option", "--repo", "--receive-pack", "--exec", "--signed"}


def push_plans(command: str, cwd: str) -> list[dict]:
    """Each `git push` on the line, as {"git": Git, "remote": name or URL or None, "refs": [...]}:
    the local refs it sends (HEAD when it names none; --branches for --all). A push that only
    deletes, and a dry run, send nothing and are left out."""
    plans = []
    for inv in git_invocations(command, cwd):
        if inv["sub"] != "push":
            continue
        args, positional, refs, i = inv["args"], [], [], 0
        sends = True
        while i < len(args):
            a = args[i]
            if a in PUSH_WITH_VALUE:
                i += 1
            elif a in ("-d", "--delete", "-n", "--dry-run"):
                sends = False
            elif a in ("--all", "--branches", "--mirror"):
                refs.append("--branches")
            elif a == "--tags":
                refs.append("--tags")
            elif not a.startswith("-"):
                positional.append(a)
            i += 1
        if not sends:
            continue
        for spec in positional[1:]:
            src = spec.lstrip("+").split(":", 1)[0]
            if src:
                refs.append(src)
        plans.append({"git": Git(inv["dir"], inv["globals"]),
                      "remote": positional[0] if positional else None, "refs": refs or ["HEAD"]})
    return plans


def push_url(plan: dict) -> str:
    """The URL a push goes to: the remote it names (a URL, or a remote's name), else the current
    branch's upstream remote, else origin. Empty when git cannot say."""
    g, remote = plan["git"], plan["remote"]
    if remote and ("://" in remote or "@" in remote or remote.endswith(".git")):
        return remote
    if not remote:
        up = g.run("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        up = up.decode(errors="replace").strip() if up else ""
        remote = up.split("/", 1)[0] if "/" in up else "origin"
    out = g.run("remote", "get-url", "--push", remote)
    return out.decode(errors="replace").strip() if out else ""


def pushed(plan: dict) -> tuple[list[Row], list[str], list[str]]:
    """What a push would publish that no remote has yet: the lines its commits add, the file names
    they touch and their messages. The commits are those reachable from the refs it sends and
    from no remote-tracking ref, however they were made (in a script, by cherry-pick or am)."""
    g, refs = plan["git"], plan["refs"]
    new = [*refs, "--not", "--remotes"]
    log = g.run("log", "-p", "--no-color", "--no-ext-diff", "--no-textconv", "--text", "-U0",
                "--format=", "--src-prefix=a/", "--dst-prefix=b/", *new)
    names = g.run("log", "--name-only", "--format=", *new)
    messages = g.run("log", "--format=%B%x00", *new)
    return (added_lines(log) if log else [],
            sorted({n for n in names.decode(errors="replace").splitlines() if n}) if names else [],
            [m.strip() for m in messages.decode(errors="replace").split("\0") if m.strip()] if messages else [])


def hidden_commit(command: str) -> bool:
    """Does the line run a `git commit` its words do not show: it could not be read as words, git
    stands behind a wrapper program (timeout, sudo, nice, ...), or a shell runs it from a string."""
    cmds = simple_commands(command)
    if not cmds:
        m = GIT_PUBLISHING.search(command)
        return bool(m and m.group(1) == "commit")
    return any(_hides_commit(unwrap(words)) for words in cmds)


def hidden_commit_dirs(command: str, cwd: str, start: str | None = None) -> list[str]:
    """The folders the hidden commits of the line run in (see hidden_commit), each once: the folder
    a `cd` earlier on the line left the shell in. A shell given a string (`bash -c`, `sh -c`, `eval`)
    is read from that folder, so a `cd` inside the string counts too. A line or a string that cannot
    be read as words gives both the folder it runs in and `start` (the folder the whole line starts
    in, `cwd` by default), so a doubt is read in each place the commit may be."""
    start = start or cwd
    if not simple_commands(command):
        return list(dict.fromkeys([cwd, start])) if hidden_commit(command) else []
    dirs: list[str] = []
    for cmd, here in steps(command, cwd):
        words = cmd["words"]
        if not _hides_commit(words):
            continue
        inner = shell_string(words)
        if inner is None:
            dirs.append(here)
            continue
        found = [inv["dir"] for inv in git_invocations(inner, here) if inv["sub"] == "commit"]
        found += hidden_commit_dirs(inner, here, start)
        dirs += found or [here]
    return list(dict.fromkeys(dirs))


def shell_string(words: list[str]) -> str | None:
    """The command line a shell runs from a string (`bash -c '<line>'`, `sh -lc '<line>'`,
    `eval <words>`), or None when these words give it none."""
    prog = os.path.basename(words[0]) if words else ""
    if prog == "eval":
        return " ".join(words[1:])
    if prog in ("bash", "sh", "zsh", "dash", "ksh"):
        for i, w in enumerate(words[1:-1], 1):
            if w.startswith("-") and not w.startswith("--") and "c" in w[1:]:
                return words[i + 1]
    return None


#: the shells that run a script file they are given, and their options that take a value
_SCRIPT_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
_SHELL_WITH_VALUE = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}
_SHELL_SHEBANG = re.compile(rb"#!\s*\S*?(?:/env\s+(?:-\S+\s+)*)?(?:[^\s/]*/)*(?:bash|sh|zsh|dash|ksh)\b")


def script_file(words: list[str]) -> str | None:
    """The file a step runs as a shell script, as written: `bash FILE`, `source FILE`, `. FILE` or the file's own path.
    A path alone may be any program, so `shell_scripts` looks at its first line."""
    prog = os.path.basename(words[0]) if words else ""
    if prog in ("source", "."):
        return words[1] if len(words) > 1 else None
    if prog in _SCRIPT_SHELLS:
        i = 1
        while i < len(words) and words[i][:1] in ("-", "+") and words[i] not in ("-", "--"):
            if words[i][:1] == "-" and words[i][1:2] != "-" and ("c" in words[i][1:] or "s" in words[i][1:]):
                return None                          # a string, or the standard input
            i += 2 if words[i] in _SHELL_WITH_VALUE else 1
        i += words[i:i + 1] == ["--"]
        return words[i] if i < len(words) and words[i] != "-" else None
    return words[0] if words and "/" in words[0] else None


def shell_scripts(command: str, cwd: str, limit: int) -> list[dict]:
    """The shell script files the line starts, one level deep, each as {path, dir, text, unread}. `text` is what the
    shell will run, with the values the line hands it in front, and None with the reason in `unread` when the file
    cannot be read or holds more than `limit` bytes. A file the same line writes whole before it runs it is read from
    the line. The script's own arguments (`$1`) are not filled in, and a program that is no shell script is left out."""
    out: list[dict] = []
    written = None
    for cmd, here in steps(command, cwd):
        words = cmd["words"]
        if os.path.basename(words[0]) == "claude-ops" and words[1:2] == ["detach"] and "--" in words:
            words = unwrap(words[words.index("--") + 1:])          # the command that goes on by itself
        name = script_file(words)
        if not name:
            continue
        path = os.path.normpath(os.path.join(here, expand(name, cmd["names"])))
        if written is None:
            written = {}
            for f, text in writes(command, cwd, edits=False):
                written[f] = None if f in written else text       # written twice on the line: what stands in it is not known
        text, unread = written.get(path), None
        if text is None:
            raw = b""
            try:
                if os.path.exists(path) and not os.path.isfile(path):   # opening a named pipe waits for whoever writes to it
                    unread = "not a regular file"
                else:
                    with open(path, "rb") as f:
                        raw = f.read(limit + 1)
            except OSError as e:
                unread = type(e).__name__
            by_path = words[0] == name
            if by_path and (unread or not (_SHELL_SHEBANG.match(raw) or path.endswith((".sh", ".bash", ".zsh")))):
                continue                                           # another program, or one that is not there
            if len(raw) > limit:
                unread = f"over {limit} bytes"
            text = raw.decode(errors="replace")
        if unread is None:
            sourced = os.path.basename(words[0]) in ("source", ".")
            text = _with_names(text, cmd["names"] if sourced else cmd["env"])
        out.append({"path": path, "dir": here, "text": None if unread else text, "unread": unread})
    return out


_POSITION = re.compile(r"\$(?:\{([0-9])\}|([0-9]))")


def _quote_after(text: str, quote: str = "", before: str = "\n") -> str:
    """The quote that is open at the end of this text (`"`, `'` or none), or `#` inside a comment. `quote` was open at its
    start, and `before` is the character in front of it."""
    skip = False
    for c in text:
        if quote == "#":
            quote = "" if c == "\n" else "#"
        elif skip:
            skip = False
        elif c == "\\" and quote != "'":
            skip = True
        elif quote:
            quote = "" if c == quote else quote
        elif c in "'\"" or c == "#" and before in " \t\n;&|()":
            quote = c
        before = c
    return quote


def _with_bodies(line: str, bodies: list[str]) -> str:
    """A line for an inner shell in which the here-documents of its `cat`s stand as the shell gets them: outside quotes the
    body, which then runs, and inside double quotes, where it is a value, the whole here-document again."""
    done, quote, at = [], "", 0
    for n, body in enumerate(bodies):
        m = re.compile(r"\$\(\s*(?:command\s+)?(?:\S*/)?cat(?:\s+-)?\s+<<-?\s*" + re.escape(body) + r"\s*-?\s*\)").search(line, at)
        if m is None:
            continue
        # what stands between the bodies, whose own quotes do not count
        quote = _quote_after(line[at:m.start()], quote, line[at - 1] if at else "\n")
        end = f"INNER_{n}"
        while end in body:
            end += "_"
        done += [line[at:m.start()], f"$(cat <<'{end}'\n{body}" + ("" if body.endswith("\n") or not body else "\n") + f"{end}\n)"
                 if quote == '"' else body.rstrip("\n")]
        at = m.end()
    return "".join(done) + line[at:]


def _reads_its_input(words: list[str]) -> bool:
    """Whether this shell runs what it is given on its standard input. With `-n` it runs nothing."""
    at = 1
    while at < len(words):
        w = words[at]
        if w in STDIN_NAMES - {"-"}:
            return True
        if w[:1] not in "-+" or not w:
            return False
        flags = "" if w.startswith("--") else w[1:]
        if "n" in flags and w[0] == "-" or "c" in flags:
            return False
        if "s" in flags:
            return True
        at += 2 if w in _SHELL_WITH_VALUE else 1
    return at == len(words)                                       # else an option waits for its value


_VARIABLE_ALONE = re.compile(r"\$(?:(\w+)|\{(\w+)\})")


def inner_line(cmd: dict) -> str | None:
    """The line a shell this step starts runs (a string after `-c` or `eval`, or what it reads as its commands: a
    here-document, the text a pipe gives it, the output of `<(echo ...)`), or None. A step that is only a variable of the
    line, or the output of an `echo`, is the line that stands in it. The values the outer line knows stand in front as assignments, so that a file the inner line
    names by one of them is found, and the words after the string stand where it says `$1`."""
    words = cmd["words"]
    command = bool(words) and not cmd.get("compared")
    whole = _VARIABLE_ALONE.fullmatch(words[0]) if command else None
    if whole:
        name = whole.group(1) or whole.group(2)
        value = cmd["names"].get(name)
        # a line of a line that holds variables again is not followed, since values that name each other would never end
        return _with_names(" ".join([value, *map(shlex.quote, words[1:])]), {n: v for n, v in cmd["names"].items()
                                                                             if n != name and not ("$" in v and re.search(r"\s", v))}
                           ) if value and re.search(r"\s", value.strip()) else None
    if command and words[0] == "$":
        text = _printed(words[1:]) if words[1:] else None
        return _with_names(text, cmd["names"]) if text and text.strip() else None
    at, end = (len(words) - n for n in cmd.get("output_at") or (len(words), 0))
    if at > 0 and words[at:end] and (os.path.basename(words[0]) in {"source", "."} and at == 1 or (
            os.path.basename(words[0]) in _SCRIPT_SHELLS and _reads_its_input(words[:at]))):
        text = _printed(words[at:end])
        if text and text.strip():
            return _with_names(text, cmd["names"])
    inner = shell_string(words)
    if inner is not None and os.path.basename(words[0]) != "eval":
        after = words[words.index(inner) + 1:]
        inner = _with_bodies(inner, cmd.get("inside", []))
        inner = _POSITION.sub(lambda m: after[int(m.group(1) or m.group(2))]
                              if int(m.group(1) or m.group(2)) < len(after) else m.group(0), inner)
    elif inner is None and os.path.basename(words[0]) in _SCRIPT_SHELLS:
        if cmd["heredoc"] and (_reads_its_input(words) or all(w.startswith("-") for w in words[1:])):
            inner = _with_bodies(cmd["heredoc"], cmd.get("inside", []))
        elif not cmd["heredoc"] and cmd.get("fed") and _reads_its_input(words):
            inner = cmd["fed"]
    elif inner is not None:
        inner = _with_bodies(inner, cmd.get("inside", []))
    if not inner:
        return None
    return _with_names(inner, cmd["names"])


def _hides_commit(words: list[str]) -> bool:
    """Does this simple command, its wrappers already taken off, run a `git commit` its words do not
    show (git behind a program that runs it, or a shell given a string)?"""
    if not words:
        return False
    prog = os.path.basename(words[0])
    rest = words[1:]
    if prog != "git" and any(os.path.basename(w) == "git" for w in rest) and "commit" in rest:
        return True
    return prog in SHELLS and any(GIT_PUBLISHING.search(w) and "commit" in w for w in rest)


# --- what a command sends: messages, bodies, notes and request files ---------------------------------

#: `gh` options whose value is published text, and those that name a file holding it
GH_TEXT_FLAGS = {"--title", "-t", "--body", "-b", "--notes", "-n", "--message", "-m", "--subject"}
#: the `gh` subcommands that publish text; others (checkout, list, view) only read or act locally
GH_WRITES = {"pr": {"create", "edit", "comment", "review", "merge", "close", "reopen", "ready"},
             "issue": {"create", "edit", "comment", "close", "reopen", "develop", "transfer"},
             "release": {"create", "edit", "upload"},
             "repo": {"create", "edit"}}
#: `gh repo create|edit` options whose value is shown on the repository's page
GH_REPO_TEXT_FLAGS = {"--description", "-d", "--homepage", "-h"}
#: `$(cat FILE)` in a message: the file's text is the message
CAT_SUBST = re.compile(r"\$\(\s*cat\s+([^\s)]+)\s*\)")
#: `gh api` options whose value is a field sent to GitHub, and the one that names a request body file
GH_API_FIELDS = {"-f", "--raw-field", "-F", "--field"}
#: an option of `gh api`, and of the other gh commands that write, with its value joined to it
_API_JOINED = re.compile(r"(?:(?P<flag>-[FfXH]|--(?:input|field|raw-field|method)(?==))=?)(?P<value>.+)", re.S)
_GH_JOINED = re.compile(r"(?P<flag>-[Fbtn])=?(?P<value>.+)", re.S)
#: git commands whose message is published, read the way `git commit` reads it
MESSAGE_SUBCOMMANDS = ("commit", "tag", "merge", "notes")
GH_FILE_FLAGS = {"--body-file", "-F", "--notes-file"}
#: `git commit|tag` options that name a message file
GIT_FILE_FLAGS = {"-F", "--file"}
class Unread(str):
    """The path of a file a command sends whose text nobody can read before the command runs: it is not there yet, or
    cannot be opened, or the line does not show its name. It stands where a text's file stands, beside an empty text."""


def _read(path: str, written: dict | None = None) -> str:
    """A file's text: what an earlier command on the same line writes into it, else what it holds."""
    return _read_from(path, written)[0]


def _read_from(path: str, written: dict | None = None) -> tuple[str, str | None]:
    """(a file's text, the path when that text is what the file holds now, else None). The text is
    what an earlier command on the same line writes into it when the line shows it, else the file's. A file that cannot be
    read gives "" and its path as `Unread`. A pattern that fits one file is that file, as the shell reads it."""
    path = os.path.normpath(path)
    if written and path in written:
        return written[path], None
    if path == os.devnull:
        return "", None
    if not os.path.isfile(path):               # opening a named pipe or a terminal waits for whoever writes to it
        fits = glob.glob(path) if glob.has_magic(path) else []
        if len(fits) != 1 or not os.path.isfile(fits[0]):
            return "", Unread(path)
        path = fits[0]
    try:
        with open(path, errors="replace") as f:
            return f.read(READ_LIMIT), path
    except OSError:
        return "", Unread(path)


def _given(heredoc: str | None, stdin: list[str], here: str, written: dict | None,
           names: dict | None) -> tuple[str, str | None]:
    """What a command that reads its standard input is given, as `_read_from` gives a file: its here-document, with
    the files a `$(cat FILE)` in it stands for, else the text of the files a `<` or a pipe hands it, with the first
    of them that was read."""
    if heredoc is not None or not stdin:
        return _with_cat(heredoc or "", here, written, names), None
    # any word of the program in front of the pipe may stand in `stdin`, so one that is no file says nothing
    named = [os.path.join(here, expand(f, names)) for f in stdin]
    read = [_read_from(f, written) for n in named for f in (sorted(glob.glob(n))[:MAX_FILES] if glob.has_magic(n) else [n])]
    return "\n".join(text for text, _source in read), next((s for _t, s in read if s and not isinstance(s, Unread)), None)


def _message_texts(args: list[str], here: str, stdin: str | None = None,
                   written: dict | None = None, names: dict | None = None) -> list[str]:
    """The message texts of a `git commit`, `tag`, `merge` or `notes`: -m (also bundled, -am, and
    attached, -mtext), --message, --message=, --trailer, and -F/--file, which is a file (written
    earlier on the line, or on disk) or, as `-`, the here-document given on stdin."""
    return [text for text, _source in _message_sources(args, here, stdin, written, names=names)]


def _message_sources(args: list[str], here: str, stdin: str | None = None,
                     written: dict | None = None, files: list | None = None,
                     names: dict | None = None, stdin_files: list[str] = ()) -> list[tuple[str, str | None]]:
    """`_message_texts` with each text's file: the path when the text is what a file holds now. `names` are the
    variables the line set before this command, for a file it names through one (`-F $D/msg.txt`).
    `files`, when given, collects the pattern of each message file's name as it stands in the command."""
    def file_text(name: str) -> tuple[str, str | None]:
        if name in STDIN_NAMES:
            return _given(stdin, stdin_files, here, written, names)
        if files is not None:
            files.append(_word_pattern(name, r"--file(?:\s+|=)|-[A-Za-z]*F\s*"))
        return _read_from(os.path.join(here, expand(name, names)), written)

    out = []
    i = 0
    while i < len(args):
        a = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else None
        if a == "--":
            break
        if a in ("-m", "--message", "--trailer") and nxt is not None:
            out.append((nxt, None))
            i += 1
        elif a.startswith(("--message=", "--trailer=")):
            out.append((a.split("=", 1)[1], None))
        elif a in GIT_FILE_FLAGS and nxt is not None:
            out.append(file_text(nxt))
            i += 1
        elif a.startswith("--file="):
            out.append(file_text(a.split("=", 1)[1]))
        elif a.startswith("-") and not a.startswith("--") and len(a) > 2:
            # bundled short options, as git reads them: -am text, -mtext, -aF file
            for k, letter in enumerate(a[1:], 1):
                if letter in ("m", "F"):
                    if k == len(a) - 1:
                        value, i = nxt, i + 1
                    else:
                        value = a[k + 1:]
                    if value is not None:
                        out.append((value, None) if letter == "m" else file_text(value))
                    break
                if letter in "CctSu":           # an option whose value follows: no message here
                    break
        i += 1
    return out


def _with_cat(text: str, here: str, written: dict | None, names: dict | None = None) -> str:
    """A message with each `$(cat FILE)` followed by the file's text, which is what is sent."""
    return text + "".join("\n" + _read(os.path.join(here, expand(m.group(1), names)), written)
                          for m in CAT_SUBST.finditer(text))


#: a target whose repository the line names in a way nothing here can read, with that name after it
UNREAD_TARGET = "unread:"
#: GitHub's GraphQL address. Its path names no repository, and a change names what it changes by an id
GRAPHQL = "graphql"
#: what a GraphQL document says without asking for it: a text, a long text and a comment
_GRAPHQL_SAID = re.compile(r'"""(?:\\"""|.)*?"""|"(?:\\.|[^"\\\n])*"|#[^\n]*', re.S)
#: GraphQL reads a comma and a byte order mark as a space, so either may stand before the word
_GRAPHQL_CHANGE = re.compile("(?:^|[\\s,\ufeff}])mutation\\b(?=[\\s,\ufeff]*[\\w({@])")
#: the arguments of a GraphQL change whose text a person reads on GitHub. The others name a thing by its id, or a
#: repository by its owner and name, and what they hold is shown to nobody
_GRAPHQL_SHOWN = ("body", "title", "name", "description", "text", "shortDescription", "readme", "message", "headline",
                  "commitHeadline", "commitBody", "summary")
_GRAPHQL_ARGUMENT = re.compile(
    r'#[^\n]*|\b(\w+)[\s,]*:[\s,]*("""(?:\\"""|.)*?"""|"(?:\\.|[^"\\\n])*"|\$\w+)|"""(?:\\"""|.)*?"""|"(?:\\.|[^"\\\n])*"', re.S)
#: a repository a document only looks up, `repository(owner: "o", name: "r")`
_GRAPHQL_LOOKUP = re.compile(r'\brepository\s*\([^)]*\)')
#: what is left in a text when the shell fills in something nothing here can read
_LEFT_TO_THE_SHELL = re.compile(r"\$[A-Za-z_({]|`")
#: what `gh api` fills in with the repository of the folder it runs in
_THIS_REPO = "{owner}/{repo}"


def _as_the_shell_reads(name: str, names: dict | None) -> str:
    """`name` with the line's own variables and the environment's read. What is not known stays as it is written."""
    if ":-" in name or ":=" in name:
        name = _DEFAULTED.sub(lambda m: (names or {}).get(m.group(1)) or os.environ.get(m.group(1)) or m.group(2), name)
    return filled(name, names or {}, "")[0]


def _named_repo(name: str, names: dict | None) -> str:
    """The target for a repository as a command names it. A name with a variable or an output nobody can read here is
    `unread:`, never a repository of that spelling. `$R` is no repository, so a check that asks whether it is public
    would get no answer and let the text through."""
    said = _as_the_shell_reads(name, names)
    return UNREAD_TARGET + name if re.search(r"[$`]", said) else "slug:" + said


def _api_target(slug: str, here: str, env: dict | None = None) -> str:
    """The target of a `gh api` call from the repository `_gh_api_sources` read in its path."""
    if slug == _THIS_REPO:
        return "slug:" + env["GH_REPO"] if env and env.get("GH_REPO") else here
    return slug if slug.startswith(UNREAD_TARGET) else "slug:" + slug


def _graphql_document(text: str, names: dict | None) -> tuple[str | None, dict]:
    """(the document of a GraphQL request, the variables its body gives with it). `text` is the `query` field, or the
    whole body. The document is None when it cannot be read here (an empty file, a variable nobody set)."""
    text = _as_the_shell_reads(text, names) if re.match(r"\s*[$`]", text) else text
    given: dict = {}
    try:
        body = json.loads(text)
    except ValueError:
        body = None
    if isinstance(body, dict):
        text = str(body.get("query") or "")
        given = body["variables"] if isinstance(body.get("variables"), dict) else {}
    return (None if not text.strip() or re.match(r"\s*[$`]", text) else text), given


def _shown_inside(value, key: str = "") -> list[str]:
    """The texts a person reads in a variable that is a whole object (`{"title": ..., "body": ...}`)."""
    if isinstance(value, dict):
        return [t for k, v in value.items() for t in _shown_inside(v, k)]
    if isinstance(value, list):
        return [t for v in value for t in _shown_inside(v, key)]
    return [value] if isinstance(value, str) and key in _GRAPHQL_SHOWN else []


def _shown_by_graphql(documents: list[str], fields: list[tuple[str, tuple[str, str | None]]],
                      names: dict | None) -> list[tuple[str, str | None]] | None:
    """The texts that a GraphQL request puts where a person reads them, each with its file, or None for a request that
    only reads. `documents` are the texts of its `query` field, or the request's whole body, and `fields` its other
    fields. A document that cannot be read counts as a change that shows every field, because nobody can say that it
    does not."""
    shown: list[tuple[str, str | None]] = []
    changes = not documents
    for text in documents:
        document, given = _graphql_document(text, names)
        if document is None:
            changes = True
            shown += [t for _name, t in fields]
            continue
        if not _GRAPHQL_CHANGE.search(_GRAPHQL_SAID.sub(" ", document)):
            continue
        changes = True
        for m in _GRAPHQL_ARGUMENT.finditer(_GRAPHQL_LOOKUP.sub(" ", document)):
            name, value = m.group(1), m.group(2)
            if name not in _GRAPHQL_SHOWN:
                continue
            if not value.startswith("$"):
                shown.append((_as_the_shell_reads(value.strip('"'), names), None))
                continue
            shown += [t for field, t in fields if field == value[1:]]
            shown += [(t, None) for t in _shown_inside(given.get(value[1:]), name)]
        shown += [(t, None) for t in _shown_inside(given)]
        # `-f input[body]=...`, a field inside an object
        shown += [t for field, t in fields if "[" in field and field.rstrip("[]").rsplit("[", 1)[-1] in _GRAPHQL_SHOWN]
    if not documents:
        shown += [t for _name, t in fields]
    return list(dict.fromkeys(shown)) if changes else None


def _gh_api(words: list[str], here: str, written: dict, heredoc: str | None = None,
            names: dict | None = None) -> tuple[str | None, list[str]]:
    """The repository a `gh api` call writes to (from its `repos/OWNER/REPO/...` path) and the text
    it sends, or (None, []) for a read or a call with no repository in its path. A GraphQL change has no
    repository in its path either, and it can write to any, so it is `unread:graphql`, with only the texts that a
    person reads there. `--input -` sends the command's here-document."""
    slug, sources = _gh_api_sources(words, here, written, heredoc, names=names)
    return slug, [text for text, _source in sources]


def _gh_api_sources(words: list[str], here: str, written: dict,
                    heredoc: str | None = None, files: list | None = None,
                    names: dict | None = None,
                    stdin: list[str] = ()) -> tuple[str | None, list[tuple[str, str | None]]]:
    """`_gh_api` with each text's file: the path when the text is what a file holds now."""
    method, slug, texts, documents, fields = None, None, [], [], []
    i = 2
    while i < len(words):
        a = words[i]
        nxt = words[i + 1] if i + 1 < len(words) else None
        if a in ("-X", "--method") and nxt is not None:
            method, i = nxt.upper(), i + 1
        elif a.startswith("--method="):
            method = a.split("=", 1)[1].upper()
        elif a in GH_API_FIELDS and nxt is not None:
            value = nxt.split("=", 1)[1] if "=" in nxt else ""
            if files is not None and a in ("-F", "--field") and value.startswith("@"):
                files.append(_word_pattern(nxt.split("=", 1)[0] + "=@" + value[1:], re.escape(a) + (r"(?:\s+|=)" if a == "--field" else r"(?:\s+|=|)")))
            texts.append(_given(heredoc, stdin, here, written, names)
                         if a in ("-F", "--field") and value[:1] == "@" and value[1:] in STDIN_NAMES
                         else _read_from(os.path.join(here, expand(value[1:], names)), written)
                         if a in ("-F", "--field") and value.startswith("@") else (value, None))
            if nxt.startswith("query="):
                cat = CAT_SUBST.fullmatch(value.strip())
                documents.append(_read(os.path.join(here, expand(cat.group(1), names)), written) if cat else texts[-1][0])
            else:
                fields.append((nxt.split("=", 1)[0], (_as_the_shell_reads(texts[-1][0], names), texts[-1][1])
                               if texts[-1][1] is None else texts[-1]))
            i += 1
        elif a == "--input" and nxt is not None:
            if files is not None and nxt not in STDIN_NAMES:
                files.append(_word_pattern(nxt, r"--input(?:\s+|=)"))
            texts.append(_given(heredoc, stdin, here, written, names) if nxt in STDIN_NAMES else _read_from(os.path.join(here, expand(nxt, names)), written))
            documents.append(texts[-1][0])
            i += 1
        elif not a.startswith("-") and slug is None:
            said = _as_the_shell_reads(a, names)
            m = re.match(r"/?repos/([^/\s]+)/([^/?#\s]+)", said)
            if re.search(r"[$`]", m.group(0) if m else said) and re.match(r"/?repos/|[$`]", said):
                slug = UNREAD_TARGET + a
            elif m:
                slug = f"{m.group(1)}/{m.group(2)}"
                if slug == ":owner/:repo":         # gh's older way to say the same
                    slug = _THIS_REPO
            elif said.strip("/") == GRAPHQL:
                slug = UNREAD_TARGET + GRAPHQL
        i += 1
    if slug == UNREAD_TARGET + GRAPHQL:
        shown = _shown_by_graphql(documents, fields, names)
        # a document in a file nobody can read may say anything, so that file is named beside the fields
        return (None, []) if shown is None else (slug, list(dict.fromkeys([*shown, *(t for t in texts if isinstance(t[1], Unread))])))
    if slug is None or not texts or method == "GET":
        return None, []
    return slug, texts


def _gh_words(words: list[str]) -> tuple[list[str], str | None]:
    """A gh command's words with its `-R/--repo X` taken out wherever it stands (before, between or
    after the subcommand's words), and X. A value joined to its option is a word of its own (see `_values_apart`)."""
    repo, out, i = None, [], 0
    while i < len(words):
        w = words[i]
        if w in ("-R", "--repo") and i + 1 < len(words):
            repo, i = words[i + 1], i + 2
            continue
        if w.startswith("--repo="):
            repo = w.split("=", 1)[1]
        else:
            out.append(w)
        i += 1
    return _values_apart(out), repo


def _values_apart(words: list[str]) -> list[str]:
    """A gh command's words with a value that is joined to its option (`-Fbody.md`, `-F=body.md`, `--input=x.json`) as a
    word of its own, which is how gh reads both. A word that is itself an option's value stays as it is."""
    api = words[1:2] == ["api"]
    joined = _API_JOINED if api else _GH_JOINED
    takes = GH_API_FIELDS | {"--input", "-X", "--method", "-H", "--header"} if api else (
        GH_TEXT_FLAGS | GH_FILE_FLAGS) - {"-m"}               # `gh pr merge -m` takes no value
    out: list[str] = []
    value = False
    for w in words:
        m = None if value else joined.fullmatch(w)
        value = not value and w in takes
        out += [m.group("flag"), m.group("value")] if m else [w]
    return out


def _gh_target(words: list[str], here: str, env: dict | None = None, repo: str | None = None,
               names: dict | None = None) -> str:
    """The repository a gh command names: -R/--repo, GH_REPO in front of it, the OWNER/REPO a
    `gh repo` command takes (as `public:` when it creates a public one), else the folder it runs in.
    A name in a variable is read as `_named_repo` says."""
    for i, a in enumerate(words):
        if a in ("-R", "--repo") and i + 1 < len(words):
            return _named_repo(words[i + 1], names)
        if a.startswith("--repo="):
            return _named_repo(a.split("=", 1)[1], names)
    if words[1:2] == ["repo"]:
        named = next((w for w in words[3:] if not w.startswith("-") and ("/" in w or VARIABLE.search(w))), None)
        if named and words[2] == "create" and "--public" in words:
            return "public:" + named
        if named:
            return _named_repo(named, names)
    if repo:
        return _named_repo(repo, names)
    if env and env.get("GH_REPO"):
        return _named_repo(env["GH_REPO"], names)
    return here


def _gh_file(name: str, cmd: dict, here: str, written: dict, files: list | None = None,
             flag: str = "") -> tuple[str, str | None]:
    """A gh text file's text and source, as `_read_from` gives them; `-` is what the command is given."""
    if files is not None and name not in STDIN_NAMES:
        files.append(_word_pattern(name, re.escape(flag) + (r"(?:\s+|=)" if flag.startswith("--") else r"(?:\s+|=|)")))
    if name in STDIN_NAMES:
        return _given(cmd["heredoc"], cmd["stdin"], here, written, cmd["names"])
    return _read_from(os.path.join(here, expand(name, cmd.get("names"))), written)


#: `curl` options whose value is sent: as it stands, as it stands unless it starts with `@`, as a form's field
_CURL_TEXT = {"--data-raw", "--form-string"}
_CURL_DATA = {"-d", "--data", "--data-ascii", "--data-binary", "--data-urlencode", "--json"}
_CURL_FORM = {"-F", "--form"}
_CURL_FILE = {"-T", "--upload-file"}
_CURL_JOINED = re.compile(r"(-[dFT])(.+)", re.S)
_GITHUB_API = re.compile(r"https?://(?:api|uploads)\.github\.com/(?:repos/([^/\s]+)/([^/?#\s]+))?")


def _curl_sources(words: list[str], here: str, written: dict, heredoc: str | None, names: dict | None,
                  stdin: list[str] = ()) -> tuple[str | None, list[tuple[str, str | None]]]:
    """What a `curl` that calls GitHub's API sends it, as `_gh_api_sources` gives it: (the repository, the texts, each
    with its file). A curl to any other address, or one that sends nothing, gives (None, [])."""
    address = next((m for w in words[1:] for m in [_GITHUB_API.match(w)] if m), None)
    if not address:
        return None, []

    def held(name: str) -> tuple[str, str | None]:
        if name in STDIN_NAMES:
            return _given(heredoc, stdin, here, written, names)
        return _read_from(os.path.join(here, expand(name, names)), written)

    texts: list[tuple[str, str | None]] = []
    apart = [x for w in words[1:] for m in [_CURL_JOINED.fullmatch(w)] for x in (m.groups() if m else (w,))]
    for flag, value in zip(apart, apart[1:]):
        if flag in _CURL_TEXT:
            texts.append((value, None))
        elif flag in _CURL_FILE:
            texts.append(held(value))
        elif flag in _CURL_FORM:
            said = value.split("=", 1)[-1]
            texts.append(held(re.split(r";(?:type|filename|headers|encoder)=", said[1:])[0]) if said[:1] in ("@", "<") else (value, None))
        elif flag in _CURL_DATA:
            named = re.match(r"[\w.\[\]-]*@", value) if flag == "--data-urlencode" else re.match("@", value)
            texts.append(held(value[named.end():]) if named else (value, None))
    slug = f"{address.group(1)}/{address.group(2)}" if address.group(1) else UNREAD_TARGET + GRAPHQL
    return (slug, texts) if texts else (None, [])


def published(command: str, cwd: str) -> list[tuple[str, str, str]]:
    """(where, target, text) for every message a git or gh command on the line would publish.
    The target is a folder, `slug:owner/repo` when the command names its repository, or `unread:NAME` when it names it
    through a variable or an output that nothing here can read."""
    return [(where, target, text) for where, target, text, _source in published_from(command, cwd)]


def _word_pattern(name: str, before: str) -> str:
    """A regular expression for a file's name as one word of the command, with the option text that
    stands in front of it (`before`), so only the place that names the file matches: the same name
    typed as the text of a field does not."""
    q = r"""['"]?"""
    return r"(?<![^\s'\"])(?:" + before + r")" + q + re.escape(name) + q + r"(?![^\s'\";&|)])"


#: how many values of one variable are followed to the file each of them names
VALUES_MAX = 50


def _file_values(words: list[str], here: str, names: dict) -> list[str]:
    """What a loop over these words, or a command given them, may hand on as a file's name: each word, the files
    a pattern stands for, and the names inside a folder."""
    out: list[str] = []
    for w in words:
        w = expand(w, names)
        full = os.path.join(here, w)
        if any(c in w for c in "*?["):
            out += sorted(glob.iglob(full))[:VALUES_MAX]
        elif os.path.isdir(full):
            out += sorted(os.listdir(full))[:VALUES_MAX]
        elif os.path.isfile(full):
            out += [w, os.path.basename(w)]
    return list(dict.fromkeys(out))[:VALUES_MAX]


def _lines_of(files: list[str]) -> list[str]:
    """The first lines of these files, each of which a `read` puts into its variable."""
    return [line.strip() for f in files for line in _read(f).splitlines()[:VALUES_MAX]]


def _outputs(command: str) -> dict[str, str]:
    """{variable: the command inside `$(...)` the line gives it the output of}."""
    out = {}
    for m in re.finditer(r"(?:^|[\s;&|(])(\w+)=\"?(?=\$\()", command):
        inner = SUBSTITUTION.match(command, m.end())
        if inner:
            out[m.group(1)] = inner.group(1)
    return out


#: `<(...)`, a command whose output is read as a file, and the name that stands for it while the line is split
_READ_AS_A_FILE = re.compile(r"<" + SUBSTITUTION.pattern[2:])
_AS_A_FILE_MARK = re.compile(r"/dev/fd/__output_(\d+)__")


def _outputs_as_files(command: str) -> tuple[str, list[str]]:
    """The line with a file's name in place of each `<(...)`, and the commands that stood there."""
    inside: list[str] = []

    def set_aside(m: re.Match) -> str:
        inside.append(m.group(1))
        return f"/dev/fd/__output_{len(inside) - 1}__"

    return _READ_AS_A_FILE.sub(set_aside, command), inside


def _with_names(line: str, names: dict) -> str:
    """The line with the values the outer line knows in front as assignments, for the variables it uses."""
    used = {m.group(1) or m.group(2) for m in VARIABLE.finditer(line)} - {"PWD"}
    return "".join(f"{n}={shlex.quote(v)}; " for n, v in names.items() if n in used) + line


def _what_they_print(command: str, inside: list[str], cwd: str, written: dict) -> dict[str, str]:
    """{the name that stands for a `<(...)`: the text of the files its command prints}."""
    out = {}
    for cmd, here in steps(command, cwd) if inside else ():
        for m in _AS_A_FILE_MARK.finditer(" ".join([*cmd["words"], *cmd["reads"]])):
            line = _with_names(inside[int(m.group(1))], cmd["names"])
            out[m.group(0)] = "\n".join(_read_from(f, written)[0] for c, _h in steps(line, here)
                                        if c["after"] != "|" for f in c["prints"])
    return out


def _sent_by_name(command: str, cwd: str) -> set[str]:
    """The variables that stand where the line names a file it sends (`-F $f`, `--input $f`, `-F body=@$f`). Only
    their values can name a file whose text goes out as `published_from` reads it."""
    found: set[str] = set()
    for cmd, here in steps(command, cwd):
        if _sends(cmd["words"]):
            files = [w for before, w in zip(cmd["words"], cmd["words"][1:])
                     if _NAMES_A_FILE.match(w) or _TAKES_A_FILE.match(w) or _TAKES_A_FILE.fullmatch(before)]
            found |= {m.group(1) or m.group(2) for w in [*files, *cmd["stdin"]] for m in VARIABLE.finditer(w)}
        inner = inner_line(cmd)
        if inner:
            found |= _sent_by_name(inner, here)
    return found


def _with_each_value(command: str, cwd: str) -> list[str]:
    """The line once for each value a variable of it may take that a loop, a command's output or `read` gives it,
    with that value written in its place, where the variable names a file that is sent. A value the line does not
    show (`mktemp`, a download) gives none."""
    if not re.search(r"\bfor\s|=\"?\$\(|\bread\s", command):
        return []
    sent = _sent_by_name(command, cwd)
    if not sent:
        return []
    values: dict[str, list[str]] = {}
    outputs = {name: inner for name, inner in _outputs(command).items() if name in sent}
    before: list[str] = []                     # the words of the steps piped into this one
    reading: list[str] = []                    # the variables a loop reads, until its `done < FILE` names the file
    line, inside = _outputs_as_files(command)
    for cmd, here in steps(line, cwd):
        words = cmd["words"]
        prog = os.path.basename(words[0])
        before = before if cmd["piped"] else []
        if prog == "for" and words[2:3] == ["in"] and words[1] in sent:
            values.setdefault(words[1], []).extend([*words[3:], *_file_values(words[3:], here, cmd["names"])])
        elif prog == "read" and len(words) > 1 and words[-1] in sent:
            given = [*before, *(cmd["heredoc"] or "").split(), *_lines_of(cmd["stdin"])]
            values.setdefault(words[-1], []).extend(_file_values(given, here, cmd["names"]))
            reading.append(words[-1])
        elif prog == "done" and reading and (cmd["reads"] or cmd["heredoc"]):
            marks = [int(n) for r in cmd["reads"] for n in _AS_A_FILE_MARK.findall(r)]
            given = [w for n in marks for c, _h in steps(_with_names(inside[n], cmd["names"]), here) for w in c["words"][1:]]
            given += [*(cmd["heredoc"] or "").split(), *_lines_of([os.path.join(here, expand(r, cmd["names"])) for r in cmd["reads"]])]
            for name in reading:
                values[name].extend(_file_values(given, here, cmd["names"]))
        before = [*before, *words[1:]]
        for name, inner in outputs.items():
            if name not in values:
                values[name] = [v for c, h in steps(inner, here)
                                for v in _file_values(c["words"][1:], h, {**cmd["names"], **c["names"]})]
    out = []
    for name, given in values.items():
        used = re.compile(r"\$(?:\{%s\}|%s\b)" % (name, name))
        out += [used.sub(lambda _m, v=v: v, command) for v in dict.fromkeys(given)]
    return out[:VALUES_MAX]


#: the head of a shell function, up to its opening brace
_FUNCTION_HEAD = re.compile(r"(?:^|(?<=[;&|(\n]))[ \t]*(?:function[ \t]+)?([A-Za-z_][\w-]*)[ \t]*\(\)\s*\{", re.M)


def _function_calls(command: str, cwd: str) -> list[str]:
    """The body of each function the line defines, once for each call of it, with the words of the call where the body
    says `$1` or `${2}`. The values that the line knows at the call stand in front as assignments."""
    bodies: dict[str, str] = {}
    for m in _FUNCTION_HEAD.finditer(command):
        depth, end = 1, m.end()
        while end < len(command) and depth:
            depth += {"{": 1, "}": -1}.get(command[end], 0)
            end += 1
        if not depth:
            bodies[m.group(1)] = command[m.end():end - 1]
    if not bodies:
        return []
    out = []
    for cmd, here in steps(command, cwd):
        words = cmd["words"]
        body = bodies.get(words[0])
        if body is None or words[1:2] == ["("]:
            continue
        said = re.sub(r"\$(?:\{([1-9])\}|([1-9]))", lambda m, words=words: re.sub(r'([\\"`])', r"\\\1", words[n])
                      if (n := int(m.group(1) or m.group(2))) < len(words) else m.group(0), body)
        out.append(f"cd {shlex.quote(here)}; " + _with_names(said, cmd["names"]))
    return list(dict.fromkeys(out))[:VALUES_MAX]


def published_from(command: str, cwd: str, files: list | None = None,
                   inside: bool = True) -> list[tuple[str, str, str, str | None]]:
    """`_published_as_written`, the texts of the files the line sends by a name that only a loop, a command's
    output or `read` gives (see `_with_each_value`) or a call gives a function of the line, and, unless `inside` is
    false, what a shell the line starts with a line of its own sends (see `inner_line`)."""
    found = _published_as_written(command, cwd, files)
    if inside:
        found += _published_inside(command, cwd)
    for line in _with_each_value(command, cwd):
        more = _published_as_written(line, cwd) + (_published_inside(line, cwd) if inside else [])
        found += [t for t in more if t[3] and t not in found]
    calls = _function_calls(command, cwd)
    before = dict(writes(command, cwd, edits=False)) if calls else {}
    found += [t for line in calls for t in _published_as_written(line, cwd, before=before) if t not in found]
    return found


def _sent_by_value(command: str, cwd: str) -> list[str]:
    """The files the line, or a shell it starts with a line of its own, sends once a variable has one of its values."""
    out = [t[3] for line in _with_each_value(command, cwd)
           for t in [*_published_as_written(line, cwd), *_published_inside(line, cwd)] if t[3]]
    return out + [f for cmd, here in steps(command, cwd) for inner in [inner_line(cmd)] if inner for f in _sent_by_value(inner, here)]


#: what code uses to get a text that the line does not show: it lists a folder, runs a program or asks somewhere else
_CODE_GETS_MORE = {"subprocess", "system", "popen", "Popen", "exec", "eval", "listdir", "scandir", "iterdir", "glob", "rglob", "walk",
                   "stdin", "input", "urllib", "requests", "socket", "http", "sqlite3", "psycopg", "child_process", "readdir",
                   "readdirSync", "fetch", "importlib", "__import__", "runpy"}


def _code_names(code: str) -> set[str]:
    """The names a piece of code uses, without the words of its texts."""
    try:
        tree = _code_tree(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return set(re.findall(r"\w+", QUOTED_LITERAL.sub(" ", code)))
    found: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name):
            found.add(n.id)
        elif isinstance(n, ast.Attribute):
            found.add(n.attr)
        elif isinstance(n, ast.Import):
            found |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            found |= {(n.module or "").split(".")[0], *(a.name for a in n.names)}
    return found


#: modules that give code no text from elsewhere but the files and variables it names
_CODE_PLAIN_MODULES = {"re", "json", "sys", "os", "io", "pathlib", "textwrap", "string", "datetime", "time", "math", "collections",
                       "itertools", "functools", "html", "difflib", "shutil", "typing", "copy", "fs", "path"}


def _code_reads_unnamed(code: str) -> bool:
    """Whether code imports a module that is not known to be plain, or opens a path it puts together from values."""
    try:
        tree = _code_tree(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return bool(set(re.findall(r"(?:require\(|from\s+|import\s+)['\"](?:node:)?([\w./@-]+)", code)) - _CODE_PLAIN_MODULES)
    given = [x.id for x in ast.walk(tree) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)]
    fixed = {n.targets[0].id for n in ast.walk(tree) if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
             and isinstance(n.value, ast.Constant) and given.count(n.targets[0].id) == 1}
    for n in ast.walk(tree):
        modules = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or "."] if isinstance(n, ast.ImportFrom) else []
        if any(m.split(".")[0] not in _CODE_PLAIN_MODULES for m in modules):
            return True
        if isinstance(n, ast.Call) and n.args and (getattr(n.func, "id", "") or getattr(n.func, "attr", "")) in ("open", "Path"):
            # a folder that one plain assignment names is known: f"{S}/notes.md" after S = "/a/folder"
            if any(isinstance(x, (ast.FormattedValue, ast.Mod, ast.Call)) and getattr(getattr(x, "func", None), "attr", "") != "expanduser"
                   and not (isinstance(x, ast.FormattedValue) and getattr(x.value, "id", "") in fixed) for x in ast.walk(n.args[0])):
                return True
    return False


def _read_by_code(code: str, here: str, names: dict, words: list[str], written: dict) -> list[str] | None:
    """The code itself and the texts of the files and the variables of the environment that it names (or is given as
    `words`), which is all it can write, or None when it can get more or names a file that cannot be read."""
    if _code_names(code) & _CODE_GETS_MORE or _code_reads_unnamed(code):
        return None
    said = [x for x in dict.fromkeys([*script_literals(code), *words]) if x and "\n" not in x and len(x) < 400]
    given = [os.environ[x] for x in said if x in os.environ]
    folders = [f for f in dict.fromkeys([*names.values(), *given, *said])
               if f.startswith(("/", "~")) and os.path.isdir(os.path.expanduser(f))]
    if len(said) > 200 or len(folders) > 9:
        return None
    paths = dict.fromkeys(os.path.normpath(os.path.join(here, os.path.expanduser(p)))
                          for x in said for p in [x, *(f"{f}/{x}" for f in folders)])
    texts = []
    for p in paths:
        text, source = _read_from(p, written)
        if source and not isinstance(source, Unread) or text:
            texts.append(text)
        elif os.path.isfile(p):
            return None                                 # it is there, and it could not be read
    if not texts and re.search(r"\bread(?:_text|FileSync|File|lines?)?\s*\(", code):
        return None                                     # it reads a file, and none that it names is there
    return [code, *words, *given, *texts]


def _made_from(command: str, cwd: str) -> list[tuple[str, str, list[str] | None]]:
    """(file, code, texts) for what the line shows of the files it makes: a file a step writes and the texts it is made
    from, or None for texts nobody can see, and with "" for the file the code of a program, which may write any file it names."""
    written = dict(writes(command, cwd, edits=False))
    out: list[tuple[str, str, list[str] | None]] = []
    for cmd, here in steps(command, cwd):
        words, names = unwrap(cmd["words"]), cmd["names"]
        if not words:
            continue
        prog = os.path.basename(words[0])
        texts: list[str] | None = None
        if SCRIPT_PROGRAM.match(prog):
            codes = [cmd["heredoc"]] if cmd["heredoc"] else [words[i + 1] for i, w in enumerate(words[:-1]) if w in SCRIPT_FLAGS]
            script = next((w for w in words[1:] if not w.startswith("-")), None)
            if not codes and script:
                codes = [_read(os.path.join(here, expand(script, names)), written)]
            for code in filter(None, codes):
                texts = _read_by_code(code, here, names, [expand(w, names) for w in words[1:] if w != code], written)
                out.append(("", code, texts))
        elif prog == "gh" and words[1:2] and words[1] in ("pr", "issue", "release", "api") and not _sends(words):
            texts = []                                  # what it reads stands on GitHub already
        else:
            read = [_read_from(os.path.join(here, expand(f, names)), written) for f in [*cmd["prints"], *cmd["stdin"]]]
            texts = [text for text, source in read if source and not isinstance(source, Unread) or text] or None
        out += [(os.path.normpath(os.path.join(here, expand(target, names))), "", texts) for target in cmd["writes"]
                if os.path.normpath(os.path.join(here, expand(target, names))) not in written]
    # code that names a file of which nobody can say what another step puts in it cannot be judged either
    unknown = {os.path.basename(target) for target, _code, texts in out if target and texts is None}
    return [(target, code, None if code and any(u in code for u in unknown) else texts) for target, code, texts in out]


def unread_files(command: str, cwd: str, found: list[tuple[str, str, str, str | None]]) -> list[tuple[str, list[str] | None]]:
    """(name, texts) for each file a gh or curl call on the line sends and nobody can read yet. `found` is what
    `published_from` gave for the line. The texts are those the file is made from, when the line shows all of them: a
    program that only prints what its files hold (`sed`, `cat`, `grep`), code that stands on the line or in a script,
    or a call that reads GitHub. Else they are None. A git message is left out, because a commit is read again when it
    is pushed, and so is a variable whose value led to a file that was read."""
    def unread(given: list[tuple[str, str, str, str | None]]) -> list[str]:
        return list(dict.fromkeys(s for where, _t, _x, s in given if isinstance(s, Unread) and not where.endswith(" message")))

    names = unread(found)
    if not names:
        return []
    values = _sent_by_value(command, cwd)
    followed = any(not isinstance(s, Unread) for s in values) or any(
        not unread(_published_as_written(line, cwd)) for line in _with_each_value(command, cwd))
    called = bool(_function_calls(command, cwd))
    made = _made_from(command, cwd)
    out: list[tuple[str, list[str] | None]] = []
    for s in names:
        if followed and (s in values or "$" in s) or called and re.search(r"\$\{?[1-9]", s):
            continue
        base = os.path.basename(s)
        makers = [texts for target, code, texts in made if target == s or code and base in code]
        out.append((base, None if not makers or None in makers else [x for texts in makers for x in texts or ()]))
    return out


def _published_inside(command: str, cwd: str) -> list[tuple[str, str, str, str | None]]:
    """What the shells this line starts with a line of their own send."""
    return [t for cmd, here in steps(command, cwd) for inner in [inner_line(cmd)] if inner
            for t in published_from(inner, here)]


def _published_as_written(command: str, cwd: str, files: list | None = None, before: dict | None = None) -> list[tuple[str, str, str, str | None]]:
    """`published` with each text's file: the path when the text is what a file the command names
    holds now (a body, notes, message or input file), else None (the text is in the command, or is
    what an earlier command on the line writes into the file). A file nobody can read yet is
    an `Unread` path beside "". `files`, when given, collects a
    pattern for each place the command names a file it sends (see `sent_file_words`)."""
    command, inside = _outputs_as_files(command)
    # `before` is what the line around this one wrote. A whole file, not an edit's new text
    written = {**(before or {}), **dict(writes(command, cwd, edits=False))}
    written.update(_what_they_print(command, inside, cwd, written))
    found: list[tuple[str, str, str, str | None]] = []
    for inv in git_invocations(command, cwd):
        if inv["sub"] in MESSAGE_SUBCOMMANDS:
            for text, source in _message_sources(inv["args"], inv["dir"], inv.get("stdin"), written, files, inv["names"],
                                                 inv["stdin_files"]):
                found.append((f"the {inv['sub']} message", inv["dir"], _with_cat(text, inv["dir"], written, inv["names"]), source))
    for cmd, here in steps(command, cwd):
        if os.path.basename(cmd["words"][0]) == "curl":
            slug, sources = _curl_sources(cmd["words"], here, written, cmd.get("heredoc"), cmd.get("names"), cmd["stdin"])
            found += [("the call to GitHub", _api_target(slug, here, cmd.get("env")), t, s) for t, s in sources] if slug else []
            continue
        words, repo = _gh_words(cmd["words"])
        if os.path.basename(words[0]) != "gh" or len(words) < 2:
            continue
        if words[1] == "api":
            slug, sources = _gh_api_sources(words, here, written, cmd.get("heredoc"), files, cmd.get("names"),
                                            cmd["stdin"])
            found += [("the gh api call", _api_target(slug, here, cmd.get("env")), t, s) for t, s in sources] if slug else []
            continue
        if len(words) < 3 or words[2] not in GH_WRITES.get(words[1], ()):
            continue
        target = _gh_target(words, here, cmd.get("env"), repo, cmd.get("names"))
        where = f"the gh {words[1]} text"
        flags = GH_REPO_TEXT_FLAGS if words[1] == "repo" else GH_TEXT_FLAGS
        for i, a in enumerate(words):
            nxt = words[i + 1] if i + 1 < len(words) else None
            if a in flags and nxt is not None:
                found.append((where, target, nxt, None))
            elif a in GH_FILE_FLAGS and nxt is not None:
                found.append((where, target, *_gh_file(nxt, cmd, here, written, files, a)))
            elif "=" in a and a.split("=", 1)[0] in flags:
                found.append((where, target, a.split("=", 1)[1], None))
            elif "=" in a and a.split("=", 1)[0] in GH_FILE_FLAGS:
                found.append((where, target, *_gh_file(a.split("=", 1)[1], cmd, here, written, files,
                                                       a.split("=", 1)[0])))
    # a text that is typed says `<(...)` as it was typed
    return [(w, t, _AS_A_FILE_MARK.sub(lambda m: f"<({inside[int(m.group(1))]})", text), source)
            for w, t, text, source in found] if inside else found


def publish_targets(command: str, cwd: str) -> list[str]:
    """Every repository the line publishes text to (a folder, `slug:owner/repo`, or `unread:NAME`): git commands
    that record a message, gh commands that write, and the folder a commit runs in when it hides
    behind a shell given a string (the folder a `cd` earlier on the line left the shell in). A GraphQL change is one
    only while a text of it cannot be read from the line, since only then does the line say more than that text."""
    targets = [inv["dir"] for inv in git_invocations(command, cwd) if inv["sub"] in MESSAGE_SUBCOMMANDS]
    for cmd, here in steps(command, cwd):
        words, repo = _gh_words(cmd["words"])
        if os.path.basename(words[0]) != "gh" or len(words) < 2:
            continue
        if words[1] == "api":
            # a GraphQL call says only in its text whether it changes something, so that text is read here too
            given = dict(writes(command, cwd, edits=False)) if any(w.strip("/") == GRAPHQL for w in words[2:]) else {}
            slug, said = _gh_api_sources(words, here, given, cmd.get("heredoc"), names=cmd.get("names"), stdin=cmd["stdin"])
            if slug == UNREAD_TARGET + GRAPHQL and not any(_LEFT_TO_THE_SHELL.search(t) for t, source in said if not source):
                continue        # `published_from` reads all that a person sees of it, and the rest are ids
            if slug:
                targets.append(_api_target(slug, here, cmd.get("env")))
        elif len(words) >= 3 and words[2] in GH_WRITES.get(words[1], ()):
            targets.append(_gh_target(words, here, cmd.get("env"), repo, cmd.get("names")))
    targets += hidden_commit_dirs(command, cwd)
    return list(dict.fromkeys(targets))


def sent_file_words(command: str, cwd: str) -> list[re.Pattern]:
    """Where `command` names a file whose contents it sends (`-F key=@file`, `--body-file`,
    `--notes-file`, `--input`, `-F file` of a git message), as patterns that match that option and
    the file's name together. A whole-command check leaves these out, because the file's own text
    is read and checked on its own, and the name only says where it is kept. The same name typed
    as the text of a field (`-f body=NAME`, or `-f body=@NAME`) is not matched, since that text is sent as it stands."""
    found: list[str] = []
    _published_as_written(command, cwd, found)   # the places are those of the line as it stands
    return [re.compile(p) for p in found]


def without_sent_files(command: str, cwd: str) -> str:
    """The command with each place that names a file it sends taken out."""
    for p in sent_file_words(command, cwd):
        command = p.sub(" ", command)
    return command


# --- which part of a line can reach what is published ---------------------------------------------

#: a gh command that may publish text, seen in a text that is not read as words
GH_PUBLISHING_NAMES = ("pr", "issue", "release", "api")
#: with the options that may stand in front (`gh -R owner/name pr comment`)
GH_PUBLISHING = re.compile(r"\bgh\s+(?:(?:-R|--repo|--hostname)[=\s]*\S+\s+)*(" + "|".join(GH_PUBLISHING_NAMES) + r")\b")
#: `gh` where it stands as a word, whatever follows it
_GH_WORD = re.compile(r"(?<![\w.-])gh(?![\w.-])")
#: the gh commands whose view, list and status only read. Any other one is not known here, an extension among them
_GH_KNOWN = {"pr", "issue", "release", "run", "workflow", "repo", "gist", "label", "auth"}
#: programs that only read or print, so what their words name stays on this machine unless a pipe, a file, a
#: variable or a `$(...)` carries it on. Every program that can run another one is left out (awk and find are
#: read closer below)
READERS = {"cat", "echo", "printf", "grep", "egrep", "fgrep", "rg", "sed", "awk", "jq", "head", "tail", "wc", "sort",
           "uniq", "cut", "tr", "ls", "diff", "cmp", "test", "[", "find", "stat", "file", "du", "df", "ps", "pgrep",
           "lsof", "date", "sleep", "basename", "dirname", "realpath", "readlink", "shasum", "md5", "uptime", "seq",
           "pwd", "true", "false", ":", "wait", "exit", "break", "continue", "done", "fi"}
#: what makes one of them run a program, or write a file or a variable its redirections do not show
_NOT_ONLY_READING = {
    "rg": re.compile(r"(?:^| )--(?:pre|hostname-bin)"),
    "sort": re.compile(r"(?:^| )(?:-\w*o|--o|--co)"),
    # its second file is written. A lone - is a file word too, and after -- every word is one
    "uniq": re.compile(r" (?:-(?= )|[^-\s]\S*)(?: .*)? (?:-(?= |$)|[^-\s]\S*)| --(?: |$)"),
    "file": re.compile(r"(?:^| )(?:-\w*C|--c)"),
    "date": re.compile(r"(?:^| )(?:-\w*s|--s)"),
    "find": re.compile(r"(?:^| )-(?:exec|ok|delete|fprint|fls)"),
    "printf": re.compile(r"^printf -v"),
}
#: what an awk program does beside printing: it runs a command, opens a file, or loads another program
_AWK_DOES_MORE = re.compile(r"system|getline|[|>@]")
#: git options that run a program or write a file. git takes any unambiguous start of a long one
_GIT_DOES_MORE = ("--upload-pack", "--exec", "--config-env", "--output", "--ext-diff", "--exec-path")
#: programs that change files by name. Their words are read, since a name may be committed or uploaded
FILE_PROGRAMS = {"tee", "cp", "mv", "rm", "mkdir", "rmdir", "touch", "chmod", "ln", "[["}
#: git subcommands that only read, and those that send or record names and refs, whose words are read
GIT_READS = {"status", "log", "show", "diff", "rev-parse", "rev-list", "ls-files", "ls-tree", "ls-remote", "blame",
             "cat-file", "merge-base", "describe", "shortlog", "fetch", "check-ignore", "for-each-ref"}
GIT_NAMES = {"add", "push", "pull", "checkout", "switch", "branch", "merge", "restore", "reset", "rm", "mv", "worktree",
             "cherry-pick"}
#: `gh` commands that only read
GH_READS = {"view", "list", "status", "checks", "diff", "watch"}
#: looked for only where a name starts, since from every letter of a long word the search takes its length squared
_FUNCTION = re.compile(r"(?<![\w.:-])[\w.:-]+[ \t]*\([ \t]*\)")
#: a file descriptor other than the three standard ones, which this parser does not follow
_OTHER_FD = re.compile(r"(?<![\w.])[3-9][<>]|[<>]&[ \t]*[3-9]|<>")
_ARITHMETIC = re.compile(r"\$\(\([^()]*\)\)")
#: the words that make a gh or git command send what stands on its standard input
_FROM_STDIN = re.compile(r"(?:--(?:body-file|notes-file|file|input)=|(?:body|[\w\[\]]+)=@|-[A-Za-z]*F)?-")


def _sends(words: list[str]) -> str | None:
    """"git" or "gh" when this simple command publishes text it is given, else None. A gh command that
    only reads (`gh pr view`, `gh api` with no field, body or method) publishes nothing."""
    prog = os.path.basename(words[0])
    if prog == "git":
        inv = parse_git(words[1:], os.sep)
        return "git" if inv and inv["sub"] in ("commit", "tag", "notes") else None
    words = _gh_words(words)[0]
    if prog != "gh" or len(words) < 3:
        return None
    if words[1] != "api":
        return "gh" if words[2] in GH_WRITES.get(words[1], ()) else None
    gives = any(w in GH_API_FIELDS or w.startswith(("-f", "-F", "--field=", "--raw-field=", "--input")) for w in words)
    method = next((w.split("=", 1)[1] for w in words if w.startswith("--method=")), None) or next(
        (b for a, b in zip(words, words[1:]) if a in ("-X", "--method")), None) or next(
        (w[2:] for w in words if w.startswith("-X") and len(w) > 2), None)
    return "gh" if gives or (method or "GET").upper() != "GET" else None


def gh_only_reads(command: str, cwd: str) -> bool:
    """Whether every `gh` that stands as a word anywhere in the text of `command` is a command of the line itself that is
    known to read (`gh pr checks`, `gh run view`, `gh api` with no field). One that stands in a quoted script, a
    here-document or a file the line writes is no command `steps` gives, so the two counts differ and the answer is no."""
    seen = 0
    for cmd, _here in steps(command, cwd):
        words = cmd["words"]
        if os.path.basename(words[0]) == "gh":
            what = _gh_words(words)[0]
            if _sends(words) or not (what[1:2] == ["api"] or what[1:2] and what[1] in _GH_KNOWN and what[2:3] and what[2] in GH_READS):
                return False
            seen += 1
    return seen == len(_GH_WORD.findall(command))


def _fed(feeders: list[tuple[dict, str]]) -> list[tuple[str, bool]]:
    """What the commands in front of a pipe may hand on: their words, and the text of each file they name."""
    out = []
    for cmd, here in feeders:
        out.append((filled(_own(cmd), cmd["names"], here)[0], False))
        for w in [*cmd["words"][1:], *cmd["reads"]]:
            path = os.path.join(here, expand(w, cmd["names"]))
            if os.path.isfile(path):
                out.append((_read(path), True))
    return out


def _own(cmd: dict) -> str:
    return " ".join([*cmd["words"], cmd["heredoc"] or ""])


def _awk_only_prints(args: list[str]) -> bool:
    """Whether an awk command only prints: its program is on the line and runs, opens and loads nothing. Any
    option but `-F` and `-v` may name a program in a file, so it is not one."""
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "--":
        if args[i][1:2] not in ("F", "v"):
            return False
        i += 1 if len(args[i]) > 2 else 2
    i += args[i:i + 1] == ["--"]
    return i < len(args) and not _AWK_DOES_MORE.search(args[i])


def _sed_only_prints(args: list[str]) -> bool:
    """Whether a sed command only prints: every script is on the line, and each command in it is a substitution
    with plain flags or one that takes no argument. `w`, `W` and `e` write a file or run a command, and `-f` names
    a script this cannot see."""
    scripts, plain, i = [], [], 0
    while i < len(args):
        a = args[i]
        if a in ("-e", "--expression"):
            scripts, i = scripts + args[i + 1:i + 2], i + 1
        elif a.startswith("-") and a != "-":
            if not re.fullmatch(r"-[nErsuz]+|--(?:quiet|silent|regexp-extended|null-data|separate|posix)", a):
                return False
        else:
            plain.append(a)
        i += 1
    return all(_sed_script_only_prints(s) for s in scripts or plain[:1])


def _sed_script_only_prints(script: str) -> bool:
    i, n = 0, len(script)
    while i < n:
        c = script[i]
        if c in " \t\n;{}!,$~+" or c.isdigit() or c in SED_BARE:
            i += 1                             # separators, line addresses and commands with no argument
        elif c in "/\\sy":                    # an address, /re/ or \cREc, a substitution, or y
            delim = c if c == "/" else script[i + 1:i + 2]
            end: int | None = i + (0 if c == "/" else 1)
            if not delim or c != "/" and delim in "\\\n":
                return False
            for _part in range(2 if c in "sy" else 1):
                end = None if end is None else _closing(script, end + 1, delim, delim)
            if end is None:
                return False
            i = end + 1
            while i < n and script[i] in ("gpiImM0123456789" if c == "s" else "" if c == "y" else "IM"):
                i += 1
        else:
            return False
    return True


def _only_reads(words: list[str]) -> bool:
    """Whether this simple command only reads: a reader, or a git or gh command that changes and sends nothing."""
    prog, line = os.path.basename(words[0]), " ".join(words)
    if prog == "git":
        inv = parse_git(words[1:], os.sep)
        if not inv or inv["sub"] not in GIT_READS:
            return False
        options = [w.split("=", 1)[0] for w in words if w.startswith("-")]
        # a setting given on the line can name a program (an alias, a pager), and so can these options. `-u` is
        # ls-remote's short form of --upload-pack, and an ext:: address is a command
        return "-c" not in words[1:words.index(inv["sub"])] and "ext::" not in line and not any(
            len(o) > 3 and o.startswith("--") and (o.startswith(m) or m.startswith(o)) for o in options for m in _GIT_DOES_MORE
        ) and not (inv["sub"] == "ls-remote" and any(re.match(r"-[a-z]*u", o) for o in options))
    if prog == "gh":
        words = _gh_words(words)[0]
        return words[1:2] == ["api"] and not _sends(words) or words[2:3] and words[2] in GH_READS
    if prog == "awk":
        return _awk_only_prints(words[1:])
    if prog == "sed":
        return _sed_only_prints(words[1:])
    unlike = _NOT_ONLY_READING.get(prog)
    return prog in READERS and not (unlike and unlike.search(line)) and in_place(words) is None


def only_reads(command: str, cwd: str) -> bool:
    """Whether every step of this line only reads and writes no file. A line that this cannot follow does not."""
    if not command.strip():
        return True
    if not simple_commands(command) or "$(" in command or "`" in command or "<(" in command or ">(" in command \
            or _FUNCTION.search(without_heredoc_bodies(command)) or _OTHER_FD.search(command):
        return False
    return all(_only_reads(cmd["words"]) and all(t in NOT_FILES for t in cmd["writes"]) for cmd, _here in steps(command, cwd))


def _substituted(command: str, cwd: str) -> list[tuple[str, bool]] | None:
    """The parts of each `$(...)` the shell runs inside a word or a here-document, read as lines of their own, or
    None when one of them cannot be read. An unquoted one is a step like any other, so `steps` gives it."""
    texts = [w for cmd in parse(command) for w in [*cmd["words"], *cmd["writes"], *cmd["reads"]]]
    texts += [m.group(5) or "" for m in HEREDOC_PARTS.finditer(command) if not m.group(2) and "\\" not in m.group(1)]
    out: list[tuple[str, bool]] = []
    for text in texts:
        text = _ARITHMETIC.sub(" ", text)
        for inner in SUBSTITUTION.findall(text):
            parts = may_send(inner, cwd)
            if parts is None:
                return None
            out += parts
        rest = SUBSTITUTION.sub(" ", text)
        if "$(" in rest or "`" in rest or rest == "(":
            return None
    return out


def may_send(command: str, cwd: str) -> list[tuple[str, bool]] | None:
    """The parts of a line that can reach what its git and gh commands publish, each as (text, whether a
    path in it is text that is sent too), or None when the line has to be judged whole.

    A line often publishes in one step and only reads in another (`tail /path/x.log; gh pr view 7`), and
    what the reading step names goes nowhere. So ONE kind of text is left out, the words of a step that
    only reads (`_only_reads`) and that hands nothing on. Every other text is a part: the words of a git
    or gh command that writes, without the names of the files it sends (their text is `published_from`'s)
    and with the line's own variables filled in; what a pipe, a `<` or a `$(...)` hands it, the text of
    the files named there included; every value the line gives a variable; and the words of every step
    that writes a file, since the line may commit or upload it.

    A step this cannot place gives None, so the whole line is judged: any program it does not know (it
    may publish, commit or run what it is given), a shell that reads its commands from a pipe, a
    here-document or a file, a function, an alias, a loop over what is read, and a sent file the line
    itself changes. A new kind of step is therefore refused until somebody adds it here, never let through."""
    if not simple_commands(command) or _FUNCTION.search(without_heredoc_bodies(command)) or _OTHER_FD.search(command):
        return None
    changed = written_paths(command, cwd)
    if any(source and os.path.normpath(source) in changed for *_, source in published_from(command, cwd)):
        return None                            # read as it is now, and the line may put anything in it
    out = _substituted(command, cwd)
    if out is None:
        return None
    named = sent_file_words(command, cwd)
    written = dict(writes(command, cwd, edits=False))
    grouped = False                            # a group, a loop or a subshell whose output goes somewhere
    for cmd in parse(command):
        words = cmd["words"]
        bare = unwrap(words)
        front = words[:len(words) - len(bare)] if bare and bare[0] not in DECLARE else words
        out += [(w.split("=", 1)[1], False) for w in front if ASSIGNMENT.match(w)]
        if (cmd["frames"] or not bare or bare[0] in ("done", "fi")) and (
                cmd["frames"] or cmd["writes"] or cmd["after"] == "|"):
            grouped = True
    before: list[tuple[dict, str]] = []        # every step before this one
    feeders: list[tuple[dict, str]] = []       # those a pipe joins to it
    for cmd, here in steps(command, cwd):
        words, prog = cmd["words"], os.path.basename(cmd["words"][0])
        feeders = feeders if cmd["piped"] else []
        kind = _sends(words)
        if kind:
            text = " ".join(words)
            for p in named:
                text = p.sub(" ", text)
            text, unread = filled(text, cmd["names"], here, written)
            for part in unread:
                if not part.startswith("$("):
                    return None
                out += _fed([(c, h) for c, h in steps(part[2:-1], here)])
            # the path a git command names is where it works; its message is published_from's
            out.append((text, kind == "gh" and "api" in words[1:4]))
            if cmd["piped"] or any(_FROM_STDIN.fullmatch(w) for w in words[1:]):
                out += _fed(feeders + [(dict(cmd, words=words[:1], heredoc=None), here)])
                # a group feeds it with all it holds, of which `feeders` has the last step
                out += [(_own(c), False) for c, _h in before] if cmd["piped"] else []
        elif prog in ("bash", "sh", "zsh", "dash", "ksh") and shell_string(words) == words[-1] \
                and not (cmd["piped"] or cmd["reads"] or cmd["heredoc"]):
            # a shell's string is a line of its own, and one that is not understood is judged as it stands
            parts = may_send(words[-1], here)
            out += [(words[-1], True)] if parts is None else parts
        elif prog == "for" or prog in FILE_PROGRAMS or in_place(words) is not None or (
                prog == "git" and (parse_git(words[1:], os.sep) or {}).get("sub") in GIT_NAMES
                and not {"-c", "--exec", "--receive-pack"} & set(words)):
            out += [(_own(c), False) for c, _h in [*feeders, (cmd, here)]]     # what it is fed it may write
        elif prog == "xargs" and (GH_PUBLISHING.search(_own(cmd)) or GIT_PUBLISHING.search(_own(cmd))):
            out += [(_own(cmd), True), *_fed(feeders), *((_own(c), False) for c, _h in before)]
        elif prog == "set" and all(re.fullmatch(r"[-+][a-zA-Z]+|pipefail|errexit|nounset", w) for w in words[1:]):
            pass
        elif not _only_reads(words):
            return None
        elif grouped or any(t not in NOT_FILES for t in cmd["writes"]):
            out += [(_own(c), False) for c, _h in [*feeders, (cmd, here)]]
        feeders = [*feeders, (cmd, here)]
        before.append((cmd, here))
    return out


#: programs that print what is in the files they are given and never the files' names, when they are given one
CONTENT = {"cat", "head", "tail", "grep", "egrep", "fgrep", "sed", "awk", "sort", "uniq", "cut", "tr", "jq"}
#: what makes one of them print a name it was given: grep over a folder or told to, awk and jq asked for it
_NAMES_ITS_FILES = {
    "grep": re.compile(r"(?:^| )-(?:-(?:recursive|dereference|with-filename|files)|(?!-)[a-zA-Z]*[rRHlL])"),
    "awk": re.compile(r"FILENAME|ARGV|ENVIRON"), "jq": re.compile(r"input_filename|--arg|\$ENV|\benv\b"),
    "head": re.compile(r"(?:^| )-(?:-verbose|[a-z]*v)"), "tail": re.compile(r"(?:^| )-(?:-verbose|[a-z]*v)"),
}
#: an option of git or gh whose value is a file that is sent, before that value and joined to it
_TAKES_A_FILE = re.compile(r"-[A-Za-z]*F|--(?:body-|notes-)?file|--input")
#: and one whose value is text, even where that text is a path and nothing else
_TAKES_TEXT = re.compile(r"-[A-Za-z]*[mbtnf]|--(?:message|body|title|notes|subject|description|(?:raw-)?field|trailer)")
_NAMES_A_FILE = re.compile(r"--(?:body-|notes-)?file=|--input=|[\w\[\]]+=@")
_A_FILE = re.compile(r"(?:[/~.]|\$\{?\w+\}?/)[^\s'\"=]*")


#: an option that makes grep, head or tail leave the names of their files out
_NAMES_NONE = {"grep": re.compile(r"(?:^| )-(?:-no-filename|(?!-)[a-zA-Z]*h)"), "head": re.compile(r"(?:^| )-q"),
               "tail": re.compile(r"(?:^| )-q")}
#: those whose errors name a file that they could open (awk and jq say where they stopped, `sort -c` which line)
_ERRORS_NAME_ANY = {"awk", "sort", "jq"}
#: programs that print nothing about the folder they run in. Any other one may (`pwd`, `realpath x`, a test runner)
_NOT_THE_FOLDER = (READERS | CONTENT | {"tee", "cp", "mv", "rm", "mkdir", "touch", "chmod", "ln", "for", "do", "read", "set", "export"}) - {
    "pwd", "realpath", "readlink"}
#: git subcommands that do not print it either
_GIT_NOT_THE_FOLDER = (GIT_READS | GIT_NAMES | {"commit", "tag", "notes", "stash", "config"}) - {"rev-parse", "worktree"}


def _says(cmd: dict, here: str, names: dict, errors: bool) -> str:
    """The words of this command that its output may hold, with the line's variables filled in, and the folder it
    runs in when it may print that. A program that prints only what its one file holds does not print the file's
    name, unless it cannot open it, or stops inside it, and its errors go the same way. Any other program may print
    each word it is given."""
    words = unwrap(cmd["words"]) or cmd["words"]
    prog, args = os.path.basename(words[0]), words[1:]
    said = [*args, cmd["heredoc"] or ""]
    if prog == "git":
        while said[:1] == ["-C"]:              # where it works, which only some subcommands print
            said = said[2:]
        inv = parse_git(args, here, names)
        if errors or not inv or inv["sub"] not in _GIT_NOT_THE_FOLDER:
            said.append(inv["dir"] if inv else here)
    elif prog not in _NOT_THE_FOLDER:
        said.append(here)
    if prog in CONTENT:
        kind = "grep" if prog.endswith("grep") else prog
        given, named, none = " ".join(args), _NAMES_ITS_FILES.get(kind), _NAMES_NONE.get(kind)
        # what stands for a `<(...)` is no name: its own command's output is what is printed
        files = [a for a in args if _A_FILE.fullmatch(a) and not _AS_A_FILE_MARK.search(a)]
        several = len(files) > 1 or any(c in f for f in files for c in "*?[{")
        heads = kind in ("grep", "head", "tail") and several and not (none and none.search(given))
        opened = [os.path.join(here, expand(f, names)) for f in files]
        quiet = not errors or kind not in _ERRORS_NAME_ANY and all(map(os.path.isfile, opened))
        if not (named and named.search(given)) and not heads and quiet and not (
                kind == "grep" and any(map(_not_text, opened))):
            said = [w for w in said if w not in files]
    return filled(" ".join(said), names, here)[0]


def _not_text(path: str) -> bool:
    """Whether grep takes this file for a binary one, and then names it ("Binary file x matches")."""
    try:
        with open(path, "rb") as f:
            return b"\0" in f.read(32768)
    except OSError:
        return False


def names_sent(command: str, cwd: str) -> list[str]:
    """Each text this line makes out of its own words and sends to git or GitHub, or writes into a file that goes
    there: what `ls /a/b` hands to `gh pr comment -F -`, what `--body "log at $B"` says, the errors of a command
    written to a body file. A path in one is text a reader sees, where the same path in front of a file that is
    sent (`-F /a/b/msg.txt`) is only where the file is kept.

    It adds to `published_from`, which gives what is typed and what files hold. A step it does not know counts as
    one that prints every word it is given, so a doubt adds a text and never leaves one out."""
    said: list[str] = []
    given = _outputs(command)
    command, inside = _outputs_as_files(command)

    def printed(line: str, here: str, names: dict) -> str:
        return "\n".join(_says(c, h, {**names, **c["names"]}, "1" in c["errors"]) for c, h in steps(line, here))

    def text(t: str, names: dict, here: str) -> str:
        """A sent text with what its variables and its `$(...)` print filled in."""
        t = VARIABLE.sub(lambda m: printed(given[m.group(1) or m.group(2)], here, names)
                         if (m.group(1) or m.group(2)) in given else names.get(m.group(1) or m.group(2), m.group(0)), t)
        return SUBSTITUTION.sub(lambda m: printed(m.group(1), here, names), t)

    found, loops, feeders = [], {}, []         # each step with its folder, its names and those piped into it
    for cmd, here in steps(command, cwd):
        words = cmd["words"]
        if os.path.basename(words[0]) == "for" and words[2:3] == ["in"]:
            loops[words[1]] = expand(" ".join(words[3:]), cmd["names"])
        feeders = feeders if cmd["piped"] else []
        found.append((cmd, here, {**loops, **cmd["names"]}, feeders))
        feeders = [*feeders, found[-1]]
        inner = shell_string(words)
        if inner:
            said += names_sent(inner, here)
    repos = {os.path.realpath(Git(inv["dir"], inv["globals"]).toplevel() or inv["dir"])
             for inv in git_invocations(command, cwd) if inv["sub"] in ("commit", "add")}
    sent: set[str] = set()                     # the files whose text goes on

    def path(name: str, here: str, names: dict) -> str:
        return os.path.realpath(os.path.join(here, expand(name, names)))

    def goes(name: str, here: str, names: dict) -> bool:
        """Whether a file the line writes is sent or committed. One whose name cannot be read may be."""
        p = path(name, here, names)
        return "$" in p or p in sent or any(p.startswith(r.rstrip("/") + "/") for r in repos)

    def says(group) -> list[str]:
        return [_says(c, h, n, "1" in c["errors"]) for c, h, n, _f in group]

    whole = False                              # the output of a group or a loop goes on, so that of every step may
    for cmd, here, names, feeders in reversed(found):
        words, prog = cmd["words"], os.path.basename(cmd["words"][0])
        if _sends(words) or prog == "xargs":
            sent |= {path(w.rsplit("=", 1)[-1].lstrip("@"), here, names) for w in [*words[1:], *cmd["reads"]]}
            said += [w for w in [*words[1:], *cmd["reads"]] if _AS_A_FILE_MARK.search(w)]
            typed = [text(w, names, here) for before, w in zip(words, words[1:]) if "$" in w and not (
                _A_FILE.fullmatch(w) and not _TAKES_TEXT.fullmatch(before) or "=" not in w and _TAKES_A_FILE.fullmatch(before) or _NAMES_A_FILE.match(w))]
            said += typed + says(feeders)
            # what `read` puts into a variable came through a pipe
            whole = whole or any("$" in t for t in typed) and any(c["words"][0] == "read" for c, *_ in found)
        out = [t for t in cmd["writes"] if t not in NOT_FILES]
        plain = [w for w in words[1:] if not w.startswith("-")]
        out += plain if prog == "tee" else plain[-1:] if prog in ("cp", "mv", "ln") else []
        if any(goes(t, here, names) for t in out):
            if prog not in ("cp", "mv"):
                said += says([*feeders, (cmd, here, names, [])])
            sent |= {path(w, here, names) for c, h, _n, _f in [*feeders, (cmd, here, names, [])]
                     for w in [*c["words"][1:], *c["reads"]]}
        if any(goes(t, here, names) for t in cmd["errors"] if t not in NOT_FILES and not t.isdigit()):
            said.append(_says(cmd, here, names, True))
    lines = parse(command)
    for cmd, after in zip(lines, [*lines[1:], {"frames": ()}]):
        ends = unwrap(cmd["words"])[:1] in ([], ["done"], ["fi"]) and not ASSIGNMENT.match(cmd["words"][0])
        if (ends or len(cmd["frames"]) > len(after["frames"])) and (
                cmd["after"] == "|" or any(goes(t, cwd, {}) for t in cmd["writes"] if t not in NOT_FILES)):
            whole = True
    said += says(found) if whole else []
    # what a command read as a file prints goes where that file's text goes
    read = {int(n) for t in said for n in _AS_A_FILE_MARK.findall(t)}
    return said + [printed(inside[n], h, names) for n in read for _c, h, names, _f in found[-1:]]
