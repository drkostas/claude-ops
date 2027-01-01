"""Refuse the few acts that nobody can take back, and name the way that can be (a PreToolUse hook).

Most mistakes of a session are repaired by the next command. A handful are not. A folder that `rm -r` removed is
in no bin, a table that was dropped is gone with its rows, a forced push takes away work that somebody else had
sent, and a repository that was public for an hour has been read. Each of these has another way to the same end
that keeps a way back, so this hook refuses the act before it runs and says that way.

What is refused:

- **deleting a kept folder** with `rm -r`, `find -delete` or `find -exec rm`: the folder itself, one above it, and
  whatever its entry in the settings keeps. A `~`, a variable the line sets, a loop over names and a `*` are read
  the way the shell reads them. A path that does not exist and a link are left alone, because nothing is lost.
  Python code on the line that deletes one (`shutil.rmtree`, `os.remove`, `Path.unlink`) is judged the same way, for a
  path that stands in the code. One that a loop or a function gives is not read;
- **emptying a named database**: `DROP TABLE`, `DROP SCHEMA`, `DROP DATABASE`, `TRUNCATE` and a `DELETE` without
  `WHERE` handed to `psql` by an option, a here-document, a pipe or a file, and `dropdb` or `pg_restore --clean`.
  With `"writes": true` on its entry, every statement that changes it is refused: the ones that write rows (`COPY` into
  a table and `SELECT ... INTO` too), `ALTER`, `CREATE`, `DROP`, `TRUNCATE`, `GRANT`, `REVOKE` and their like, also behind a
  `WITH`, an `EXPLAIN ANALYZE` or a `DO`. What the text makes as temporary is its own. A text that ends with `ROLLBACK` is
  refused as well. A function that writes when a `SELECT` calls it is not seen;
  A `\\c name` in the text counts from there on. A service (`PGSERVICE`, `service=`) is not read, so what it names is not known;
- **changing the main branch directly**: a push to it, its deletion, and the API calls and GitHub tools that write
  there. The first push of a new repository goes through, and so does a remote that is a folder on this disk.
  A repository that the line itself makes (`git init`, `git clone`) is judged by the remotes that the line names;
- **a forced push without a lease**, to any branch. With `--force-with-lease` git itself refuses when somebody has
  pushed in between, so that goes through on every branch but the main one;
- **making a repository public**, by `gh`, by the API or by a GitHub tool, and **deleting one**.

Only what the settings name is guarded, so with no settings nothing is refused:

    {"kept": [{"path": "~/Documents", "keep": "all", "files": ["*"], "way": "Use `trash`, which can be undone."},
              {"path": "~/code", "keep": "children", "way": "Use `trash`."},
              {"path": "~/worktrees", "keep": "checkouts", "way": "Use `git worktree remove`."}],
     "databases": [{"names": ["production"], "way": "Try it on a copy first."}],
     "main": {"branches": ["main", "master"], "way": "Open a pull request."},
     "force": {"way": "Push a new branch."},
     "public": {"way": "Run the check for private words first."},
     "delete_repository": {"way": "Archive it."}}

`keep` says what is kept below the path: `all` is every folder at any depth, `children` is each folder directly in
it but nothing inside those, and `checkouts` is each folder directly in it that is a git checkout. The entry with
the longest path decides. `files` are the names of single files that are kept too. `way` ends the refusal, so say
there what to do instead. A link directly in a kept folder stands for a folder that was moved somewhere else, so the
folder it names is kept in the same way.

There is no switch that lets one command around it, since any session could set it. It reads the command line and
not the inside of a script or program the line starts. A folder or a branch in a variable nobody can read goes
through as well, since a guess would stop good work. A server can close that gap for pushes, by protecting the branch.

The file is `--config`, else `CLAUDE_OPS_NO_WAY_BACK_CONFIG`, else `~/.config/claude-ops/no-way-back.json`.

    python3 -P -m claude_ops.hooks.no_way_back [--config FILE]
"""
from __future__ import annotations

import ast
import fnmatch
import glob
import itertools
import json
import os
import re
import sys
from urllib.parse import unquote

from . import commandline, ending, helper_acts

DEFAULT_CONFIG = "~/.config/claude-ops/no-way-back.json"
CONFIG_ENV = "CLAUDE_OPS_NO_WAY_BACK_CONFIG"
#: a command without one of these words holds nothing this hook refuses
WORTH = re.compile(r"\b(?:rm|unlink|find|psql|dropdb|pg_restore|push|gh|rmtree|removedirs|remove)\b")
DELETES = re.compile(r"\b(?:rm|unlink|find|rmtree|removedirs|remove)\b")
#: the GitHub tools that write to a branch, and the one that makes a repository
BRANCH_TOOLS = re.compile(r"^mcp__.*github.*__(?:push_files|create_or_update_file|delete_file)$", re.I)
CREATE_TOOL = re.compile(r"^mcp__.*github.*__create_repository$", re.I)
#: what narrows a `find` to some of the files
NARROW = re.compile(r"^-(?:i?name|i?path|i?regex|[amc](?:min|time)|newer\w*|empty|size|user|perm|maxdepth)$")
#: SQL that is not a statement: a comment, and the text between quotes
NOT_SQL = re.compile(r"--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'", re.S)
EMPTIES = re.compile(r"^\s*(?:DROP\s+(TABLE|SCHEMA|DATABASE)|(TRUNCATE)|(DELETE)\s+FROM)\b(?P<rest>.*)", re.I | re.S)
TEMPORARY = re.compile(r"\bCREATE\s+TEMP(?:ORARY)?\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"]+)", re.I)
#: where the next piece of a text for psql begins that is no plain word or sign
SQL_PIECE = re.compile(r"""--[^\n]*|/\*|(?P<text>[eE]'(?:[^'\\]|\\.|'')*'|'(?:[^']|'')*')|"(?P<name>(?:[^"]|"")*)"|\$(?P<tag>\w*)\$"""
                       r"""|\\(?P<psql>;|[^\s;\\]*)|(?P<word>[^\W\d][\w$]*)|(?P<sign>[;(),.])""", re.S)
