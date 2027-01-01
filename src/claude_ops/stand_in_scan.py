"""stand_in_scan: before any test runs, find the fakes that cannot take a keyword a branch now passes.

It reads the source with ``ast`` and imports nothing. A stand-in of F is a lambda or a ``def`` of the test
file, set as ``x.F = v``, ``setattr(x, "F", v)`` (also through ``stand_in(real, v)``) or passed as ``F=v``.
Functions are matched by name, and a wrong finding costs more than a missed one. So the test file must
import the module of the call (or name it in quotes). A fake passed to a function of a known module meets only
a call by its bare name in that module. A call into another package (``subprocess.run``) or on an unknown
object (``box.run``) never meets a fake passed as ``run=``.
Only a test file whose text can hold a finding is parsed, so only such a file is reported as one that does not parse.
"""
from __future__ import annotations

import argparse
import ast
import builtins
import functools
import re
import subprocess
import sys
import unicodedata
import warnings
from collections import Counter, namedtuple
from pathlib import Path, PurePosixPath

TESTS = "tests/*_test.py,tests/test_*.py"
# Python 3.9 has no list of the standard library, so there the modules that tests replace most stand for it
_STDLIB = getattr(sys, "stdlib_module_names", {*sys.builtin_module_names, "os", "shutil", "subprocess", "types"})
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_IMPORTED = re.compile(r"""^\s*(?:from|import)\s[^(\n]*(?:\([^)]*\))?|["'][\w./-]+["']""", re.M)
_SCOPES = (*_FUNCTIONS, ast.Lambda)
_GAP = r"(?:[\s\\]|#[^\n]*\n)*"  # what may stand between two words of one statement
# a name where a stand-in can be set: `F=` after a dot, a bracket or a comma, x.F in a tuple, and a quoted argument
_SET = re.compile(rf"""[.(,](?={_GAP}(\w+)\b{_GAP}=(?!=))|\.(?={_GAP}(\w+)\b{_GAP}[,)])"""
                  rf"""|[(,](?={_GAP}[rRuU]?["'](\w+)["'])""")
# a quoted argument that its text does not show whole, as in "bu" "ild" or "\x62uild", which setattr would still take
_SPLIT = re.compile(rf"""[(,]{_GAP}[rRuU]?["']\w*(?:\\[xuUN0-7\n]|["']{_GAP}[rRuU]?["'])""")
# modules is empty when they cannot be told, and outside is true for a function of another package
Added = namedtuple("Added", "function modules outside keyword path line")
StandIn = namedtuple("StandIn", "line name function module passed fn")  # module is None when it cannot be told


class Finding(namedtuple("Finding", "test line stand_in function keyword source source_line")):
    def __str__(self) -> str:
        return (f'{self.test}:{self.line} the stand-in {self.stand_in} of {self.function} takes no '
                f'"{self.keyword}", which {self.source}:{self.source_line} now passes')


def _git(root, *args) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=60, check=False)
    if r.returncode:
        why = r.stderr.decode(errors="replace").strip() or f"exit {r.returncode}, no common commit?"
        raise RuntimeError(f"git {args[0]}: {why}")
    return r.stdout.decode(errors="surrogateescape")


def _parse(text: bytes) -> ast.Module | None:
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError):
        return None


@functools.lru_cache(maxsize=None)
def _own(path: str) -> str:
    file = PurePosixPath(path)
    return file.parent.name if file.stem == "__init__" else file.stem


def _imports(tree) -> dict:
    """{local name: the dotted name it stands for}, which starts with a dot for a relative import"""
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            package = "." * node.level + (f"{node.module}." if node.module else "")
            out.update({a.asname or a.name: package + a.name for a in node.names})
        elif isinstance(node, ast.Import):
            out.update({a.asname or a.name.split(".")[0]: a.name if a.asname else a.name.split(".")[0]
                        for a in node.names})
    return out


def _dotted(expr, imports: dict) -> list:
    """The parts of the full name of `a.b.c`, or [] when `a` is not imported."""
    first, *rest = ast.unparse(expr).split(".")
    return [*imports[first].split("."), *rest] if first in imports and all(p.isidentifier() for p in rest) else []


def _walk(tree):
    """(node, parent, the module and the functions around it, outermost first) for each node."""
    todo = [(tree, None, (tree,))]
    while todo:
        node, parent, scopes = todo.pop()
        yield node, parent, scopes
        inner = (*scopes, node) if isinstance(node, _SCOPES) else scopes
        todo += [(child, node, inner) for child in ast.iter_child_nodes(node)]


