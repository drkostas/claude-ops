"""risky-lines — the lines of a change that delete something for good, publish something or decide who signs in.

Most lines of a change can be taken back by taking the change back. A line that removes a folder, drops a
database or pushes with force cannot, once it has run. A line that decides who may publish a package or how
a person signs in can be taken back, but not what somebody did in between. A reviewer should see these
lines first, and a rule about who reviews a change can ask for more when there are any.

    claude-ops risky-lines origin/main                       # the branch checked out here, against main
    claude-ops risky-lines origin/main topic --repo ~/src/app --json

It reads the lines a change adds, in the files as they are after it, and answers three kinds.

- `loses`. The line deletes a thing for good: files (`rm`, `shutil.rmtree`, `Path.unlink`), rows, columns,
  tables or databases (`DELETE FROM`, `TRUNCATE`, `DROP TABLE`, `dropdb`), work in git (`push --force`,
  `reset --hard`, `branch -D`, `worktree remove`), files in a container (`docker exec db rm`), files that a copy
  removes (`rsync --delete`), and things on GitHub, a phone or a disk.
  A line that removes what the program made for itself is left out. For that each target is followed back
  through the names in the same file, to a temporary folder, a lock, a temporary table or a test database,
  and every target of the line has to be one. A target that cannot be followed counts, because the reader
  cannot know either. The beginning of a path decides, so a temporary name behind another folder clears nothing. A
  folder that a setting can move counts by its default. Only files, folders and databases have such a target. A push with force from a
  temporary checkout still loses what was on the server, so it always counts, and so does a deleted branch.
- `publishes`. The line, or the function around it, decides who may publish a package or who may write to
  a repository: npm and PyPI publishing, a trusted publisher, a token for them, a repository's secrets,
  collaborators, protection or visibility.
- `signs_in`. The same for a person's sign-in: OAuth requests and refresh tokens, password fields,
  passkeys, `authorized_keys`, sudoers.

For the last two a function of at most BLOCK_LINES lines (60) counts as one thing, so a changed line beside
the request is found and not only the request itself. Comments and docstrings of Python never count.

Python is read with its own parser. Shell, SQL, JavaScript, TypeScript and workflow files are read line by
line, and settings files (JSON, TOML and the like) for the last two kinds. Text files are not read. It
reports and never refuses: the exit status is 0 whatever it finds and 2 for wrong usage only. A file that
could not be read is printed as `unknown`, never as nothing found.

It cannot see everything. A command or a statement is read where it is written, or through a name in the same file. A name is followed inside one file only, so a folder handed over by another
program counts, also when it is a temporary one, and a deletion that another file does is not seen. A file
that is written anew (`mv -f`, `os.replace`, `open(path, "w")`) is not named, because that is the ordinary
way to save a file.

In Python, `risky_lines(base, head, repo=...)` returns a `Reading` with `found` and `unknown`, and `losses`
and `doors` read one file's text and need no git. A reading costs four git processes however many files changed.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from .worktree import GIT

Env = Optional[Mapping[str, str]]

LOSES, PUBLISHES, SIGNS_IN = "loses", "publishes", "signs_in"
#: a function up to this many lines is one thing for `publishes` and `signs_in`
BLOCK_LINES = 60
#: seconds one git call may take
CALL_S = 30.0
#: how much of a line is shown
SHOWN = 140
#: how many names a target is followed through
DEPTH = 4

# ---------------------------------------------------------------------------------------------------------
# what loses something

#: a line without one of these cannot lose anything, so most files are never parsed
_QUICK = re.compile(
    r"rmtree|unlink|rmdir|os\.remove|removedirs|\brm\b|dropdb|\bDROP\b|DELETE FROM|TRUNCATE|worktree|branch"
    r"|--mirror|--force|\bpush\b|\breset\b|\bclean\b|\bstash\b|prune|update-ref|reflog|-delete\b|DELETE\b|\buninstall\b"
    r"|rsync|rmSync|deleteAsync|erase|tmutil|delete-\w", re.I)
#: a value that shows a target is the program's own for a while: a real path or a call, never only a name
_OWN = re.compile(
    r"\bmktemp\b|(?<![\w}.])(?:/private)?/tmp/|\$\{?TMPDIR|\.lock\b|\.pid\b|\.tmp\b|\.part\b")
_OWN_CALL = re.compile(r"(?:^|\.)(?:mkdtemp|mkstemp|TemporaryDirectory|NamedTemporaryFile|gettempdir)$")
#: a path that climbs out of the folder it begins in
_UP = re.compile(r"/\.\.(?:/|$)")
#: the same in one piece of a path that a program joins to another
_UP_PIECE = re.compile(r"(?:^|/)\.\.(?:/|$)")
#: `from os import remove as gone`, and `import os as system`: a remover under another name
_IMPORTS = re.compile(r"^\s*from\s+(shutil|os)\s+import\s+(\([^)]*\)|[^\n]*)|^\s*import\s+(shutil|os)\s+as\s+(\w+)", re.M)
#: the same in a text that is put behind another one (`path + ".tmp"`), where a folder says nothing
_OWN_END = re.compile(r"\.(?:lock|pid|tmp|part)\b")
#: calls whose first argument says where the answer lies. `os.listdir` is none of them, because it gives bare names
_SAME_PLACE = frozenset({"join", "Path", "PurePath", "str", "fspath", "abspath", "realpath", "normpath", "expanduser", "expandvars",
                         "dirname", "scandir", "sorted", "list", "tuple", "set", "reversed", "iter", "next", "glob", "iglob", "walk"})
#: attributes and methods that give a bare name or a part of one, which lies wherever the program puts it next
_BARE = frozenset({"name", "stem", "suffix", "suffixes", "parts", "basename", "relative_to", "listdir", "split", "splitext"})
_TEST_DB = re.compile(r"_test\b|_test_|_test[\"'$]")
#: (program, what makes it lose something; None when it always does)
_COMMANDS = [(name, re.compile(rule) if rule else None) for name, rule in (
    ("git", r"\bpush\b.*(?:--mirror|--force(?!-with-lease)\b|--delete\b|\s-f\b|\s:\S|\s\+\S)"),
    ("git", r"\breset\b.*--hard"),
    ("git", r"\bclean\b.*\s-\w*[fdx]"),
    ("git", r"\bbranch\b.*\s(?:-D|-d|--delete)\b"),
    ("git", r"\bworktree\b.*\bremove\b"),
    ("git", r"\bupdate-ref\b.*\s-d\b"),
    ("git", r"\breflog\b.*\bexpire\b"),
    ("git", r"\bgc\b.*--prune=(?:now|all)"),
    ("git", r"\bstash\b.*\b(?:drop|clear)\b"),
    ("adb", r"\b(?:uninstall|rm)\b"),       # before rm, because the files are the phone's
    ("dropdb", ""),
    ("rm", ""),
    ("find", r"\s-delete\b"),
    ("rsync", r"\s--(?:del|delete(?:-\w+)*|remove-source-files)(?=\s|$)"),
    ("gh", r"\b(?:repo|release|issue|secret|variable)\b.*\bdelete\b"),
    ("gh", r"\s(?:-X|--method)[ =]?DELETE\b"),
    ("curl", r"-X\s*DELETE\b"),
    ("diskutil", r"\b(?:erase\w*|deleteVolume|apfs delete\w*)\b"),
    ("tmutil", r"\bdelete\w*\b"),
    ("security", r"\bdelete-\w+"),
)]
_PROGRAMS = tuple(dict.fromkeys(name for name, _ in _COMMANDS))
_SQL_LOSES = (r"DELETE\s+FROM\s+|TRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?|DROP\s+(?:TABLE|SCHEMA|DATABASE)\s+(?:IF\s+EXISTS\s+)?"
              r"|ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?=\S+\s.*\bDROP\s+COLUMN\b)")
_SQL = re.compile(rf"^(?:\s*--[^\n]*\n)*\s*(?:WITH\b.*)?\b(?:{_SQL_LOSES})(?P<of>[\w.\"{{}}$]+)", re.I | re.S)
#: the same inside a line that holds more than the statement
_SQL_IN = re.compile(rf"\b(?:{_SQL_LOSES}|DROP\s+COLUMN\s+)(?P<of>[\w.\"{{}}$]+)", re.I)
_TEMP_TABLE = re.compile(r"\bCREATE\s+(?:LOCAL\s+|GLOBAL\s+)?TEMP(?:ORARY)?\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w\"]+)", re.I)
_HOLDS = re.compile(r"\s*(\w+)\s*(?::[^=]+)?=")
_REMOVES_ARGUMENT = re.compile(r"(?:^|\.)(?:rmtree|removedirs)$|^os\.(?:remove|unlink|rmdir)$")
_REMOVES_ITSELF = re.compile(r"\.(?:unlink|rmdir)$")
#: a call with one of these last names runs a program, so one text is enough to read it as a command
_RUNNERS = frozenset({"run", "git", "call", "Popen", "check_output", "check_call", "system", "sh", "_run"})
#: and one that says by its name that it runs SQL, a database's own method or a helper around psql
_RUNS_SQL = re.compile(r"execute|sql|query", re.I)
#: calls that hand a text on as it is
_WRAPS = frozenset({"text", "SQL", "sql", "dedent", "cleandoc"})
_ONLY_SAYS = frozenset({"print", "log", "say"})
_GIVEN = "<given by the caller>"


@dataclass(frozen=True)
class Line:
    """One line of a change. `at` is its number in the file after the change, 0 for one that was removed."""
    kind: str          # LOSES, PUBLISHES or SIGNS_IN
    file: str
    at: int
    why: str
    text: str = ""


@dataclass
class Reading:
    base: str = ""
    head: str = ""
    found: list = field(default_factory=list)      # [Line]
    unknown: list = field(default_factory=list)    # what could not be read, each with why
    files_read: int = 0
    readable: bool = True                          # False when nothing at all could be read

    def as_dict(self) -> dict:
        return asdict(self)


class CannotRead(ValueError):
    """A file whose text its own language does not accept."""


def _program(words: str) -> tuple[str, str] | None:
    """The program in one command that makes it lose something, with the words after it, or None."""
    for name, rule in _COMMANDS:
        if name == "rm" and re.search(r"(?:^|[\s/;&|(`{\"'])(?:docker|podman|git)(?=\s)(?:(?!-exec\b|\s(?:exec|run)\s)[^;&|])*?\srm\s", words):  # a container, or a file git keeps. `docker exec x rm` is a file again
            continue
        m = re.search(rf"(?:^|[\s/;&|(`{{\"'])({name})(?=\s|$)", words)
        if m and (rule is None or rule.search(words if name == "gh" else words[m.end():])):
            return name, words[m.end():]
    return None


def _other_names(text: str) -> dict[str, str]:
    """{the name in this file: what it is} of each remover of `shutil` and `os` that is imported by a name of its own."""
    out = {}
    for m in _IMPORTS.finditer(text):
        if m[3]:
            out[m[4]] = m[3]
            continue
        for one in re.sub(r"#[^\n]*|[()]", " ", m[2]).split(","):
            what, _, name = one.strip().partition(" as ")
            if _REMOVES_ARGUMENT.search(f"{m[1]}.{what.strip()}"):
                out[(name or what).strip()] = f"{m[1]}.{what.strip()}"
    return out


def _split(words: str) -> list[str]:
    """The single words of a command, with a quoted text, a `$( )` and an expression in braces each kept whole."""
    out, now, depth, quote = [], "", 0, ""
    for i, c in enumerate(words):
        if quote:
            quote = "" if c == quote else quote
        elif c in "\"'" and not depth:
            quote = c
        elif c in "{(":
            depth += 1
        elif c in "})":
            depth = max(depth - 1, 0)
        elif c.isspace() and not depth:
            out.append(now)
            now = ""
            continue
        now += c
    return [w for w in out + [now] if w]


def _targets(name: str, rest: str) -> list[str] | None:
    """What the command deletes, when that is a file, a folder or a database the program can have made for itself.
    None when it is something else (a branch, what a server or a phone holds), where a temporary path says nothing."""
    words = [w for w in _split(rest) if not re.match(r"[&\d]?[<>|&]|\d*>|[)|\\]|/dev/null", w)]
    if name == "rm":
        return [w for w in words if not w.startswith("-")]
    if name == "find":
        return [w for w in words[:next((i for i, w in enumerate(words) if w[0] in "-(!\\"), len(words))]]
    if name == "rsync":                                 # --delete empties where it writes to, the other one what it reads from
        given = [w for w in words if not w.startswith("-")]
        return given if "--remove-source-files" in words else given[1:]
    if name == "dropdb":
        rest = re.sub(r"(?<!\S)(?:-[hpU]\s*|--(?:host|port|username|maintenance-db)[ =])\S+", " ", " ".join(words))
        return [w for w in _split(rest) if not w.startswith("-")]
    if name == "git":
        if "worktree" in words and "remove" in words:
            return [w for w in words[words.index("remove") + 1:] if not w.startswith("-")]
        if "clean" in words or "reset" in words:        # what is lost lies in the folder git was told to work in
            return [words[i + 1] for i, w in enumerate(words[:-1]) if w == "-C"]
    return None


def _temporary_tables(text: str) -> set[str]:
    return {m[1].strip('"').lower() for m in _TEMP_TABLE.finditer(text)}


def _on_a_test_database(command: str) -> bool:
    """Whether a `psql` command names a test database, outside the statement it runs."""
    return bool(_TEST_DB.search(re.sub(r"([\"'])[^\"']*\s[^\"']*\1", "", command)))


def _loses_rows(statement: str, temporary: Collection[str], pattern: re.Pattern = _SQL) -> bool:
    """Whether a text deletes rows, a column, a table or a database that is no temporary table and no test database."""
    for part in statement.split(";"):
        for m in pattern.finditer(part):
            of = m["of"].strip('"').lower()
            if of not in temporary and not re.match(r"pg_temp|tmp_", of) \
                    and not (re.search(r"\bDATABASE\b", m[0], re.I) and _TEST_DB.search(m["of"])):
                return True
    return False


def _is_text(node: ast.AST) -> bool:
    """Whether a value is a text that is written here, whole or in pieces."""
    if isinstance(node, ast.BinOp):
        return isinstance(node.op, ast.Add) and (_is_text(node.left) or _is_text(node.right))
    return isinstance(node, ast.JoinedStr) or (isinstance(node, ast.Constant) and isinstance(node.value, str))


def _words(node: ast.AST) -> str:
    """A value of the program as a person would read it, with a name in braces where the text is not known."""
    if isinstance(node, ast.Constant):
        return str(node.value)
    if isinstance(node, ast.JoinedStr):
        return "".join(_words(v) if isinstance(v, ast.Constant) else "{" + ast.unparse(v.value) + "}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and _is_text(node):       # "rm -rf " + folder
        return _words(node.left) + _words(node.right)
    return "{" + ast.unparse(node) + "}"


class _Given(str):
    """What a name was given, as text, with the line it was given on."""
    at: int = 0


class _Names:
    """What each name of a Python file was given, for each function and for the file itself."""

    def __init__(self, tree: ast.AST):
        self.scopes: list[tuple[int, float, dict[str, list[str]]]] = []
        #: what `import ... as` calls by another name here
        self.really = {a.asname: a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names if a.asname}
        self._collect(tree, 0, float("inf"))

    def _collect(self, node, first, last) -> None:
        given: dict[str, list[str]] = {}

        def add(target, value: str) -> None:
            said = _Given(value)
            said.at = target.lineno
            for x in ast.walk(target):
                if isinstance(x, ast.Name):
                    given.setdefault(x.id, []).append(said)

        def walk(n) -> None:
            for c in ast.iter_child_nodes(n):
                if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self._collect(c, c.lineno, c.end_lineno)
                    continue
                if isinstance(c, ast.Assign):
                    for t in c.targets:
                        add(t, ast.unparse(c.value))
                elif isinstance(c, (ast.AnnAssign, ast.NamedExpr)) and c.value is not None:
                    add(c.target, ast.unparse(c.value))
                elif isinstance(c, (ast.With, ast.AsyncWith)):
                    for i in c.items:
                        if i.optional_vars is not None:
                            add(i.optional_vars, ast.unparse(i.context_expr))
                elif isinstance(c, (ast.For, ast.AsyncFor, ast.comprehension)):
                    add(c.target, ast.unparse(c.iter))
                walk(c)

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for x in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                given.setdefault(x.arg, []).append(_GIVEN)
        walk(node)
        self.scopes.append((first, last, given))

    def own(self, expression: str | ast.AST, line: int, shows: re.Pattern = _OWN, depth: int = 0, seen: tuple = ()) -> bool:
        """Whether everything this expression can be is something the program made for itself. `shows` is what the text
        of such a thing has in it."""
        if isinstance(expression, str):
            try:
                expression = ast.parse(expression, mode="eval").body
            except SyntaxError:                         # what a caller gives, or a piece of a pattern
                return False
        if isinstance(expression, ast.Starred):
            expression = expression.value
        if isinstance(expression, (ast.Tuple, ast.List, ast.Set, ast.BoolOp, ast.IfExp)):
            each = (expression.elts if hasattr(expression, "elts") else expression.values
                    if isinstance(expression, ast.BoolOp) else [expression.body, expression.orelse])
            return bool(each) and all(self.own(e, line, shows, depth, seen) for e in each)
        if depth > DEPTH:
            return False
        if shows is not _OWN:                           # the name of a database shows what it is anywhere in it
            return self._shown_anywhere(expression, line, shows, depth, seen)
        return self._place(expression, line, depth, seen)

    def values(self, name: str, line: int) -> list[str]:
        """All a name was given in the closest function around this line that gives it anything, or in the file."""
        around = sorted((s for s in self.scopes if s[0] <= line <= s[1]), key=lambda s: s[1] - s[0])
        return next((s[2][name] for s in around if name in s[2]), [])

    def texts(self, e: ast.AST, line: int, depth: int = 0) -> list[tuple[str, int]]:
        """The texts a value can be, each with the line it stands on: written there, held by a name, or handed through a
        call that only wraps it (`text("...")`, `"...".format()`)."""
        if depth > DEPTH:
            return []
        if isinstance(e, ast.JoinedStr) or (isinstance(e, ast.Constant) and isinstance(e.value, str)):
            return [(_words(e), e.lineno)]
        if isinstance(e, ast.Name):
            out = []
            for v in self.values(e.id, line):
                try:
                    out += [(t, getattr(v, "at", line)) for t, _ in self.texts(ast.parse(v, mode="eval").body, line, depth + 1)]
                except SyntaxError:                     # what a caller gives
                    continue
            return out
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr in ("format", "strip"):
            return self.texts(e.func.value, line, depth + 1)
        if isinstance(e, ast.Call) and e.args and ast.unparse(e.func).rsplit(".", 1)[-1] in _WRAPS:
            return self.texts(e.args[0], line, depth + 1)
        if isinstance(e, ast.BinOp):
            return self.texts(e.left, line, depth + 1)
        return []

    def _given(self, name: str, line: int, shows: re.Pattern, depth: int, seen: tuple) -> bool:
        """Whether every value a name was given around this line is the program's own."""
        if name in seen:
            return False
        values = self.values(name, line)
        return bool(values) and all(self.own(v, line, shows, depth + 1, seen + (name,)) for v in values)

    def _shown_anywhere(self, expression: ast.AST, line: int, shows: re.Pattern, depth: int, seen: tuple) -> bool:
        called = {n.func for n in ast.walk(expression) if isinstance(n, ast.Call)}
        return bool(shows.search(_words(expression) if isinstance(expression, ast.JoinedStr) else ast.unparse(expression))
                    and any(isinstance(n, ast.Constant) and isinstance(n.value, str) and _TEST_DB.search(n.value + '"')
                            for n in ast.walk(expression))) or any(
            self._given(n.id, line, shows, depth, seen) for n in ast.walk(expression) if isinstance(n, ast.Name) and n not in called)

    def _place(self, e: ast.AST, line: int, depth: int, seen: tuple) -> bool:
        """Whether a path lies in what the program made for itself. Its beginning decides, because everything behind
        it lies inside, and so does an ending such as `.tmp`. A temporary name put behind another folder decides nothing."""
        def of(x: ast.AST) -> bool:
            return self.own(x, line, _OWN, depth, seen)

        def ends(x: ast.AST) -> bool:
            return any(isinstance(n, ast.Constant) and isinstance(n.value, str) and _OWN_END.search(n.value) for n in ast.walk(x))

        if isinstance(e, (ast.BinOp, ast.JoinedStr, ast.Call)) and any(
                isinstance(n, ast.Constant) and isinstance(n.value, str) and _UP_PIECE.search(n.value) for n in ast.walk(e)):
            return False
        if isinstance(e, ast.Constant):
            return isinstance(e.value, str) and bool(_OWN.search(e.value)) and not _UP.search(e.value)
        if isinstance(e, ast.Name):
            return self._given(e.id, line, _OWN, depth, seen)
        if isinstance(e, ast.JoinedStr):
            first = next((v for v in e.values if not (isinstance(v, ast.Constant) and v.value in ("", "'", '"'))), None)
            return first is not None and (of(first.value if isinstance(first, ast.FormattedValue) else first)
                                          or any(ends(v) for v in e.values if isinstance(v, ast.Constant)))
        if isinstance(e, ast.BinOp):
            return of(e.left) or (isinstance(e.right, (ast.Constant, ast.JoinedStr, ast.BinOp)) and ends(e.right))
        if isinstance(e, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return of(e.elt)
        if isinstance(e, (ast.Await, ast.Subscript, ast.FormattedValue)):
            return of(e.value)
        if isinstance(e, ast.Attribute) and e.attr == "name" and self._is_temporary(e.value, line):       # its whole path, and no bare name
            return True
        if isinstance(e, ast.Attribute):
            return self._above(e.value, line, depth, seen) if e.attr in ("parent", "parents") else e.attr not in _BARE and of(e.value)
        if isinstance(e, ast.Call):
            called = ast.unparse(e.func)
            last = self.really.get(called, called.rsplit(".", 1)[-1])
            if _OWN_CALL.search(called) or _OWN_CALL.search(last):
                return True
            if last in ("get", "getenv") and "env" in called and len(e.args) == 2:     # where it lies unless somebody says otherwise
                return of(e.args[1])
            if last in _BARE:
                return False
            if last == "dirname" and e.args:
                return self._above(e.args[0], line, depth, seen)
            if last in ("with_suffix", "with_name") and e.args and ends(e.args[0]):
                return True
            if last in _SAME_PLACE and e.args and (len(e.args) > 1 or not isinstance(e.func, ast.Attribute)
                                                   or isinstance(e.func.value, ast.Name) and e.func.value.id in ("os", "glob", "pathlib")
                                                   or ast.unparse(e.func.value) == "os.path"):
                return of(e.args[0])
            if isinstance(e.func, ast.Attribute) and last != "get" and of(e.func.value):
                return True
            # a function of this program that was given nothing but such a path, as `start_repository(Path(folder))`
            return bool(e.args) and last not in ("get", "getenv") and all(not isinstance(a, ast.Constant) and of(a) for a in e.args)
        return False

    def _is_temporary(self, e: ast.AST, line: int) -> bool:
        """Whether a value is the temporary file or folder itself, as `tempfile.NamedTemporaryFile()` gives it."""
        some = [str(v) for v in self.values(e.id, line)] if isinstance(e, ast.Name) else [ast.unparse(e)]
        return bool(some) and all(re.match(r"(?:\w+\.)?(?:TemporaryDirectory|NamedTemporaryFile)\(", v) for v in some)

    def _above(self, e: ast.AST, line: int, depth: int, seen: tuple) -> bool:
        """Whether the folder above a path still lies in what the program made for itself. Above the temporary folder it does not."""
        if depth > DEPTH:
            return False
        if isinstance(e, ast.Constant):
            return isinstance(e.value, str) and bool(_OWN.search(e.value.rstrip("/").rpartition("/")[0])) and not _UP.search(e.value)
        if isinstance(e, ast.Name) and e.id not in seen:
            some = self.values(e.id, line)
            try:
                return bool(some) and all(self._above(ast.parse(v, mode="eval").body, line, depth + 1, seen + (e.id,)) for v in some)
            except SyntaxError:                         # what a caller gives
                return False
        if isinstance(e, ast.BinOp):
            return self.own(e.left, line, _OWN, depth + 1, seen)
        if isinstance(e, ast.JoinedStr):
            return "/" in _words(e).partition("}")[2] and self.own(e, line, _OWN, depth + 1, seen)
        if isinstance(e, ast.Call) and e.args:
            last = ast.unparse(e.func).rsplit(".", 1)[-1]
            if last in ("join", "Path", "joinpath") and (len(e.args) > 1 or last == "joinpath"):
                return self.own(e, line, _OWN, depth + 1, seen)
            if last in _SAME_PLACE:
                return self._above(e.args[0], line, depth + 1, seen)
        return isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr in ("resolve", "absolute", "with_suffix", "with_name") \
            and self._above(e.func.value, line, depth + 1, seen)

    def own_word(self, word: str, line: int, shows: re.Pattern) -> bool:
        """The same for one word of a command, as _words shows it, with each name in braces."""
        plain, names, depth, now = "", [], 0, ""
        for c in word:
            depth -= c == "}"
            if depth:
                now += c
            elif c == "}":
                names, now, plain = names + [now], "", plain + "}"
            elif c != "{":
                plain += c
            depth += c == "{"
        if shows is _OWN and _UP.search(plain):
            return False
        return bool(shows.search(plain)) or any(self.own(n, line, shows) for n in names)


def _handed_over(call: ast.Call) -> str | None:
    """What a remover that is given to another call will delete (`to_thread(shutil.rmtree, folder)`), or None."""
    for i, a in enumerate(call.args):
        if isinstance(a, (ast.Attribute, ast.Name)):
            name = ast.unparse(a)
            if _REMOVES_ITSELF.search(name) and not _REMOVES_ARGUMENT.search(name) and name.rsplit(".", 1)[0].rsplit(".", 1)[-1] != "Path":
                return name.rsplit(".", 1)[0]
            if _REMOVES_ARGUMENT.search(name) or _REMOVES_ITSELF.search(name):
                return ast.unparse(call.args[i + 1]) if len(call.args) > i + 1 else "?"
    if any(k.arg == "target" and _REMOVES_ARGUMENT.search(ast.unparse(k.value)) for k in call.keywords):
        with_what = next((k.value for k in call.keywords if k.arg == "args"), None)
        return ast.unparse(with_what.elts[0]) if isinstance(with_what, (ast.Tuple, ast.List)) and with_what.elts else "?"
    return None


def _named_program(first: ast.AST) -> str:
    """The program at the start of a list of words, also when a name holds it (`GIT`, `self.rm`, `BIN / "dropdb"`), or ""."""
    if isinstance(first, (ast.Name, ast.Attribute)):
        name = (first.id if isinstance(first, ast.Name) else first.attr).lower().strip("_")
        return next((p for p in _PROGRAMS if name == p or name.startswith(p + "_") or name.endswith("_" + p)), "")
    if isinstance(first, ast.BinOp):
        return _named_program(first.right)
    if isinstance(first, ast.Call) and first.args:              # str(BIN / "git"), shutil.which("git")
        return _named_program(first.args[0])
    if isinstance(first, ast.JoinedStr) or (isinstance(first, ast.Constant) and isinstance(first.value, str)):
        return _words(first)
    return ""


def _python_losses(text: str, at: Collection[int]) -> list[tuple[int, str, str]]:
    other = _other_names(text)
    by_another = re.compile(rf"(?<![\w.])(?:{'|'.join(map(re.escape, other))})\b[\w.]*\(") if other else None
    near = {i for i, line in enumerate(text.splitlines(), 1) if _QUICK.search(line) or (by_another and by_another.search(line))}
    # the names a dangerous text was given to, because the line that runs it need not hold the text
    held = {m[1] for i, line in enumerate(text.splitlines(), 1) if i in near and (m := _HOLDS.match(line))}
    changed = "\n".join(line for i, line in enumerate(text.splitlines(), 1) if i in at)
    if not any(j in near for i in at for j in range(i - 6, i + 7)) and not (
            held and re.search(rf"\b(?:{'|'.join(map(re.escape, held))})\b", changed)):
        return []
    tree = ast.parse(text)
    names: list[_Names] = []
    out = []

    def known() -> _Names:
        if not names:
            names.append(_Names(tree))
        return names[0]

    def command(words: str, line: int) -> str | None:
        for part in re.split(r"&&|\|\||[;\n]", words):
            found = _program(part)
            if found is None:
                continue
            targets = _targets(*found)
            shows = _TEST_DB if found[0] == "dropdb" else _OWN
            if not targets or not all(known().own_word(t, line, shows) for t in targets):
                return found[0]
        return None

    temporary = _temporary_tables(text)
    for n in ast.walk(tree):
        if not isinstance(n, (ast.Call, ast.List, ast.Tuple)) or n.end_lineno - n.lineno > BLOCK_LINES:
            continue
        lines = range(n.lineno, n.end_lineno + 1)
        by_name = isinstance(n, ast.Call) and [
            t for a in n.args if any(isinstance(x, ast.Name) and x.id in held for x in ast.walk(a)) and not isinstance(a, (ast.List, ast.Tuple, ast.JoinedStr))
            for t in known().texts(a, n.lineno)]
        if not (any(i in near for i in lines) or by_name) \
                or not (any(i in at for i in lines) or any(i in at for _, i in by_name or ())):
            continue
        if isinstance(n, ast.Call):
            called = ast.unparse(n.func)
            begins, dot, behind = called.partition(".")
            called = other.get(begins, begins) + dot + behind
            last = called.rsplit(".", 1)[-1]
            target = None
            if _REMOVES_ARGUMENT.search(called):
                target = ast.unparse(n.args[0]) if n.args else "?"
            elif _REMOVES_ITSELF.search(called):
                target = called.rsplit(".", 1)[0]
            else:
                target = _handed_over(n)
            if target is not None:
                if not known().own(target, n.lineno):
                    out.append((n.lineno, "deletes a file", ast.unparse(n)))
                continue
            if last == "add_argument" or called in _ONLY_SAYS:
                continue
            texts = [a for a in n.args if _is_text(a)]
            for words in {t for t, _ in by_name} if last in _RUNNERS else ():
                name = command(words, n.lineno)
                if name:
                    out.append((n.lineno, f"runs {name}", words))
            if len(texts) >= 2 or (texts and last in _RUNNERS):
                words = ("git " if last in ("git", "_git") else "") + " ".join(_words(a) for a in n.args)
                name = command(words, n.lineno)
                if name:
                    out.append((n.lineno, f"runs {name}", words))
            if _RUNS_SQL.search(last) and not any(_TEST_DB.search(w) for w in map(_words, n.args) if not re.search(r"\s", w)):
                said = dict.fromkeys([*map(_words, texts), *(t for a in n.args for t, _ in known().texts(a, n.lineno))])
                out += [(n.lineno, "deletes rows", w.strip()) for w in said if _loses_rows(w, temporary)
                        and not any(w != other and other.startswith(w) for other in said)]      # a piece of one said whole
            if any(k.arg == "method" and isinstance(k.value, ast.Constant) and k.value.value == "DELETE" for k in n.keywords):
                out.append((n.lineno, "sends DELETE", ast.unparse(n)))
        elif n.elts and not any(isinstance(e, ast.Constant) and not isinstance(e.value, str) for e in n.elts) \
                and (first := _named_program(n.elts[0])):
            words = " ".join([first, *(_words(e) for e in n.elts[1:])])
            name = command(words, n.lineno)
            if name and re.match(rf"(?:\S*/)?{name}\b", words):
                out.append((n.lineno, f"runs {name}", words))
            elif re.match(r"(?:\S*/)?psql\b", words) and any(_loses_rows(_words(e), temporary) for e in n.elts) \
                    and not any(_TEST_DB.search(w) for w in map(_words, n.elts) if not re.search(r"\s", w)):
                out.append((n.lineno, "deletes rows", words))
    return out


def _shell_word(text: str) -> str:
    """The value at the start of `text`: one shell word, with a `$( )` taken whole."""
    depth, quote = 0, ""
    for i, c in enumerate(text):
        if text[i:i + 2] == "$(":
            depth += 1
        elif c == ")":
            if not depth:
                return text[:i]
            depth -= 1
        elif depth:
            continue
        elif quote:
            quote = "" if c == quote else quote
        elif c in "\"'":
            quote = c
        elif c in " ;\t&|":
            return text[:i]
    return text


def _after_the_pipe(part: str) -> str:
    """What stands behind the first `|` of a command that is in no quotes, or nothing."""
    quote = ""
    for i, c in enumerate(part):
        if quote:
            quote = "" if c == quote and part[i - 1] != "\\" else quote
        elif c in "\"'":
            quote = c
        elif c == "|":
            return part[i + 1:]
    return ""


def _shell_losses(text: str, at: Iterable[int]) -> list[tuple[int, str, str]]:
    lines = text.splitlines()
    given: dict[str, list[tuple[int, tuple[str, ...]]]] = {}
    temporary = _temporary_tables(text)
    for number, line in enumerate(lines, 1):
        for m in re.finditer(r"(?:^|[\s;(])(?:local\s+|export\s+|readonly\s+)?([A-Za-z_]\w*)=", line):
            given.setdefault(m[1], []).append((number, (_shell_word(line[m.end():]),)))
        m = re.search(r"\bfor\s+(\w+)\s+in\s+([^;]+)", line)
        if m:
            given.setdefault(m[1], []).append((number, tuple(_split(m[2]))))

    def values(name: str, line: int) -> list[str]:
        """What the name was last given before this line, or everything it is given when that is only below."""
        some = [x for x in given.get(name, []) if x[1] not in (('""',), ("''",))]
        before = [x for x in some if x[0] <= line]
        return list(before[-1][1]) if before else [w for x in some for w in x[1]]

    def own(word: str, line: int, shows: re.Pattern = _OWN, depth: int = 0, seen: tuple = ()) -> bool:
        if shows is _OWN and (m := re.match(r"[\"']*\$\{(?!TMPDIR)\w+:?[-=]([^}]*)\}", word)):    # where it lies unless somebody says otherwise
            return depth <= DEPTH and own(m[1], line, shows, depth + 1, seen)
        plain = re.sub(r"\$\{(?!TMPDIR)\w+:?[-=][^}]*\}|\$\{?(?!TMPDIR)\w+", "}", word)       # its text, and never the name of a variable
        if shows.search(plain) and not (shows is _OWN and _UP.search(plain)):
            return True
        if depth > DEPTH:
            return False
        names = re.findall(r"\$\{?([A-Za-z_]\w*)", word)
        if shows is _OWN and not re.match(r"[\"']*\$\(", word):        # a path lies where it begins, and a bare name nowhere
            begins = re.match(r"[\"']*\$(?:\{([A-Za-z_]\w*)(?!\w|#)|([A-Za-z_]\w*))", word)
            names = [begins[1] or begins[2]] if begins else []
        for name in names:
            if name in seen:
                continue
            v = values(name, line)
            if v and all(own(x, line, shows, depth + 1, seen + (name,)) for x in v):
                return True
        return False

    out = []
    for i in at:
        if i > len(lines):
            continue
        line = re.sub(r"(^|\s)#.*", "", lines[i - 1])
        line = re.sub(r"\btrap\s+(['\"])(.*)\1[\sA-Z0-9]*$", r"trap ; \2", line)
        for part in re.split(r"&&|\|\||;|\bdo\b|\bthen\b|\{\s|\btrap\b", line):
            if re.match(r"\s*(?:echo|printf|say|log|enable)\b", part):
                part = _after_the_pipe(part)            # what is said deletes nothing, and what reads it can
            if not part.strip():
                continue
            found = _program(part)
            if found:
                targets = _targets(*found)
                shows = _TEST_DB if found[0] == "dropdb" else _OWN
                if not targets or not all(own(t, i, shows) for t in targets):
                    out.append((i, f"runs {found[0]}", part.strip()))
            elif re.search(r"(?:rmtree|os\.(?:remove|unlink|rmdir))\(", part) and not _OWN.search(part):
                out.append((i, "deletes a file", part.strip()))
            elif _loses_rows(part, temporary, _SQL_IN) and not _on_a_test_database(part):
                out.append((i, "deletes rows", part.strip()))
    return out


def _sql_losses(text: str, at: Iterable[int]) -> list[tuple[int, str, str]]:
    lines, out, temporary = text.splitlines(), [], _temporary_tables(text)
    for i in at:
        if i > len(lines):
            continue
        line = re.sub(r"'[^']*'", "''", re.sub(r"--.*", "", lines[i - 1]))
        if _loses_rows(line, temporary, _SQL_IN) and not re.search(r"\bBEFORE\b|\bAFTER\b|\bON\b.*TRUNCATE|\bOR\s+TRUNCATE", line, re.I):
            out.append((i, "deletes rows", line.strip()))
    return out


def _script_losses(text: str, at: Iterable[int]) -> list[tuple[int, str, str]]:
    lines, out = text.splitlines(), []
    for i in at:
        line = lines[i - 1].strip() if i <= len(lines) else ""
        if not line.startswith(("//", "*")) \
                and re.search(r"\b(?:rmSync|unlinkSync|rmdirSync|deleteAsync)\(|method:\s*['\"]DELETE", line):
            out.append((i, "deletes", line))
    return out


_SETTINGS = (".json", ".toml", ".ini", ".cfg", ".conf", ".plist", ".html")


def _language(path: str, text: str) -> str:
    first = text.split("\n", 1)[0]
    if path.endswith(".py") or (first.startswith("#!") and "python" in first):
        return "python"
    if path.endswith((".sh", ".bash", ".zsh", ".command", ".yml", ".yaml")) or re.match(r"#!.*sh\b", first):
        return "shell"
    if path.endswith(".sql"):
        return "sql"
    if path.endswith((".ts", ".tsx", ".js", ".mjs", ".cjs", ".jsx")):
        return "script"
    # settings can name who signs in and where. What a package manager wrote about other packages is nobody's setting
    return "settings" if path.endswith(_SETTINGS) and not re.search(r"(?:-lock|\.lock)\.json$", path) else ""


def losses(path: str, text: str, at: Iterable[int]) -> list[Line]:
    """The lines of one file that delete something for good.

    `text` is the whole file after the change and `at` the numbers of the lines the change added. Raises
    CannotRead for Python that does not parse."""
    at = sorted(set(at))
    read = {"python": _python_losses, "shell": _shell_losses, "sql": _sql_losses, "script": _script_losses}.get(
        _language(path, text))
    if read is None or not at:
        return []
    try:
        found = read(text, frozenset(at) if read is _python_losses else at)
    except RecursionError:                              # one file must not end the reading of all the others
        raise CannotRead(f"{path} holds names that lead back to each other") from None
    except (SyntaxError, ValueError) as e:
        raise CannotRead(f"{path} is no Python this version can read ({e})") from None
    return [Line(LOSES, path, i, why, " ".join(shown.split())[:SHOWN]) for i, why, shown in sorted(set(found))]


# ---------------------------------------------------------------------------------------------------------
# who may publish, and who may sign in

_DOORS = {
    PUBLISHES: re.compile(
        r"id-token\s*:|gh-action-pypi-publish|\bnpm[\"', ]+publish\b|\bnpm[\"', ]+(?:trust|access|owner|token)\b"
        r"|manage/account/publishing|\btwine\b|NPM_TOKEN|PYPI_TOKEN|--visibility"
        r"|\brepos/[^\"' ]*/(?:collaborators|environments|keys|rulesets|actions/secrets|branches/[^\"' ]*protection)"
        r"|\bgh[\"', ]+secret[\"', ]+set\b", re.I),
    SIGNS_IN: re.compile(
        r"grant_type|refresh_token|authorization_code|/oauth2?/|oauth2?/v\d/(?:auth|token)|csrf_?token|setup-token"
        r"|\bwebauthn\b|\bpasskeys?\b|\btype=.?password\b|password_sel|\bset-password\b|authorized_keys|\bsudoers\b", re.I),
}


def _code_only(text: str) -> tuple[list[str], ast.AST]:
    """The lines of a Python text without comments and docstrings, each still at its own number, and its tree."""
    lines, tree = text.splitlines(), ast.parse(text)
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and ast.get_docstring(n, False) is not None:
            for i in range(n.body[0].lineno - 1, n.body[0].end_lineno):
                lines[i] = ""
    return [re.sub(r"^\s*#.*|\s#[ :].*$", "", line) for line in lines], tree


def doors(path: str, text: str, at: Iterable[int], removed: Iterable[str] = (),
          also: Mapping[str, re.Pattern] | None = None) -> list[Line]:
    """The changed lines of one file that decide who may publish or who may sign in.

    `text` and `at` are as for `losses`, and `removed` holds the texts of the lines the change took away.
    `also` adds a pattern of your own for a kind, for example the name of your function that types a password."""
    at, out = sorted(set(at)), []
    looks = [(kind, p) for kind, p in _DOORS.items()] + list((also or {}).items())

    def first(line: str) -> tuple[str, str] | None:
        return next(((kind, m[0]) for kind, p in looks if (m := p.search(line))), None)

    def add(i: int, where: str, hit, shown: str) -> None:
        out.append(Line(hit[0], path, i, f"{where} has {hit[1]}", " ".join(shown.split())[:SHOWN]))

    language = _language(path, text)
    if ".github/workflows/" in path:               # a workflow is one thing: any line of it can open the door
        hit = first(text)
        if hit and (at or removed):
            add(at[0] if at else 0, "the workflow", hit, "")
    elif language == "python":
        try:
            lines, tree = _code_only(text)
        except (SyntaxError, ValueError) as e:
            raise CannotRead(f"{path} is no Python this version can read ({e})") from None
        if any(first(line) for line in lines):
            blocks = [(n.lineno, n.end_lineno, getattr(n, "name", "the block")) for n in ast.walk(tree)
                      if isinstance(n, ast.stmt) and not isinstance(n, ast.ClassDef) and hasattr(n, "body")
                      and n.end_lineno - n.lineno <= BLOCK_LINES]
            for i in at:
                if i > len(lines) or not lines[i - 1].strip():
                    continue
                a, b, name = max((x for x in blocks if x[0] <= i <= x[1]), key=lambda x: x[1] - x[0],
                                 default=(i, i, "the line"))
                hit = next((h for line in lines[a - 1:b] if (h := first(line))), None)
                if hit:
                    add(i, name, hit, lines[i - 1])
    elif language:
        lines = text.splitlines()
        for i in at:
            line = lines[i - 1] if i <= len(lines) else ""
            if language == "sql":
                line = re.sub(r"--.*", "", line)
            hit = None if line.strip().startswith(("#", "//", "*")) else first(line)
            if hit:
                add(i, "the line", hit, line)
    if language:
        for line in removed:
            says = ("#", "--", "//", "*") if language == "sql" else ("#", "//", "*")      # `--` opens an option elsewhere
            hit = None if line.strip().startswith(says) else first(line)
            if hit:
                add(0, "a removed line", hit, line)
    return out


# ---------------------------------------------------------------------------------------------------------
# the reading

_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _path(shown: str) -> str:
    """A path as a header of the diff shows it. git puts one with a quote, a backslash or a tab in quotes, with escapes."""
    shown = shown.split("\t")[0]
    if not (shown.startswith('"') and shown.endswith('"') and len(shown) > 1):
        return shown
    escapes = {"n": "\n", "t": "\t", "a": "\a", "b": "\b", "f": "\f", "r": "\r", "v": "\v"}
    return re.sub(r"\\([0-7]{3}|.)", lambda m: chr(int(m[1], 8)) if len(m[1]) == 3 else escapes.get(m[1], m[1]), shown[1:-1])


def added_and_removed(diff: str) -> dict[str, tuple[list[int], list[str]]]:
    """`git diff -U0 --no-renames --no-prefix` as {path: (the numbers of the added lines, the removed texts)}.
    A hunk's lines are taken by the counts in its header, so a line that itself reads `--- x` is never a header."""
    out: dict[str, tuple[list[int], list[str]]] = {}
    lines, i, path, old_path = diff.split("\n"), 0, "", ""
    while i < len(lines):
        line = lines[i]
        i += 1
        if line.startswith("--- "):
            old_path = _path(line[4:])
        elif line.startswith("+++ "):
            path = _path(line[4:])
            path = old_path if path == "/dev/null" else path
            out.setdefault(path, ([], []))
        elif (m := _HUNK.match(line)):
            old = 1 if m[1] is None else int(m[1])
            start, new = int(m[2]), 1 if m[3] is None else int(m[3])
            out[path][0].extend(range(start, start + new))
            while (old or new) and i < len(lines):
                if old and lines[i].startswith("-"):
                    out[path][1].append(lines[i][1:])
                    old -= 1
                elif new and lines[i].startswith("+"):
                    new -= 1
                elif not lines[i].startswith("\\"):
                    break
                i += 1
    return out


def _git(repo: Path, *args: str, env: Env, given: bytes | None = None) -> tuple[bytes | None, str]:
    try:
        r = subprocess.run([GIT, "-C", str(repo), *args], input=given, capture_output=True, env=env, timeout=CALL_S)
    except subprocess.TimeoutExpired:
        return None, f"git did not answer within {CALL_S:.3g} s"
    except OSError as e:
        return None, f"git could not be started ({type(e).__name__})"
    if r.returncode != 0:
        return None, "git said: " + (r.stderr.decode(errors="replace").strip().splitlines() or ["no reason given"])[0][:160]
    return r.stdout, ""


def _texts(repo: Path, commit: str, paths: Sequence[str], env: Env) -> tuple[dict[str, str | None] | None, str]:
    """{path: its text at the commit, None when it is not there}, from one git process."""
    if not paths:
        return {}, ""
    asked = [p for p in paths if "\n" not in p]
    raw, why = _git(repo, "cat-file", "--batch", env=env, given="".join(f"{commit}:{p}\n" for p in asked).encode())
    if raw is None:
        return None, why
    out: dict[str, str | None] = dict.fromkeys(paths)
    i = 0
    for p in asked:
        end = raw.index(b"\n", i)
        header = raw[i:end].split()
        i = end + 1
        if header[-1] == b"missing":
            continue
        size = int(header[2])
        out[p] = raw[i:i + size].decode(errors="replace")
        i += size + 1
    return out, ""


def risky_lines(base: str, head: str = "HEAD", *, repo: str | Path = ".", env: Env = None,
                also: Mapping[str, re.Pattern] | None = None) -> Reading:
    """Read the change from `base` to `head`, against the commit where it left the base. See the module's text."""
    repo, out = Path(repo).expanduser(), Reading()

    def cannot(why: str) -> Reading:
        out.readable = False
        out.unknown.append(why)
        return out

    for ref in (base, head):
        if not ref or ref.startswith("-"):         # git would read it as an option, never as a commit
            return cannot(f"{ref!r} is not the name of a commit")
    named, why = _git(repo, "rev-parse", "--verify", "-q", f"{head}^{{commit}}", env=env)
    if named is None:
        return cannot(f"git cannot read the commit {head} in {repo} ({why})")
    out.head = named.decode().strip()
    fork, why = _git(repo, "merge-base", base, out.head, env=env)
    if fork is None:
        return cannot(f"where {head} left {base} could not be read in {repo} ({why})")
    out.base = fork.decode().strip()
    diff, why = _git(repo, "-c", "core.quotePath=false", "diff", "-U0", "--no-renames", "--no-prefix", "--no-color",
                     "--no-ext-diff", "--no-textconv", out.base, out.head, env=env)
    if diff is None:
        return cannot(f"the change could not be read in {repo} ({why})")
    changed = added_and_removed(diff.decode(errors="replace"))
    texts, why = _texts(repo, out.head, list(changed), env)
    if texts is None:
        return cannot(f"the files after the change could not be read ({why})")
    for path, (at, removed) in changed.items():
        text = texts[path]
        try:
            if text is not None:
                out.found += losses(path, text, at)
            out.found += doors(path, text or "", at if text is not None else (), removed, also)
        except CannotRead as e:
            out.unknown.append(str(e))
            continue
        out.files_read += 1
    return out


_SAID = {LOSES: "deletes something for good", PUBLISHES: "decides who may publish",
         SIGNS_IN: "decides who signs in"}


def said(r: Reading) -> str:
    """The reading in ordinary sentences, one for each line, then one for each file that was not read."""
    lines = [f"{x.file}:{x.at or 'removed'} {_SAID.get(x.kind, x.kind)}. {x.why[:1].upper()}{x.why[1:]}."
             + (f" The line is `{x.text}`." if x.text else "") for x in r.found]
    if r.readable and not lines:
        lines.append(f"No line of this change deletes something for good, publishes or decides who signs in "
                     f"({r.files_read} {'file' if r.files_read == 1 else 'files'} read).")
    return "\n".join(lines + [f"unknown: {u}" for u in r.unknown])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops risky-lines", description=(
        "Name the lines of a change that delete something for good, decide who may publish or decide who signs "
        "in, so a reviewer looks at them first. It reports and never refuses: exit 0 whatever it finds, 2 for "
        "wrong usage."))
    ap.add_argument("base", help="the branch or commit the change will merge into, for example origin/main")
    ap.add_argument("head", nargs="?", default="HEAD", help="the change's own commit (HEAD unless given)")
    ap.add_argument("--repo", default=".", help="the git repository's folder (the current one unless given)")
    ap.add_argument("--json", action="store_true", help="print the reading as JSON")
    a = ap.parse_args(argv)
    r = risky_lines(a.base, a.head, repo=a.repo)
    print(json.dumps(r.as_dict(), indent=2) if a.json else said(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