#: the line that ends the rows of a `COPY ... FROM STDIN`
ROWS_END = re.compile(r"^\\\.[ \t]*$", re.M)
#: psql's commands that run what was typed so far
RUNS = ("g", "gx", "gset", "gdesc", "crosstabview", ";")
#: the words of a statement between its verb and the name of the thing
KINDS = {"TABLE", "VIEW", "MATERIALIZED", "SEQUENCE", "FUNCTION", "PROCEDURE", "AGGREGATE", "INDEX", "TRIGGER", "TYPE", "SCHEMA", "DATABASE", "FOREIGN",
         "ONLY", "IF", "NOT", "EXISTS", "CONCURRENTLY", "UNIQUE", "OR", "REPLACE", "RECURSIVE", "UNLOGGED", "GLOBAL", "LOCAL", "INTO", "FROM"}
#: a text that `EXECUTE` runs and that writes
CHANGES_IN_TEXT = re.compile(r"\s*(?:INSERT|UPDATE|DELETE|MERGE|ALTER|CREATE|DROP|GRANT|REVOKE|TRUNCATE)\b", re.I)
#: the verbs that always change something, whatever follows
ALWAYS = {"GRANT", "REVOKE", "COMMENT", "REASSIGN", "REFRESH", "IMPORT"}
#: the options of each database program that take a value, by letter and by name
CONNECTS = {"h": "host", "p": "port", "U": "username"}
VALUED = {
    "psql": {**CONNECTS, "c": "command", "d": "dbname", "f": "file", "F": "field-separator", "L": "log-file", "o": "output",
             "P": "pset", "R": "record-separator", "T": "table-attr", "v": "variable", "": "set"},
    "dropdb": {**CONNECTS, "": "maintenance-db"},
    "pg_restore": {**CONNECTS, "d": "dbname", "f": "file", "F": "format", "I": "index", "j": "jobs", "L": "use-list", "n": "schema",
                   "N": "exclude-schema", "P": "function", "S": "superuser", "t": "table", "T": "trigger", "": "role"},
}
#: an address, also one whose front stands in a variable nobody can read here (`$SERVER/production`)
ADDRESS = re.compile(r"^(?:postgres(?:ql)?://|(?=\$[^=\s]*/))([^/?]*)/?([^?]*)\??(.*)$", re.S)
#: the options of `gh repo edit` and `gh repo create` that take a value
REPO_VALUED = {"-d", "--description", "-h", "--homepage", "--default-branch", "--add-topic", "--remove-topic", "--visibility",
               "--squash-merge-commit-message", "-g", "--gitignore", "-l", "--license", "-r", "--remote", "-s", "--source", "-t", "--team"}
#: `\\c name` in a text for psql: what follows runs in that database. The first part steps over quotes and comments
SWITCH = re.compile(NOT_SQL.pattern + r"|\\c(?:onnect)?(?!\w)(?P<to>[^\n\\]*)", re.S)
#: the options of `git clone` that take a value as the next word
CLONE_VALUED = {"-b", "--branch", "-o", "--origin", "-c", "--config", "-u", "--upload-pack", "-j", "--jobs", "--depth", "--reference",
                "--reference-if-able", "--template", "--separate-git-dir", "--filter", "--shallow-since", "--shallow-exclude"}
MAX_DEPTH = 3
MAX_PATHS = 2000
MAX_SQL = 4_000_000


def settings(argv: list[str]) -> dict:
    """The settings, from `--config`, the environment or the default file; {} when none is readable."""
    path = argv[argv.index("--config") + 1] if "--config" in argv[:-1] else os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            return ending.mapping(json.load(f))
    except (OSError, ValueError) as e:
        ending.unread(e, path, DEFAULT_CONFIG)
        return {}


def part(cfg: dict, name: str) -> dict | None:
    """One part of the settings, or None when it is not switched on."""
    got = cfg.get(name)
    return got if isinstance(got, dict) else None


def listed(cfg: dict, name: str) -> list[dict]:
    got = cfg.get(name)
    return [e for e in got if isinstance(e, dict)] if isinstance(got, list) else []


def said(what: str, entry: dict) -> str:
    way = str(entry.get("way") or "").strip()
    return f"{what}. {way}" if way else what


# --- deleting -----------------------------------------------------------------------------------------------------

def braces(word: str) -> list[str]:
    """`a{b,c}` as the shell spells it out, for the simple form without a brace inside a brace."""
    m = re.search(r"(?<!\$)\{([^{}]*,[^{}]*)\}", word)
    return [w for p in m.group(1).split(",") for w in braces(word[:m.start()] + p + word[m.end():])] if m else [word]


def loops(command: str) -> dict[str, list[str]]:
    """{variable: the words a `for` on this line gives it}."""
    out: dict[str, list[str]] = {}
    for cmd in commandline.parse(command):
        w = cmd["words"]
        while w and w[0] in commandline.WRAPPERS:
            w = w[1:]
        if len(w) > 3 and w[0] == "for" and w[2] == "in":
            out.setdefault(w[1], []).extend(w[3:])
    return out


def spelled(word: str, names: dict, given: dict[str, list[str]]) -> list[str]:
    """The texts a word stands for, once for each value a loop gives a variable in it."""
    out = [word]
    for name, values in given.items():
        if name in names or not re.search(rf"\$(?:{name}\b|\{{{name}\}})", word):
            continue
        out = [re.sub(rf"\$(?:{name}\b|\{{{name}\}})", lambda _m, v=v: v, w) for w in out for v in values][:MAX_PATHS]
    return [commandline.expand(w, names) for o in out for w in braces(o)]