def _calls(tree, path: str, ours: set):
    """((function, keyword), modules, outside, line) for every keyword of every call, in the order of the lines."""
    imports, own, out = _imports(tree), _own(path), []
    top = {n.name for n in tree.body if isinstance(n, (*_FUNCTIONS, ast.ClassDef))}
    for node, _, scopes in _walk(tree):
        if not (isinstance(node, ast.Call) and node.keywords and isinstance(node.func, (ast.Name, ast.Attribute))):
            continue
        first = ast.unparse(node.func).split(".")[0]
        given = any(a.arg == first for s in scopes[1:] for a in ast.walk(s.args) if isinstance(a, ast.arg))
        full = [] if given else _dotted(node.func, imports)
        modules, outside = set(full[-2:-1]), bool(full) and (full[0] in _STDLIB or full[0] not in ours)
        if isinstance(node.func, ast.Name):  # it can be replaced where it is called, and where it is defined
            if given or full or first in top:
                modules.add(own)
            elif hasattr(builtins, first):
                modules, outside = {own, "builtins"}, True
            else:
                continue  # a local name, which no test can replace
        name = getattr(node.func, "attr", first)
        out += [((name, k.arg), frozenset(modules - {""}), outside, k.value.lineno) for k in node.keywords if k.arg]
    return sorted(out, key=lambda c: c[3])


def _is_test(path: str) -> bool:
    p = PurePosixPath(path)
    return p.match("test_*.py") or p.match("*_test.py") or p.name == "conftest.py" or "tests" in p.parts[:-1]


def added_keywords(root, base: str, skipped: list | None = None) -> list[Added]:
    """The keywords that the changed source files under `root` pass more often than at the merge base. A file
    that does not parse is added to `skipped`."""
    since = _git(root, "merge-base", "--end-of-options", base, "HEAD").strip()
    every = _git(root, "ls-files", "--full-name", "-co", "--exclude-standard", "-z", "--", ":/*.py")
    ours = {re.sub(r"\.py$", "", part) for part in re.split("[/\0]", every)}  # "" too, for a relative import
    new = _git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", "*.py").split("\0")
    names = dict.fromkeys(filter(None, new))  # {path: its name at the base, or None for a new file}
    changed = iter(_git(root, "diff", "--name-status", "-M", "--relative", "-z", since, "--", "*.py").split("\0"))
    for status in filter(None, changed):
        old = next(changed)
        names[next(changed) if status[0] == "R" else old] = None if status == "A" else old
    skipped, out = [] if skipped is None else skipped, {}
    for path, old in sorted(names.items()):
        if _is_test(path) or not (file := Path(root, path)).is_file():
            continue
        was = _git(root, "show", f"{since}:./{old}").encode(errors="surrogateescape") if old else b""
        trees = _parse(was), _parse(file.read_bytes())
        if None in trees:
            skipped += [path]
            continue
        before, calls = (_calls(tree, path, ours) for tree in trees)
        had, has = (Counter(k for pair, m, *_ in c for k in (pair, (pair, m))) for c in (before, calls))
        for pair, modules, outside, line in calls:
            if has[pair] > had[pair] and has[pair, modules] > had[pair, modules]:
                out.setdefault((path, pair, modules), Added(pair[0], modules, outside, pair[1], path, line))
    return list(out.values())


def stand_ins(test_file) -> list[StandIn] | None:
    """The stand-ins a test file sets, or None when the file does not parse."""
    if (tree := _parse(Path(test_file).read_bytes())) is None:
        return None
    imports, out, bound = _imports(tree), [], {}  # bound is {(scope, name): [(line, its def or None)]}
    for node, parent, scopes in _walk(tree):
        if isinstance(node, _FUNCTIONS) and not isinstance(parent, ast.ClassDef):
            bound.setdefault((scopes[-1], node.name), []).append((node.lineno, node))
        elif isinstance(node, ast.arg) or isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.setdefault((scopes[-1], getattr(node, "arg", "") or node.id), []).append((node.lineno, None))

    def home_of(expr):  # of x.subprocess the last part tells enough, whatever x is
        last = getattr(expr, "attr", "")
        return _dotted(expr, imports) or ([last] if last in _STDLIB else [])

    def add(function, home, value, scopes, passed=False):
        if isinstance(value, ast.Call) and ast.unparse(value.func).split(".")[-1] == "stand_in" and value.args:
            value = value.args[-1]
        fn, name, module = value, "lambda", home[-1] if home and not (passed and home[0] in _STDLIB) else None
        if isinstance(value, ast.Name):  # the nearest one above the use, in the nearest function that has one
            name = value.id
            seen = next((bound[s, name] for s in reversed(scopes) if (s, name) in bound), [(0, None)])
            fn = max([b for b in seen if b[0] <= value.lineno] or seen, key=lambda b: b[0])[1]
        if isinstance(fn, _SCOPES) and not getattr(fn, "decorator_list", None):
            out.append(StandIn(value.lineno, name, function, module, passed, fn))

    for node, _, scopes in _walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                both = isinstance(t, ast.Tuple) and isinstance(node.value, ast.Tuple)  # x.F, x.G = f, g
                for one, v in zip(t.elts, node.value.elts) if both else [(t, node.value)]:
                    if isinstance(one, ast.Attribute):
                        add(one.attr, home_of(one.value), v, scopes)
        elif isinstance(node, ast.Call):
            a, called = node.args, ast.unparse(node.func).split(".")[-1]
            if called == "setattr" and len(a) >= 3 and isinstance(getattr(a[1], "value", None), str):
                add(a[1].value, home_of(a[0]), a[2], scopes)
            for k in (k for k in node.keywords if k.arg):
                add(k.arg, _dotted(node.func, imports)[:-1], k.value, scopes, passed=True)
    return sorted(out, key=lambda s: s.line)