def paths(word: str, here: str | None, names: dict, given: dict[str, list[str]]) -> list[tuple[str, bool]]:
    """The paths a word names, each with whether the rest of it could not be read (`~/backups/$X` is the folder in
    front of the variable). A word that starts with something unread names none."""
    out = []
    for w in spelled(word, names, given):
        unread = re.search(r"[$`]", w)
        if unread:
            w = w[:unread.start()].rpartition("/")[0]
            if not w:
                continue
        if here is None and not os.path.isabs(w):
            continue
        full = os.path.join(here or "/", w)
        found = glob.glob(full)[:MAX_PATHS] if re.search(r"[*?\[]", full) else [full]
        out += [(f, bool(unread)) for f in found]
    return out


def real(path: str) -> str:
    """The path with the links in front of its last part followed, since `rm` removes a link and not what it names."""
    if path.endswith("/"):
        return os.path.realpath(path)
    path = os.path.normpath(path)
    return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))


def under(path: str, top: str) -> str | None:
    """What stands after `top` in `path`, "" for `top` itself, or None. A disk may not tell capitals apart."""
    p, t = path.casefold(), top.casefold().rstrip("/")
    return "" if p == t else path[len(t) + 1:] if p.startswith(t + "/") else None


def keeping(cfg: dict) -> list[tuple[str, dict]]:
    """[(a kept path, its entry)], what the settings name first and then what the links directly in it name. A link to a
    folder that holds the kept one or the home folder adds nothing, since it would keep the whole disk."""
    named = [(os.path.realpath(os.path.expanduser(str(e["path"]))), e) for e in listed(cfg, "kept") if e.get("path")]
    home, behind = os.path.realpath(os.path.expanduser("~")), []
    for top, entry in named:
        try:
            with os.scandir(top) as inside:
                links = [e.path for e in inside if e.is_symlink()]
        except OSError:
            continue
        for link in links:
            to, keep = os.path.realpath(link), entry.get("keep")
            if under(top, to) is not None or under(home, to) is not None or under(to, top) is not None:
                continue
            if keep == "checkouts" and not os.path.exists(os.path.join(to, ".git")):
                continue
            behind.append((to, entry if keep == "all" else {**entry, "keep": "itself"}))
    return named + behind


def lost(path: str, recursive: bool, kept: list[tuple[str, dict]], narrow: bool = False, unread: bool = False) -> tuple[str, dict] | None:
    """(what is lost, the entry that keeps it) when this path is deleted, or None. `narrow` is a `find` that takes only
    some of the files, and `unread` a path whose last part is not known."""
    p = real(path)
    if os.path.islink(p) or not os.path.exists(p):
        return None
    if recursive and not unread:
        for top, entry in kept:
            if under(top, p) is not None and not (narrow and entry.get("keep") != "all"):
                return "this deletes a folder that is kept, or one that holds it", entry
    inside = [(top, entry, rest) for top, entry in kept if (rest := under(p, top)) is not None]
    if not inside:
        return None
    _top, entry, rest = max(inside, key=lambda i: len(i[0]))
    if not os.path.isdir(p):
        names = entry.get("files")
        kept_file = any(fnmatch.fnmatch(os.path.basename(p), str(n)) for n in names) if isinstance(names, list) else False
        return ("this deletes a file that is kept", entry) if kept_file else None
    if not recursive:
        return None
    if entry.get("keep") == "all":
        return "this deletes a folder inside one that is kept", entry
    if entry.get("keep") == "itself":                             # the project a link names, and its history
        return ("this deletes a project with everything in it", entry) if rest == ".git" and not narrow else None
    child = rest and not narrow and not unread and (rest.count("/") == 0 or (rest.count("/") == 1 and rest.endswith("/.git")))
    if child and (entry.get("keep") == "children" or os.path.exists(os.path.join(p, ".git")) or rest.endswith("/.git")):
        return "this deletes a project with everything in it", entry
    return None


def deleting(words: list[str], here: str | None, names: dict, given: dict, kept: list[tuple[str, dict]]) -> str | None:
    program, args = os.path.basename(words[0]), words[1:]
    narrow = False
    if program in ("rm", "unlink"):
        end = args.index("--") if "--" in args else len(args)
        options = [a for a in args[:end] if a.startswith("-") and a != "-"]
        targets = [a for a in args[:end] if a not in options] + args[end + 1:]
        recursive = any(a == "--recursive" or re.match(r"^-[A-Za-z]*[rR]", a) for a in options)
    elif program == "find":
        removes = "-delete" in args or any(a in ("-exec", "-execdir", "-ok") and os.path.basename(b) in ("rm", "unlink")
                                           for a, b in zip(args, args[1:]))
        if not removes:
            return None
        while args and re.fullmatch(r"-[HLPEXdsx]+", args[0]):
            args = args[1:]
        first = next((i for i, a in enumerate(args) if a.startswith(("-", "(", "!", "\\"))), len(args))
        targets, recursive, narrow = args[:first] or ["."], True, any(NARROW.match(a) for a in args)
    else:
        return None
    for t in targets:                                             # with no folder known, only a full path can be read
        for path, unread in paths(t, here, names, given):
            found = lost(path, recursive, kept, narrow, unread)
            if found:
                return said(*found)
    return None


PYTHON = re.compile(r"^python[\d.]*$")
#: what deletes, by its module; `rmdir` is left out, since it only takes an empty folder
DELETERS = {"shutil": {"rmtree"}, "os": {"remove", "unlink", "removedirs"}}


class Code:
    """A Python program on the line, read for the paths that it deletes."""

    def __init__(self, tree: ast.AST):
        self.given: dict[str, list[ast.AST]] = {}
        self.bound: dict[str, int] = {}                           # how often anything gives this name a value
        self.calls: list[ast.Call] = []
        self.modules, self.names = {m: m for m in DELETERS}, {}
        for n in ast.walk(tree):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                self.bound[n.id] = self.bound.get(n.id, 0) + 1
            elif isinstance(n, ast.arg):
                self.bound[n.arg] = self.bound.get(n.arg, 0) + 1
            elif isinstance(n, ast.Call):
                self.calls.append(n)
            elif isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Name):
                        self.given.setdefault(t.id, []).append(n.value)
            elif isinstance(n, ast.Import):
                self.modules.update({a.asname or a.name: a.name for a in n.names if a.name in DELETERS})
            elif isinstance(n, ast.ImportFrom) and n.module in DELETERS:
                self.names.update({a.asname or a.name: a.name for a in n.names if a.name in DELETERS[n.module]})

    def path(self, node: ast.AST, depth: int = 0) -> str | None:
        """The path this expression stands for, or None when a part of it cannot be read."""
        if depth > 8:
            return None
        def one(n: ast.AST) -> str | None:
            return self.path(n, depth + 1)
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None
        if isinstance(node, ast.Name):
            values = self.given.get(node.id, [])
            return one(values[0]) if len(values) == 1 == self.bound.get(node.id) else None
        if isinstance(node, ast.JoinedStr):
            parts = [one(v.value if isinstance(v, ast.FormattedValue) else v) for v in node.values]
            return None if None in parts else "".join(parts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Div)):
            left, right = one(node.left), one(node.right)
            return None if left is None or right is None else left + right if isinstance(node.op, ast.Add) else os.path.join(left, right)
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            inside = one(node.value)
            return os.path.dirname(inside) if inside else None
        if not isinstance(node, ast.Call):
            return None
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
        if name in ("Path", "PosixPath", "join", "str", "fspath", "expanduser", "abspath", "realpath") and node.args:
            parts = [one(a) for a in node.args]
            found = None if None in parts else os.path.join(*parts)
        elif name in ("expanduser", "resolve", "absolute") and isinstance(f, ast.Attribute):
            found = one(f.value)
        else:
            return os.path.expanduser("~") if name == "home" else None
        return os.path.expanduser(found) if found and name == "expanduser" else found

    def deleted(self) -> list[str]:
        out = []
        for c in self.calls:
            f = c.func
            if isinstance(f, ast.Name) and f.id in self.names or isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) \
                    and f.attr in DELETERS.get(self.modules.get(f.value.id, ""), ()):
                out.append(next((a for a in [*c.args, *(k.value for k in c.keywords if k.arg == "path")]), None))
            elif isinstance(f, ast.Attribute) and f.attr == "unlink":
                out.append(f.value)
        return [p for n in out if n is not None and (p := self.path(n)) and "\0" not in p]


def deleted_by_code(cmd: dict, here: str | None, kept: list[tuple[str, dict]]) -> str | None:
    """The same question for Python code on the line (`python3 -c`, a here-document), for each path that it names."""
    words = cmd["words"]
    for code in [cmd["heredoc"] or "", *(b for a, b in zip(words, words[1:]) if a == "-c")]:
        if not DELETES.search(code):
            continue
        try:
            tree = helper_acts.parsed(code)
            paths_ = Code(tree).deleted() if tree else []
        except RecursionError:                                    # the rest of the line is still judged
            continue
        for path in paths_:
            if not os.path.isabs(path):
                if here is None:
                    continue
                path = os.path.join(here, path)
            found = lost(path, True, kept)
            if found:
                return said(*found)
    return None


# --- a database ---------------------------------------------------------------------------------------------------

def empties(sql: str) -> list[tuple[str, str]]:
    """[(what a statement does that empties something, the name behind it)]. A table the text made as a temporary one
    is its own, so dropping that is no loss."""
    text = NOT_SQL.sub(lambda m: "''" if m.group(0).startswith("'") else " ", sql)
    own, out = {t.strip('"').lower() for t in TEMPORARY.findall(text)}, []
    for statement in text.split(";"):
        m = EMPTIES.match(statement)
        if not m or (m[3] and re.search(r"\bWHERE\b", m["rest"], re.I)):
            continue
        target = re.sub(r"^\s*(?:(?:TABLE|ONLY|IF\s+EXISTS)\s+)*", "", m["rest"], flags=re.I).split()
        name = target[0].strip('",').lower() if target else ""
        if name not in own:
            out.append(("a DELETE without WHERE" if m[3] else "TRUNCATE" if m[2] else f"DROP {m[1].upper()}", name))
    return out


def comment_end(sql: str, i: int) -> int:
    """Where the comment that begins at `i` ends. Comments of SQL stand inside each other."""
    depth = 0
    for m in re.finditer(r"/\*|\*/", sql[i:]):
        depth += 1 if m[0] == "/*" else -1
        if not depth:
            return i + m.end()
    return len(sql)


def statements(sql: str, inner: bool = False) -> list[list[str]]:
    """Each statement as its words: a plain one in capitals, a quoted name as `"name`, a text as `'`, the body between
    dollar signs as `$body`, and a command of psql that acts by itself as `\\copy`. One pass over the text."""
    out: list[list[str]] = [[]]
    i, ended = 0, True

    def after_rows(i: int) -> int:                                # the rows for a COPY are no SQL
        nonlocal ended
        rows = ROWS_END.search(sql, i) if ended else None
        ended = bool(rows)
        return rows.end() if rows else i

    while m := SQL_PIECE.search(sql, i):
        i = m.end()
        if m[0] == "/*":
            i = comment_end(sql, m.start())
        elif m["text"] is not None:
            out[-1].append("'" + m["text"].lstrip("eE")[1:-1].replace("''", "'"))
        elif m["name"] is not None:
            out[-1].append('"' + m["name"].lower())
        elif m["tag"] is not None:
            end = sql.find(m[0], i)
            if end < 0:                                           # no body, as in the parameter `$1$`
                continue
            out[-1].append("$" + sql[i:end])
            i = end + len(m[0])
        elif m["psql"] is not None:
            name = m["psql"].lower()
            if name == ";":
                out.append([])
                continue
            line = sql.find("\n", i)
            line = len(sql) if line < 0 else line
            if name in RUNS:
                out.append([])
            elif name == "gexec":
                out += [["\\GEXEC"], []]
            elif name == "copy" and not inner:
                told = [w for part in statements(sql[i:line], True) for w in part]
                out[-1:-1] = [["\\COPY", *told]]
                line = after_rows(line) if "STDIN" in told else line
            i = line
        elif m["word"]:
            named = out[-1][-1:] == ["."]                         # `x.update` is a name
            out[-1].append('"' + m["word"].lower() if named else m["word"].upper())
        elif m["sign"] == ";":
            done = out[-1]
            out.append([])
            if done[:1] == ["COPY"] and "STDIN" in done:
                i = after_rows(i)
        else:
            out[-1].append(m["sign"])
    return [w for w in out if w]