def _meets(s: StandIn, a: Added) -> bool:
    """Whether the call can reach the stand-in, as far as the names tell."""
    if s.passed:
        return not a.outside and (bool(a.modules) if s.module is None else s.module == _own(a.path) in a.modules)
    if not a.modules:  # a method of an unknown object, so the stand-in is set on an object or on a class
        return s.module is None or s.module[:1].isupper()
    return s.module in a.modules or s.module is None and not a.outside


def _wanted(text: str, added: list) -> list:
    """The added keywords that a test file with this text can have a finding for, told without parsing it."""
    modules = set(re.findall(r"\w+", " ".join(_IMPORTED.findall(text))))
    plain = text if text.isascii() else unicodedata.normalize("NFKC", text)  # Python reads names in this form
    quoted = "setattr" in plain
    if "\ufffd" in plain or quoted and _SPLIT.search(plain):  # a name can be there that the text does not show
        return [a for a in added if _own(a.path) in modules]
    names = {bare or in_tuple or quoted and text for bare, in_tuple, text in _SET.findall(plain)}
    # \w does not know every letter that a name can have, so a name beyond ASCII only has to be somewhere in the text
    shown = {n for n in {a.function for a in added} if n in names or not n.isascii() and n in plain}
    return [a for a in added if a.function in shown and _own(a.path) in modules]


def scan(root, base: str, tests: str = TESTS, skipped: list | None = None) -> list[Finding]:
    """One finding for each stand-in and keyword it cannot take, over every test file the globs match."""
    root, skipped, found = Path(root), [] if skipped is None else skipped, {}
    files = {f.relative_to(root).as_posix(): f for g in tests.split(",") if g for f in root.glob(g) if f.is_file()}
    added = [a for a in added_keywords(root, base, skipped) if a.path not in files]
    if not files:
        raise RuntimeError(f"no test file matches {tests}")
    for test, file in sorted(files.items()):
        if not (wanted := _wanted(file.read_text(encoding="utf-8", errors="replace"), added)):
            continue
        if (stands := stand_ins(file)) is None:
            skipped.append(test)
        for s, a in ((s, a) for s in stands or [] for a in wanted if s.function == a.function):
            takes = s.fn.args.kwarg or a.keyword in {p.arg for p in (*s.fn.args.args, *s.fn.args.kwonlyargs)}
            if _meets(s, a) and not takes:
                found.setdefault((test, s.line, s.function, a.keyword),
                                 Finding(test, s.line, s.name, s.function, a.keyword, a.path, a.line))
    return list(found.values())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="stand_in_scan", description=__doc__.split("\n")[0])
    ap.add_argument("--base", required=True, help="the git ref the branch is compared with")
    ap.add_argument("--root", default=".", help="the folder to scan (default: the current one)")
    ap.add_argument("--tests", action="append", help=f"a glob of test files under the root (default: {TESTS})")
    a = ap.parse_args(argv)
    warnings.simplefilter("ignore", SyntaxWarning)  # what the scanned files would print
    skipped: list = []
    try:
        found = scan(a.root, a.base, ",".join(a.tests or [TESTS]), skipped)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
        print(f"stand_in_scan: could not run: {e}", file=sys.stderr)
        return 2
    print("".join(f"{f}\n" for f in found), end="")
    if skipped:
        print(f"stand_in_scan: skipped {len(skipped)} file(s) that do not parse: {', '.join(skipped)}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