def things(words: list[str]) -> list[str]:
    """The names a statement begins with, in small letters, with their schema: `A.B, "c"`, each without its brackets."""
    names, i = [], 0
    while i < len(words) and words[i] in KINDS:
        i += 1
    while i < len(words) and words[i][0] not in "'$(),.":
        name = words[i].lstrip('"').lower()
        while words[i + 1:i + 2] == ["."] and i + 2 < len(words):
            i += 2
            name += "." + words[i].lstrip('"').lower()
        names.append(name)
        i += 1
        if words[i:i + 1] == ["("]:
            depth = 0
            while i < len(words):
                depth += (words[i] == "(") - (words[i] == ")")
                i += 1
                if not depth:
                    break
        if words[i:i + 1] != [","]:
            break
        i += 1
    return names


def changing(sql: str, own: set[str] | None = None, depth: int = 0) -> str | None:
    """The word of the first statement in the text that changes the database it runs in, or None. `own` is what the text
    made as temporary, which only its own connection sees."""
    own = set() if own is None else own
    for words in statements(sql.replace("\\$", "$")):           # in double quotes a shell wants `\$$` for `$$`
        if verb := change_of(words, own, depth):
            return verb
    return None


def change_of(words: list[str], own: set[str], depth: int) -> str | None:
    def kept(names: list[str]) -> bool:
        return not names or any(n not in own and not n.startswith("pg_temp.") for n in names)

    verb, rest = words[0], words[1:]
    if depth > MAX_DEPTH:
        return None
    if verb == "EXPLAIN":
        told = rest[:rest.index(")") + 1] if rest[:1] == ["("] and ")" in rest else list(itertools.takewhile({"ANALYZE", "ANALYSE", "VERBOSE"}.__contains__, rest))
        inner = rest[len(told):]
        runs = any(a in ("ANALYZE", "ANALYSE") and b not in ("FALSE", "OFF") for a, b in zip(told, [*told[1:], ""]))
        return change_of(inner, own, depth + 1) if inner and runs else None
    if verb == "PREPARE":
        return change_of(rest[rest.index("AS") + 1:], own, depth + 1) if "AS" in rest[:-1] else None
    if verb == "DO":
        body = next((w[1:] for w in rest if w[0] in "$'"), "")
        return verb if depth < MAX_DEPTH and any(written_in(w, own, True) for w in statements(body)) else None
    if verb in ALWAYS or verb == "\\GEXEC":
        return verb.lower() if verb[0] == "\\" else verb
    if verb in ("COPY", "\\COPY"):
        if rest[:1] == ["("]:
            return written_in(rest, own)
        into = "FROM" in rest and "TO" not in rest[:rest.index("FROM")]
        return verb.lstrip("\\") if into and kept(things(rest)) else None
    if verb == "ALTER" and "RENAME" in rest and not kept(things(rest)):
        if rest[rest.index("RENAME") + 1:][:1] == ["TO"]:
            own.update(w.lstrip('"').lower() for w in rest[-1:])
        return None
    if verb in ("UPDATE", "TRUNCATE", "ALTER", "DROP") or verb in ("INSERT", "MERGE") and rest[:1] == ["INTO"] or verb == "DELETE" and rest[:1] == ["FROM"]:
        return verb if kept(things(rest)) else None
    if verb == "CREATE":
        front = list(itertools.takewhile(lambda w: w in KINDS or w in ("TEMP", "TEMPORARY"), rest))
        if {"TEMP", "TEMPORARY"} & set(front):
            own.update(n.removeprefix("pg_temp.") for n in things(rest[len(front):])[:1])
            return None
        if "INDEX" in front:
            if "ON" not in rest or kept(things(rest[rest.index("ON") + 1:])[:1]):
                return verb
            own.update(things(rest[:rest.index("ON")]))
            return None
        return verb if kept(things(rest)[:1]) else None
    return written_in(words, own) if verb in ("WITH", "SELECT", "(") else None


def written_in(words: list[str], own: set[str], block: bool = False) -> str | None:
    """The same for a statement whose writing part does not stand first: behind a `WITH`, in a block, or a `SELECT ... INTO`.
    In a `block` an `INTO` fills a variable."""
    depth, verb = 0, words[0]
    for i, w in enumerate(words):
        depth += (w == "(") - (w == ")")
        before, after = words[i - 1] if i else "", words[i + 1:i + 2]
        names = None
        if before == "AS" or before == "COMMIT" and w == "DROP":  # `1 AS update` names a column, `ON COMMIT DROP` a habit
            continue
        if block and w == "CREATE" and after and after[0] in ("TEMP", "TEMPORARY"):
            own.update(things(words[i + 2:])[:1])
            continue
        if w in ("INSERT", "MERGE") and after == ["INTO"] or w == "DELETE" and after == ["FROM"]:
            names = things(words[i + 1:i + 12])[:1]
        elif w == "UPDATE" and before not in ("FOR", "DO") and "SET" in words[i + 1:i + 9]:
            names = things(words[i + 1:i + 9])[:1]
        elif w in ("TRUNCATE", "DROP", "ALTER", "CREATE", "EXECUTE") and verb not in ("WITH", "SELECT", "("):
            if w == "EXECUTE" and (before == "IN" or "INTO" in words[i:i + 40]) and not any(
                    x[0] in "'$" and CHANGES_IN_TEXT.match(x[1:]) for x in words[i:i + 40]):
                continue                                          # it reads a value, or the rows of a loop
            names = [] if w == "EXECUTE" else things(words[i + 1:])
        elif w == "INTO" and not block and not depth and verb in ("WITH", "SELECT") and before not in ("INSERT", "MERGE"):
            if after and after[0] in ("TEMP", "TEMPORARY"):
                own.update(things([x for x in words[i + 2:i + 6] if x != "TABLE"])[:1])
                continue
            names, w = things(words[i + 1:])[:1], "SELECT INTO"
        if names is not None and (not names or any(n not in own and not n.startswith("pg_temp.") for n in names)):
            return w
    return None


def text_of(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(MAX_SQL)
    except OSError:
        return ""


def options(program: str, args: list[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """([(option, its value)], the free words), read the way the database programs read their line. An option carries
    its name or, when it has none here, its letter."""
    valued, given, free, i = VALUED[program], [], [], 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            return given, free + args[i:]
        if a.startswith("--"):
            name, joined, value = a[2:].partition("=")
            if name in valued.values() and not joined:
                value, i = args[i] if i < len(args) else "", i + 1
            given.append((name, value))
        elif a.startswith("-") and len(a) > 1:
            for at, letter in enumerate(a[1:], 2):
                if letter in valued:                              # the rest of the word is its value, else the next word
                    value = a[at:]
                    if not value:
                        value, i = args[i] if i < len(args) else "", i + 1
                    given.append((valued[letter], value))
                    break
                given.append((letter, ""))
        else:
            free.append(a)
    return given, free


def database(name: str) -> str:
    """The database that a name, an address or a string of settings (`host=x dbname=y`) means, "" when it says none."""
    m = ADDRESS.match(name)
    if m:
        asked = re.search(r"(?:^|&)dbname=([^&]*)", m[3])
        return unquote(asked[1] if asked else m[2])
    if "=" in name:
        asked = re.search(r"(?:^|\s)dbname\s*=\s*(?:'([^']*)'|(\S+))", name)
        return (asked[1] or asked[2] or "") if asked else ""
    return name


def by_database(text: str, connected: str) -> list[tuple[str, str]]:
    """[(a database, the part of the text that runs in it)], beginning with the one psql is connected to."""
    out, start = [], 0
    for m in SWITCH.finditer(text):
        if m["to"] is None:
            continue
        out.append((connected, text[start:m.start()]))
        start = m.end()
        to = re.match(r"""\s*(?:"([^"]*)"|'([^']*)'|(.*=.*)|([^\s;]+))""", m["to"].rstrip(" ;"))
        name = next((g for g in to.groups() if g), "") if to else ""
        connected = connected if name in ("", "-") else database(name) or connected
    return [*out, (connected, text[start:])]


def emptying(cmd: dict, here: str, given: str, bases: list[dict]) -> str | None:
    """`given` is the text a pipe hands to this command, when the line holds it."""
    words = cmd["words"]
    program = os.path.basename(words[0])
    if program not in VALUED:
        return None
    opts, free = options(program, [commandline.expand(a, cmd["names"]) for a in words[1:]])
    last = dict(opts)
    acts = []                                                     # (what empties, its name in the statement, the database)
    if program == "psql":
        sql = [cmd["heredoc"] or "", given, *(v for o, v in opts if o == "command")]
        files = [*cmd["stdin"], *(os.path.join(here, v) for o, v in opts if o == "file")]
        if "dbname" not in last and free:
            last["dbname"], free = free[0], free[1:]
        said_by = {k: cmd["env"].get(k) or cmd["names"].get(k) or "" for k in ("PGDATABASE", "PGUSER")}
        # with no database named, psql takes the one that is called like the user
        connected = database(last.get("dbname", "")) or said_by["PGDATABASE"] or last.get("username") or said_by["PGUSER"]
        parts = by_database(";\n".join([*sql, *(text_of(f) for f in files)]), connected)
        acts = [(what, name, base) for base, part in parts for what, name in empties(part)]
    elif program == "dropdb":
        acts = [("dropdb", "", free[0] if free else "")]
    elif {"c", "clean"} & set(last):
        acts = [("pg_restore --clean", "", database(last.get("dbname", "")))]
    for base in bases:
        names = [str(n) for n in base.get("names") or []]
        what = next((w for w, name, at in acts if (name if w == "DROP DATABASE" else at) in names), None)
        if what:
            return said(f"{what} empties a database that is kept", base)
        if base.get("writes") is True and program == "psql":
            what = next((w for at, part in parts if at in names and (w := changing(part))), None)
            if what:
                return said(f"{what} changes a database that is not written to by hand", base)
    return None


# --- a push -------------------------------------------------------------------------------------------------------

def elsewhere(url: str) -> bool:
    """Whether a remote is on another machine. A folder on this disk is somebody's trial."""
    return bool(url) and not url.startswith(("/", ".", "~", "file:")) and ":" in url


def branch(ref: str) -> str:
    return ref.removeprefix("refs/heads/")


def answer(git: commandline.Git | None, *args: str) -> str:
    out = git.run(*args) if git else None
    return out.decode(errors="replace").strip() if out else ""


def pushing(inv: dict, names: dict, on: str | None, main: dict | None, force: dict | None, new: dict | None = None) -> str | None:
    """`on` is the branch an earlier command of the line changed to, or None. `new` is what the line says of a repository
    it makes itself ({"remotes": {name: address}, "read": whether it holds what the server has}), since git cannot answer yet."""
    args, i = [commandline.expand(a, names) for a in inv["args"]], 0
    options, plain, remote = [], [], ""
    while i < len(args):
        if args[i] in commandline.PUSH_WITH_VALUE - {"--signed"}:
            remote = args[i + 1] if args[i] == "--repo" and i + 1 < len(args) else remote
            i += 1
        else:
            (options if args[i].startswith("-") else plain).append(args[i])
        i += 1
    short = "".join(o[1:] for o in options if re.fullmatch(r"-[A-Za-z]+", o))
    if "n" in short or "--dry-run" in options:
        return None
    git = None if new else commandline.Git(inv["dir"], inv["globals"])
    remote, specs = (plain[0] if plain else remote), plain[1:]
    current = on or answer(git, "symbolic-ref", "--quiet", "--short", "HEAD")
    to = []                                                       # the branches this push writes
    if "--mirror" in options or "--all" in options or "--branches" in options:
        to = answer(git, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()
    elif specs:
        for s in specs:
            source, colon, target = s.lstrip("+").partition(":")
            to.append(branch(target if colon else current if source in ("HEAD", "@") else source))
    elif "--tags" not in options:
        aim = answer(git, "rev-parse", "--abbrev-ref", f"{current}@{{push}}") if current else ""
        remote, to = (remote or aim.partition("/")[0]), [aim.partition("/")[2] or current]
    remote = remote or "origin"
    url = remote if ":" in remote or "/" in remote else new["remotes"].get(remote, "") if new else answer(
        git, "remote", "get-url", "--push", remote)
    if not to or not elsewhere(url):
        return None
    if main:
        for b in to:
            if b in (main.get("branches") or ["main", "master"]) and (url == remote or (new["read"] if new else git.run(
                    "show-ref", "--verify", "--quiet", f"refs/remotes/{remote}/{b}") is not None)):
                return said("this changes the main branch of a repository directly", main)
    if force and ("f" in short or {"--force", "--mirror"} & set(options) or any(s.startswith("+") for s in specs)):
        return said("a forced push without a lease can take away work that somebody else has sent", force)
    return None


def makes(inv: dict, names: dict, main: dict | None) -> tuple[str, dict, str] | None:
    """(the folder, what `pushing` needs to know of it, its branch) for a `git init` or a `git clone`."""
    valued = CLONE_VALUED if inv["sub"] == "clone" else {"-b", "--initial-branch", "--template", "--separate-git-dir"}
    free, asked, args = [], {}, [commandline.expand(a, names) for a in inv["args"]]
    for before, a in zip([""] + args, args):
        if before in valued:
            asked[before] = a
        elif a.startswith("--") and "=" in a:
            asked[a.partition("=")[0]] = a.partition("=")[2]
        elif not a.startswith("-"):
            free.append(a)
    if inv["sub"] == "init":
        return os.path.join(inv["dir"], *free[:1]), {"remotes": {}, "read": False}, ""
    if not free:
        return None
    folder = free[1] if len(free) > 1 else re.sub(r"\.git$", "", re.split(r"[/:]", free[0].rstrip("/"))[-1])
    # a clone stands on the branch that others build on, unless the line asks for another one
    return (os.path.join(inv["dir"], folder), {"remotes": {asked.get("-o") or asked.get("--origin") or "origin": free[0]}, "read": True},
            asked.get("-b") or asked.get("--branch") or ((main or {}).get("branches") or ["main"])[0])


def changed_to(inv: dict, names: dict, new: dict | None = None) -> str | None:
    """The branch a `git checkout` or `git switch` leaves the folder on, or None when it changes none."""
    if inv["sub"] not in ("checkout", "switch") or "--" in inv["args"]:
        return None
    args = [commandline.expand(a, names) for a in inv["args"]]
    for i, a in enumerate(args[:-1]):
        if a in ("-b", "-B", "-c", "-C", "--create", "--force-create", "--orphan"):
            return args[i + 1]
    name = next((a for a in args if not a.startswith("-")), "")
    known = name and new or name and commandline.Git(inv["dir"], inv["globals"]).run("show-ref", "--verify", "--quiet", f"refs/heads/{name}") is not None
    return name if known else None


def unread_folder(words: list[str], names: dict) -> bool:
    """Whether `git -C` names a folder that nobody can read here."""
    return any(a == "-C" and re.search(r"[$`]", commandline.expand(b, names)) for a, b in zip(words, words[1:]))


# --- GitHub's own calls -------------------------------------------------------------------------------------------

def request(args: list[str], cmd: dict, here: str) -> tuple[str, str, dict[str, str]]:
    """(the method, the path, the fields) of a `gh api` call."""
    method, path, fields, body, i = "", "", {}, "", 0
    while i < len(args):
        flag, joined = args[i], None
        m = re.match(r"^(-[XfFH]|--(?:method|field|raw-field|input|header|jq|template|hostname|cache|preview))(?:=|(?<=^-[XfFH]))(.+)$", flag, re.S)
        if m:
            flag, joined = m.group(1), m.group(2)
        takes = flag in ("-X", "--method", "-f", "-F", "--field", "--raw-field", "--input", "-H", "--header", "-q", "--jq", "-t",
                         "--template", "--hostname", "--cache", "-p", "--preview")
        value = joined if joined is not None else args[i + 1] if takes and i + 1 < len(args) else ""
        if flag in ("-X", "--method"):
            method = value.upper()
        elif flag in ("-f", "-F", "--field", "--raw-field"):
            key, _eq, v = value.partition("=")
            fields[key] = v
        elif flag == "--input":
            body = cmd["heredoc"] or cmd.get("given") or "" if value == "-" else text_of(os.path.join(here, value))
            fields.setdefault("", "")
        elif not flag.startswith("-") and not path:
            path = flag
        i += 2 if takes and joined is None else 1
    try:
        more = json.loads(body) if body else {}
    except ValueError:
        more = {}
    if isinstance(more, dict):
        fields.update({str(k): json.dumps(v).strip('"') for k, v in more.items()})
    return method or ("POST" if fields else "GET"), path.partition("?")[0].strip("/"), fields


def github(cmd: dict, here: str, cfg: dict) -> str | None:
    args = [commandline.expand(a, cmd["names"]) for a in cmd["words"][1:]]
    public, delete, main = part(cfg, "public"), part(cfg, "delete_repository"), part(cfg, "main")
    if "--help" in args or args[1:] == ["-h"]:
        return None
    opens = said("this makes a repository public, and what was read there cannot be taken back", public) if public else None
    if args[:1] == ["repo"]:
        verb, flags, i = args[1] if len(args) > 1 else "", {}, 2
        while i < len(args):                                      # a description may hold any word, so it is no option
            name, joined, value = args[i].partition("=")
            takes = name in REPO_VALUED and not joined
            flags[name] = args[i + 1] if takes and i + 1 < len(args) else value
            i += 2 if takes else 1
        if verb == "edit" and flags.get("--visibility", "").lower() == "public":
            return opens
        if verb in ("create", "new") and flags.get("--public", "false").lower() in ("", "true", "1", "t"):
            return opens
        return said("this deletes a repository with its issues and its history", delete) if verb == "delete" and delete else None
    if args[:1] != ["api"]:
        return None
    method, path, fields = request(args[1:], cmd, here)
    if method == "GET":
        return None
    if delete and method == "DELETE" and re.fullmatch(r"repos/[^/]+/[^/]+", path):
        return said("this deletes a repository with its issues and its history", delete)
    makes = method == "POST" and re.fullmatch(r"user/repos|orgs/[^/]+/repos", path)
    if public and (makes or re.fullmatch(r"repos/[^/]+/[^/]+", path)):
        hidden = fields.get("private") == "true" or fields.get("visibility") in ("private", "internal")
        if fields.get("private") == "false" or fields.get("visibility") == "public" or (makes and not hidden):
            return opens
    names = (main or {}).get("branches") or ["main", "master"]
    ref = re.fullmatch(r"repos/[^/]+/[^/]+/git/refs/heads/(.+)", path)
    if main and ((re.match(r"repos/[^/]+/[^/]+/contents/", path) and fields.get("branch", names[0]) in names)
                 or (ref and ref.group(1) in names)
                 or (re.fullmatch(r"repos/[^/]+/[^/]+/merges", path) and fields.get("base") in names)):
        return said("this changes the main branch of a repository directly", main)
    return None


# --- the whole call -----------------------------------------------------------------------------------------------

def judge(command: str, cwd: str, cfg: dict, depth: int = 0) -> str | None:
    if depth > MAX_DEPTH or not WORTH.search(command):
        return None
    kept = keeping(cfg) if DELETES.search(command) else []
    bases, main, force = listed(cfg, "databases"), part(cfg, "main"), part(cfg, "force")
    given = loops(command)
    moves = [(at, w) for at, c in enumerate(commandline.parse(command))
             if (w := commandline.unwrap(c["words"])) and os.path.basename(w[0]) in ("cd", "pushd", "popd")]
    on: dict[str, str] = {}                                       # folder -> the branch the line changed it to
    made: dict[str, dict] = {}                                    # the folders the line makes a repository in, with their remotes
    text = ""                                                     # what the step in front of a pipe prints
    for cmd, here in commandline.steps(command, cwd):
        words, piped = cmd["words"], text if cmd["piped"] else ""
        text = cmd["said"] or ""
        cmd["given"] = piped
        inner = commandline.inner_line(cmd)
        if inner:
            why = judge(inner, here, cfg, depth + 1)
            if why:
                return why
        # a folder nobody can read here: what follows runs in some other place than `here`
        lost_track = any(at < cmd["at"] and (w[1:2] == ["-"] or re.search(r"[$`]", commandline.expand(" ".join(w[1:]), cmd["names"])))
                         for at, w in moves)
        program = os.path.basename(words[0])
        why = None
        if program in ("rm", "unlink", "find") and kept:
            why = deleting(words, None if lost_track else here, cmd["names"], given, kept)
        elif PYTHON.match(program) and kept:
            why = deleted_by_code(cmd, None if lost_track else here, kept)
        elif program in ("psql", "dropdb", "pg_restore"):
            why = emptying(cmd, here, piped, bases)
        elif program == "gh":
            why = github(cmd, here, cfg)
        elif program == "git" and (main or force) and not lost_track:
            inv = commandline.parse_git(words[1:], here, cmd["names"])
            if inv and not unread_folder(words, cmd["names"]):
                if inv["sub"] in ("init", "clone") and (it := makes(inv, cmd["names"], main)):
                    folder = os.path.normpath(it[0])
                    if folder not in made and not os.path.exists(os.path.join(folder, ".git")):
                        made[folder], on[folder] = it[1], it[2]
                    continue
                new = made.get(os.path.normpath(inv["dir"]))      # git would answer for a repository around this folder
                if new and inv["sub"] in ("fetch", "pull"):
                    new["read"] = True
                if new and inv["sub"] == "remote" and inv["args"][:1] in (["add"], ["set-url"]):
                    free = [commandline.expand(a, cmd["names"]) for before, a in zip(inv["args"], inv["args"][1:])
                            if not a.startswith("-") and before not in ("-t", "-m")]
                    new["remotes"].update([free[:2]] if len(free) > 1 else [])
                if inv["sub"] == "push":
                    why = pushing(inv, cmd["names"], on.get(os.path.normpath(inv["dir"])), main, force, new)
                else:
                    at = os.path.normpath(inv["dir"])
                    on[at] = changed_to(inv, cmd["names"], new) or on.get(at, "")
        if why:
            return why
    return None


def check(payload: dict, cfg: dict) -> str | None:
    """Why this tool call is refused, or None."""
    tool, given = str(payload.get("tool_name") or ""), payload.get("tool_input") or {}
    if tool == "Bash":
        return judge(str(given.get("command") or ""), str(payload.get("cwd") or os.getcwd()), cfg)
    main, public = part(cfg, "main"), part(cfg, "public")
    if main and BRANCH_TOOLS.match(tool) and branch(str(given.get("branch") or "")) in (main.get("branches") or ["main", "master"]):
        return said("this changes the main branch of a repository directly", main)
    if public and CREATE_TOOL.match(tool) and given.get("private") is not True:
        return said("this makes a repository that is public from its first minute", public)
    return None


@ending.ends
def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    payload = json.load(sys.stdin)
    cfg = settings(args)
    why = check(payload, cfg) if cfg else None
    if why:
        print(f"Blocked: {why}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
