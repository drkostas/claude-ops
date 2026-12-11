"""package_coverage.py — whether a project uses what its packages export, and runs their newest versions.

A project that depends on packages of its own drifts from them in two quiet ways. A package gains a
function the project never wires in, and a package publishes a version the project does not run.
No test fails for either. This reads both from the files and fails when either happens.

    claude-ops package-coverage exports     # exit 1 when an export is neither used nor reviewed
    claude-ops package-coverage versions    # exit 1 when a pin is behind the newest published version

Both read a config file, `.package-coverage.json` by default, in the project's root:

    {
      "packages": ["left-pad", "my-engine"],
      "manifests": ["web/package.json", "app/package.json"],
      "search": ["web", "app"],
      "exclude": ["*.test.ts"],
      "unneeded": {
        "my-engine": {"debugDump": "a developer tool, the project has no debug screen"}
      }
    }

`exports` reads each package's exported names from the type files of its installed copy beside each
manifest that depends on it (`<manifest folder>/node_modules/<package>`). The entry points come from
the `exports` field of the package's package.json, else `types` or `typings`, else `main`, and the
reading follows `export { ... } from` and `export * from` through the package's own .d.ts files. It
then searches the source files under `search` (skipping node_modules, build output and `exclude`)
for each name, counting a file only when it imports the package, directly or through a project
file that re-exports all of it (`export * from "pkg"`, found through relative imports and the
`paths` of the nearest tsconfig.json). A value export (a function, a constant, a class, an enum,
a namespace) that no such file names and that `unneeded` does not list is uncovered. Type-only exports are counted and left out unless `"types": true`, because a type
usually follows the value that uses it. A reviewed entry whose export no longer exists, or which a
file now uses, is reported too, so the list only shrinks. An installed copy whose version is not
the one the lockfile beside its manifest names is refused, because its exports would be the wrong
ones.

`versions` compares each pin of a named package in the manifests with the newest published
version. A semver range is compared through the npm registry, and a GitHub release tarball URL
(`https://github.com/owner/name/releases/download/<tag>/<file>`) through the newest release of that
repository whose tag has the same prefix, so a repository releasing several packages under
`core-v1.2.0` and `cli-v0.3.0` is compared within one prefix. The version the project runs is the
one its lockfile names, else the one the pin names. A pin of another kind, or an answer that could
not be read, is unknown and never current.

Exit status: 0 when everything is covered or current, 1 when something is uncovered, stale or
behind, 2 when the config or an installed copy cannot be read, and 3 (versions only) when nothing
is behind but something is unknown.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

CONFIG_NAME = ".package-coverage.json"

#: folder names never searched for usage: installed packages, build output and tool caches
SKIP_DIRS = {"node_modules", ".git", ".next", "dist", "build", "out", "coverage", ".expo",
             ".turbo", ".vercel", ".cache", ".output", ".svelte-kit", "__pycache__"}

#: source files searched for usage
SOURCE_SUFFIXES = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte"}

#: the dependency fields of a package.json a pin is read from
DEP_FIELDS = ("dependencies", "devDependencies", "optionalDependencies")

IDENT = r"[A-Za-z_$][\w$]*"
_IDENT_RE = re.compile(IDENT)
_SEMVER = r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?"
_SEMVER_RE = re.compile(r"^v?" + _SEMVER + r"$")
_TAG_RE = re.compile(r"^(.*?)(" + r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?" + r")$")
_RELEASE_URL = re.compile(r"^https://github\.com/([^/\s]+)/([^/\s]+)/releases/download/([^/\s]+)/[^/\s]+$")

VALUE, TYPE, UNKNOWN = "value", "type", "unknown"
Fetch = Callable[[str], Any]


class CoverageError(Exception):
    """The config, a manifest or an installed copy cannot be read (exit 2)."""


# ---------------------------------------------------------------------------------------------
# Reading a TypeScript declaration file

def scan(text: str) -> Tuple[str, List[int]]:
    """Return the text with comments blanked out (same length, so positions stay) and the
    positions of the words that can start a top-level statement, outside any brace.

    Strings and template literals are kept, so module names after `from` stay readable, and
    their braces do not count. A quoted string ends at a line break, so a stray quote in text
    that is not code (an apostrophe in JSX text) spoils one line at most."""
    out = list(text)
    starts: List[int] = []
    n = len(text)
    i = 0
    depth = 0
    templates: List[int] = []   # the brace depth each open `${` of a template literal returns to
    prev_word = False
    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
            prev_word = False
            continue
        if c == "/" and nxt == "*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
            prev_word = False
            continue
        if c in "'\"":
            j = i + 1
            while j < n and text[j] != c and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            i = j + 1
            prev_word = False
            continue
        if c == "`":
            i = _skip_template(text, i + 1, templates, depth)
            prev_word = False
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            if templates and templates[-1] == depth:
                templates.pop()
                i = _skip_template(text, i + 1, templates, depth)
                prev_word = False
                continue
            depth = max(0, depth - 1)
        word = c.isalnum() or c in "_$"
        if word and not prev_word and depth == 0 and (i == 0 or text[i - 1] != "."):
            starts.append(i)
        prev_word = word
        i += 1
    return "".join(out), starts


def _skip_template(text: str, i: int, templates: List[int], depth: int) -> int:
    """Move past a template literal's text from `i`, stopping after its closing backtick or
    after a `${`, whose closing brace scan() then reads as the template going on."""
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "`":
            return i + 1
        if c == "$" and i + 1 < n and text[i + 1] == "{":
            templates.append(depth)
            return i + 2
        i += 1
    return n


_EXPORT_DECL = re.compile(
    r"export\s+(?:declare\s+)?(?:default\s+)?(?:abstract\s+)?(?:async\s+)?"
    r"(function\*?|class|const\s+enum|enum|namespace|module|const|let|var|interface|type)\s+(" + IDENT + ")")
_EXPORT_CLAUSE = re.compile(r"export\s+(type\s+)?\{([^}]*)\}(?:\s*from\s*([\"'])([^\"'\n]+)\3)?")
_EXPORT_STAR = re.compile(r"export\s+(type\s+)?\*(?:\s+as\s+(" + IDENT + r"))?\s+from\s*([\"'])([^\"'\n]+)\3")
_EXPORT_DEFAULT = re.compile(r"export\s+default\b")
_EXPORT_ASSIGN = re.compile(r"export\s*=")
_LOCAL_DECL = re.compile(
    r"(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?"
    r"(function\*?|class|const\s+enum|enum|namespace|module|const|let|var|interface|type)\s+(" + IDENT + ")")
_IMPORT = re.compile(r"import\s+(type\s+)?([^\"';]*?)\s+from\s*([\"'])([^\"'\n]+)\3")

_TYPE_KEYWORDS = {"interface", "type"}


def _decl_kind(keyword: str) -> str:
    return TYPE if keyword in _TYPE_KEYWORDS else VALUE


def _merge(found: Dict[str, Tuple[str, str]], name: str, kind: str, where: str) -> None:
    """A name declared both as a type and a value (a class, or an interface beside a constant)
    is a value."""
    old = found.get(name)
    if old is None or (old[0] != VALUE and kind == VALUE) or (old[0] == UNKNOWN and kind == TYPE):
        found[name] = (kind, where)


def _declarators(code: str, pos: int) -> List[str]:
    """The names of `a: A, b: B;` from `pos`, just after its const, let or var: a name starts the
    statement and each comma outside brackets, and the statement ends at its semicolon."""
    names: List[str] = []
    depth = 0
    expect = True
    i, n = pos, len(code)
    while i < n:
        c = code[i]
        if expect:
            if c.isspace():
                i += 1
                continue
            m = _IDENT_RE.match(code, i)
            if not m:
                break   # a destructuring pattern, which a declaration file does not hold
            names.append(m.group(0))
            expect = False
            i = m.end()
            continue
        if c in "([{<":
            depth += 1
        elif c in ")]}" or (c == ">" and code[i - 1] != "="):
            depth -= 1
            if depth < 0:
                break
        elif depth == 0 and c == ",":
            expect = True
        elif depth == 0 and c == ";":
            break
        i += 1
    return names


class Declarations:
    """The exported names of the .d.ts files of one installed package, each with its kind
    (value, type, or unknown when the reading could not tell) and the file declaring it."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self._cache: Dict[Path, Dict[str, Tuple[str, str]]] = {}
        self._busy: set = set()
        self.notes: List[str] = []

    def rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.root))
        except ValueError:
            return str(path)

    def resolve(self, spec: str, base: Path) -> Optional[Path]:
        """The declaration file a relative module name in `base` points at, or None."""
        if not spec.startswith("."):
            return None
        target = (base.parent / spec)
        s = str(target)
        cands: List[str] = []
        for js, dts in ((".js", ".d.ts"), (".jsx", ".d.ts"), (".mjs", ".d.mts"), (".cjs", ".d.cts")):
            if s.endswith(js):
                cands.append(s[: -len(js)] + dts)
        if s.endswith((".d.ts", ".d.mts", ".d.cts", ".ts", ".tsx")):
            cands.append(s)
        cands += [s + ".d.ts", s + ".d.mts", s + ".d.cts", s + ".ts", s + ".tsx",
                  os.path.join(s, "index.d.ts"), os.path.join(s, "index.ts")]
        for c in cands:
            p = Path(c)
            if p.is_file():
                return p.resolve()
        return None

    def of(self, path: Path) -> Dict[str, Tuple[str, str]]:
        """Every name the file exports: {name: (kind, file)}."""
        path = path.resolve()
        if path in self._cache:
            return self._cache[path]
        if path in self._busy:
            return {}
        self._busy.add(path)
        try:
            found = self._read(path)
        finally:
            self._busy.discard(path)
        self._cache[path] = found
        return found

    def _read(self, path: Path) -> Dict[str, Tuple[str, str]]:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            self.notes.append(f"{self.rel(path)} could not be read ({e.strerror})")
            return {}
        code, starts = scan(text)
        where = self.rel(path)
        local: Dict[str, str] = {}
        imported: Dict[str, Tuple[str, str]] = {}   # local name -> (module, name there; "*" for a namespace)
        for s in starts:
            m = _LOCAL_DECL.match(code, s)
            if m and (s == 0 or not code[s - 1].isalnum()):
                kw = m.group(1).split()[0] if m.group(1).startswith("const ") else m.group(1)
                kind = _decl_kind(kw)
                if local.get(m.group(2)) != VALUE:
                    local[m.group(2)] = kind
            m = _IMPORT.match(code, s)
            if m:
                self._read_import(m.group(2), m.group(4), imported, bool(m.group(1)))
        found: Dict[str, Tuple[str, str]] = {}
        for s in starts:
            if not code.startswith("export", s):
                continue
            m = _EXPORT_STAR.match(code, s)
            if m:
                if m.group(2):
                    _merge(found, m.group(2), TYPE if m.group(1) else VALUE, where)
                    continue
                target = self.resolve(m.group(4), path)
                if target is None:
                    self.notes.append(f"{where} re-exports everything from {m.group(4)}, which was not followed")
                    continue
                for name, (kind, w) in self.of(target).items():
                    if name != "default":
                        _merge(found, name, TYPE if m.group(1) else kind, w)
                continue
            m = _EXPORT_CLAUSE.match(code, s)
            if m:
                self._read_clause(m, path, where, local, imported, found)
                continue
            m = _EXPORT_DECL.match(code, s)
            if m:
                kw = m.group(1)
                if kw in ("const", "let", "var"):
                    for name in _declarators(code, m.start(2)) or [m.group(2)]:
                        _merge(found, name, VALUE, where)
                elif _EXPORT_DEFAULT.match(code, s):
                    _merge(found, "default", _decl_kind(kw.split()[0]), where)
                else:
                    _merge(found, m.group(2), _decl_kind(kw.split()[0]), where)
                continue
            if _EXPORT_DEFAULT.match(code, s):
                _merge(found, "default", VALUE, where)
                continue
            if _EXPORT_ASSIGN.match(code, s):
                self.notes.append(f"{where} uses `export =`, whose names are not read")
        return found

    def _read_import(self, clause: str, spec: str, imported: Dict[str, Tuple[str, str]], type_only: bool) -> None:
        clause = clause.strip()
        m = re.match(r"\*\s*as\s+(" + IDENT + ")", clause)
        if m:
            imported[m.group(1)] = (spec, "*")
            return
        m = re.match(r"(" + IDENT + r")\s*(?:,|$)", clause)
        if m and m.group(1) != "type":
            imported[m.group(1)] = (spec, "default")
        b = re.search(r"\{([^}]*)\}", clause)
        if b:
            for part in b.group(1).split(","):
                part = re.sub(r"^\s*type\s+", "", part).strip()
                if not part:
                    continue
                pair = re.split(r"\s+as\s+", part)
                imported[pair[-1].strip()] = (spec, pair[0].strip())

    def _read_clause(self, m, path: Path, where: str, local: Dict[str, str],
                     imported: Dict[str, Tuple[str, str]], found: Dict[str, Tuple[str, str]]) -> None:
        type_clause = bool(m.group(1))
        spec = m.group(4)
        target = self.resolve(spec, path) if spec else None
        if spec and target is None and not type_clause:
            self.notes.append(f"{where} re-exports from {spec}, which was not followed")
        for part in m.group(2).split(","):
            part = part.strip()
            if not part:
                continue
            type_item = False
            if re.match(r"type\s+" + IDENT, part):
                type_item = True
                part = part[4:].strip()
            pair = re.split(r"\s+as\s+", part)
            name_there, name_here = pair[0].strip(), pair[-1].strip()
            if type_clause or type_item:
                _merge(found, name_here, TYPE, where)
                continue
            if spec:
                if target is None:
                    _merge(found, name_here, UNKNOWN, where)
                    continue
                kind, w = self.of(target).get(name_there, (UNKNOWN, self.rel(target)))
                _merge(found, name_here, kind, w)
                continue
            if name_there in local:
                _merge(found, name_here, local[name_there], where)
            elif name_there in imported:
                mod, there = imported[name_there]
                t = self.resolve(mod, path)
                if there == "*":
                    _merge(found, name_here, VALUE, where)
                elif t is None:
                    _merge(found, name_here, UNKNOWN, where)
                else:
                    kind, w = self.of(t).get(there, (UNKNOWN, self.rel(t)))
                    _merge(found, name_here, kind, w)
            else:
                _merge(found, name_here, UNKNOWN, where)


# ---------------------------------------------------------------------------------------------
# A package's entry points

def _types_for(target: Any) -> Optional[str]:
    """The types file a conditional `exports` target points at, or the JavaScript file whose
    declaration file stands beside it."""
    if isinstance(target, str):
        return target
    if isinstance(target, list):
        for t in target:
            r = _types_for(t)
            if r:
                return r
        return None
    if isinstance(target, dict):
        if "types" in target:
            r = _types_for(target["types"])
            if r:
                return r
        for key in ("import", "require", "node", "module", "default"):
            if key in target:
                r = _types_for(target[key])
                if r:
                    return r
        for key, val in target.items():
            if not key.startswith(".") and key not in ("types",):
                r = _types_for(val)
                if r:
                    return r
    return None


def _as_declaration(rel: str) -> str:
    for js, dts in ((".mjs", ".d.mts"), (".cjs", ".d.cts"), (".jsx", ".d.ts"), (".js", ".d.ts")):
        if rel.endswith(js) and not rel.endswith(dts):
            return rel[: -len(js)] + dts
    return rel


def entry_files(pkg_dir: Path) -> Tuple[List[Path], List[str]]:
    """The declaration files a package's package.json makes importable, and notes on what was
    left out (a subpath whose target is not code, or a pattern that matched nothing)."""
    meta = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8"))
    notes: List[str] = []
    targets: List[str] = []
    exp = meta.get("exports")
    if exp is not None:
        if isinstance(exp, (str, list)) or (isinstance(exp, dict) and not any(k.startswith(".") for k in exp)):
            exp = {".": exp}
        for sub, target in exp.items():
            t = _types_for(target)
            if not t:
                continue
            t = _as_declaration(t)
            if not t.endswith((".d.ts", ".d.mts", ".d.cts", ".ts", ".tsx")):
                if t.endswith((".json", ".css", ".wasm", ".node")):
                    continue
                notes.append(f"subpath {sub} points at {t}, which is not a declaration file")
                continue
            if "*" in t:
                pattern = re.compile("^" + re.escape(t.lstrip("./")).replace(r"\*", ".+") + "$")
                hits = [p for p in sorted(pkg_dir.rglob("*")) if p.is_file() and "node_modules" not in p.relative_to(pkg_dir).parts
                        and pattern.match(str(p.relative_to(pkg_dir)))]
                if not hits:
                    notes.append(f"subpath {sub} ({t}) matched no file")
                targets += [str(p.relative_to(pkg_dir)) for p in hits]
                continue
            targets.append(t)
    else:
        t = meta.get("types") or meta.get("typings")
        if not t and meta.get("main"):
            t = _as_declaration(meta["main"])
        targets.append(t or "index.d.ts")
    files: List[Path] = []
    for t in targets:
        p = (pkg_dir / t).resolve()
        if p.is_file():
            if p not in files:
                files.append(p)
        else:
            notes.append(f"{t} is named by package.json and does not exist")
    return files, notes


def package_exports(pkg_dir: Path) -> Dict[str, Any]:
    """Every name a package's entry points export, with its kind and file."""
    files, notes = entry_files(pkg_dir)
    decl = Declarations(pkg_dir)
    names: Dict[str, Tuple[str, str]] = {}
    for f in files:
        for name, (kind, where) in decl.of(f).items():
            _merge(names, name, kind, where)
    return {"entries": [decl.rel(f) for f in files], "names": names, "notes": notes + decl.notes}


# ---------------------------------------------------------------------------------------------
# The config and the manifests

def load_config(path: Path) -> Dict[str, Any]:
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CoverageError(f"no config file at {path}")
    except json.JSONDecodeError as e:
        raise CoverageError(f"{path} is not JSON ({e})")
    if not isinstance(cfg, dict):
        raise CoverageError(f"{path} must hold an object")
    for key in ("packages", "manifests"):
        if not isinstance(cfg.get(key), list) or not cfg[key] or not all(isinstance(x, str) for x in cfg[key]):
            raise CoverageError(f"{path} needs `{key}`, a list of names")
    for key in ("search", "exclude"):
        if key in cfg and (not isinstance(cfg[key], list) or not all(isinstance(x, str) for x in cfg[key])):
            raise CoverageError(f"`{key}` in {path} must be a list of strings")
    unneeded = cfg.get("unneeded", {})
    if not isinstance(unneeded, dict):
        raise CoverageError(f"`unneeded` in {path} must map a package to {{export: reason}}")
    for pkg, entries in unneeded.items():
        if pkg not in cfg["packages"]:
            raise CoverageError(f"`unneeded` names {pkg}, which is not in `packages`")
        if not isinstance(entries, dict):
            raise CoverageError(f"`unneeded.{pkg}` must map an export to the reason it is not needed")
        for name, reason in entries.items():
            if not isinstance(reason, str) or not reason.strip():
                raise CoverageError(f"`unneeded.{pkg}.{name}` has no reason")
    return cfg


def read_manifest(root: Path, rel: str) -> Dict[str, Any]:
    p = root / rel
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CoverageError(f"manifest {rel} does not exist")
    except json.JSONDecodeError as e:
        raise CoverageError(f"manifest {rel} is not JSON ({e})")


def pin_of(manifest: Dict[str, Any], pkg: str) -> Optional[str]:
    for field in DEP_FIELDS:
        spec = (manifest.get(field) or {}).get(pkg)
        if spec:
            return spec
    return None


def locked_version(root: Path, manifest_rel: str, pkg: str) -> Optional[str]:
    """The version the lockfile beside a manifest installs for a package, if there is one."""
    lock = (root / manifest_rel).parent / "package-lock.json"
    if not lock.is_file():
        return None
    try:
        data = json.loads(lock.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    entry = (data.get("packages") or {}).get(f"node_modules/{pkg}") or (data.get("dependencies") or {}).get(pkg)
    return entry.get("version") if isinstance(entry, dict) else None


# ---------------------------------------------------------------------------------------------
# Usage in the project's source

def source_files(root: Path, folders: Iterable[str], exclude: Iterable[str]) -> List[Path]:
    exclude = list(exclude)
    out: List[Path] = []
    for folder in folders:
        base = root / folder
        if base.is_file():
            out.append(base)
            continue
        if not base.is_dir():
            raise CoverageError(f"search folder {folder} does not exist")
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for f in sorted(filenames):
                p = Path(dirpath) / f
                if p.suffix not in SOURCE_SUFFIXES or f.endswith((".d.ts", ".d.mts", ".d.cts")):
                    continue
                rel = str(p.relative_to(root))
                if any(fnmatch.fnmatch(rel, pat) for pat in exclude):
                    continue
                out.append(p)
    return out


_SPEC = re.compile(r"(?:\bfrom\s*|\bimport\s*\(\s*|\brequire\s*\(\s*|\bimport\s+|\.mock\(\s*)([\"'])([^\"'\n]+)\1")
_STAR = re.compile(r"\bexport\s+(?:type\s+)?\*\s*(?:as\s+" + IDENT + r"\s+)?from\s*([\"'])([^\"'\n]+)\1")
_CODE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")


def _default_import_re(pkg: str):
    q = re.escape(pkg)
    return re.compile(r"\bimport\s+(?:type\s+)?" + IDENT + r"\s*(?:,|from)[^;]*?([\"'])" + q + r"(?:/[^\"'\n]*)?\1")


def _names_package(spec: str, pkg: str) -> bool:
    return spec == pkg or spec.startswith(pkg + "/")


def _loose_json(text: str) -> Any:
    """A tsconfig.json, which may hold comments and trailing commas."""
    code, _ = scan(text)
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", code))


class ProjectResolver:
    """Where an import in a project file points: a relative path, or an alias of the `paths` in
    the nearest tsconfig.json or jsconfig.json above the file (following a relative `extends`)."""

    def __init__(self, root: Path):
        self.root = root
        self._configs: Dict[Path, Optional[Tuple[Path, Dict[str, List[str]]]]] = {}

    def _read_config(self, path: Path, depth: int = 0) -> Tuple[Optional[Path], Dict[str, List[str]]]:
        try:
            data = _loose_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, {}
        opts = data.get("compilerOptions") or {}
        base, paths = None, {}
        ext = data.get("extends")
        if isinstance(ext, str) and ext.startswith(".") and depth < 5:
            target = (path.parent / ext)
            target = target if target.suffix == ".json" else target.with_name(target.name + ".json")
            base, paths = self._read_config(target, depth + 1)
        if "baseUrl" in opts:
            base = (path.parent / opts["baseUrl"]).resolve()
        if isinstance(opts.get("paths"), dict):
            paths = {k: v for k, v in opts["paths"].items() if isinstance(v, list)}
            base = base or path.parent.resolve()
        return base, paths

    def config_for(self, folder: Path) -> Optional[Tuple[Path, Dict[str, List[str]]]]:
        if folder in self._configs:
            return self._configs[folder]
        found = None
        for name in ("tsconfig.json", "jsconfig.json"):
            if (folder / name).is_file():
                base, paths = self._read_config(folder / name)
                found = (base or folder.resolve(), paths)
                break
        if found is None and folder != self.root and self.root in folder.parents:
            found = self.config_for(folder.parent)
        self._configs[folder] = found
        return found

    @staticmethod
    def _file(target: Path) -> Optional[Path]:
        s = str(target)
        cands = [s] if target.suffix in _CODE_SUFFIXES else []
        if target.suffix in (".js", ".jsx", ".mjs", ".cjs"):
            stem = s[: -len(target.suffix)]
            cands += [stem + ".ts", stem + ".tsx", stem + ".mts", stem + ".cts"]
        cands += [s + x for x in _CODE_SUFFIXES] + [os.path.join(s, "index" + x) for x in _CODE_SUFFIXES]
        for c in cands:
            p = Path(c)
            if p.is_file():
                return p.resolve()
        return None

    def resolve(self, spec: str, importer: Path) -> Optional[Path]:
        if spec.startswith("."):
            return self._file(importer.parent / spec)
        cfg = self.config_for(importer.parent)
        if not cfg:
            return None
        base, paths = cfg
        for pattern, subs in paths.items():
            if "*" in pattern:
                head, _, tail = pattern.partition("*")
                if not (spec.startswith(head) and spec.endswith(tail) and len(spec) >= len(head) + len(tail)):
                    continue
                middle = spec[len(head): len(spec) - len(tail)]
            elif spec != pattern:
                continue
            else:
                middle = ""
            for sub in subs:
                hit = self._file(base / sub.replace("*", middle))
                if hit:
                    return hit
        return None


def usage(root: Path, files: List[Path], packages: List[str]) -> Dict[str, Dict[str, Any]]:
    """For each package, the identifiers named in the project files that import it, each with
    the first such file. A file that imports a project file which re-exports everything of the
    package (`export * from "pkg"`) imports the package too, so a local barrel hides nothing."""
    resolver = ProjectResolver(root.resolve())
    defaults = {pkg: _default_import_re(pkg) for pkg in packages}
    parsed: Dict[Path, Tuple[str, set, List[str], List[str]]] = {}
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        code, _ = scan(text)
        specs = [m.group(2) for m in _SPEC.finditer(code)]
        stars = [m.group(2) for m in _STAR.finditer(code)]
        parsed[f.resolve()] = (code, set(_IDENT_RE.findall(code)), specs, stars)
    resolved: Dict[Tuple[Path, str], Optional[Path]] = {}

    def target(f: Path, spec: str) -> Optional[Path]:
        key = (f, spec)
        if key not in resolved:
            resolved[key] = resolver.resolve(spec, f)
        return resolved[key]

    report: Dict[str, Dict[str, Any]] = {}
    for pkg in packages:
        barrels: set = set()
        changed = True
        while changed:
            changed = False
            for f, (_, _, _, stars) in parsed.items():
                if f in barrels:
                    continue
                if any(_names_package(s, pkg) or target(f, s) in barrels for s in stars):
                    barrels.add(f)
                    changed = True
        seen: Dict[str, str] = {}
        direct = through = 0
        for f, (code, words, specs, _) in parsed.items():
            if any(_names_package(s, pkg) for s in specs):
                direct += 1
            elif barrels and any(target(f, s) in barrels for s in specs):
                through += 1
            else:
                continue
            rel = str(f.relative_to(root.resolve()))
            for w in words:
                seen.setdefault(w, rel)
            if defaults[pkg].search(code):
                seen.setdefault("default", rel)
        report[pkg] = {"names": seen, "importers": direct + through, "through_barrels": through,
                       "barrels": sorted(str(b.relative_to(root.resolve())) for b in barrels)}
    return report


# ---------------------------------------------------------------------------------------------
# exports mode

def check_exports(root: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    packages: List[str] = cfg["packages"]
    with_types = bool(cfg.get("types"))
    manifests = {rel: read_manifest(root, rel) for rel in cfg["manifests"]}
    search = cfg.get("search") or sorted({str(Path(rel).parent) for rel in cfg["manifests"]})
    files = source_files(root, search, cfg.get("exclude") or [])
    used = usage(root, files, packages)
    unneeded: Dict[str, Dict[str, str]] = cfg.get("unneeded") or {}
    report: Dict[str, Any] = {"root": str(root), "search": search, "files": len(files),
                              "types_checked": with_types, "packages": [], "errors": []}
    for pkg in packages:
        copies = []
        names: Dict[str, Tuple[str, str]] = {}
        notes: List[str] = []
        for rel, man in manifests.items():
            if not pin_of(man, pkg):
                continue
            folder = (root / rel).parent
            pkg_dir = folder / "node_modules" / pkg
            if not (pkg_dir / "package.json").is_file():
                report["errors"].append(f"{pkg} is a dependency of {rel} and is not installed beside it "
                                        f"(no {pkg_dir.relative_to(root)}), so its exports cannot be read")
                continue
            installed = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8")).get("version")
            locked = locked_version(root, rel, pkg)
            if locked and installed != locked:
                report["errors"].append(f"{pkg_dir.relative_to(root)} is {installed} and the lockfile beside "
                                        f"{rel} says {locked}, so its exports would be the wrong ones")
                continue
            read = package_exports(pkg_dir)
            copies.append({"manifest": rel, "path": str(pkg_dir.relative_to(root)), "version": installed,
                           "entries": len(read["entries"])})
            notes += [n for n in read["notes"] if n not in notes]
            for name, (kind, where) in read["names"].items():
                _merge(names, name, kind, where)
        if not copies:
            if not any(pin_of(m, pkg) for m in manifests.values()):
                report["errors"].append(f"{pkg} is not a dependency of any manifest the config names")
            continue
        seen = used[pkg]["names"]
        checked = {n: v for n, v in names.items() if v[0] != TYPE or with_types}
        reviewed = unneeded.get(pkg, {})
        uncovered = sorted(n for n in checked if n not in seen and n not in reviewed)
        gone = sorted(n for n in reviewed if n not in names)
        now_used = sorted(n for n in reviewed if n in names and n in seen)
        report["packages"].append({
            "package": pkg, "copies": copies,
            "exports": len(names), "values": sum(1 for v in names.values() if v[0] == VALUE),
            "types": sum(1 for v in names.values() if v[0] == TYPE),
            "unknown": sum(1 for v in names.values() if v[0] == UNKNOWN),
            "importers": used[pkg]["importers"], "through_barrels": used[pkg]["through_barrels"],
            "barrels": used[pkg]["barrels"],
            "used": sum(1 for n in checked if n in seen), "reviewed": len(reviewed),
            "uncovered": [{"name": n, "kind": names[n][0], "file": names[n][1]} for n in uncovered],
            "reviewed_gone": gone,
            "reviewed_used": [{"name": n, "file": seen[n]} for n in now_used],
            "notes": notes})
    bad = any(p["uncovered"] or p["reviewed_gone"] or p["reviewed_used"] for p in report["packages"])
    report["result"] = "error" if report["errors"] else ("uncovered" if bad else "covered")
    return report


def print_exports(report: Dict[str, Any]) -> None:
    kinds = "values and types" if report["types_checked"] else "values (types counted, not checked)"
    print(f"searched {report['files']} source files under {', '.join(report['search'])}, checking {kinds}")
    for p in report["packages"]:
        where = ", ".join(f"{c['version']} at {c['path']}" for c in p["copies"])
        print(f"{p['package']} ({where}): {p['exports']} exports, {p['values']} values, {p['types']} types"
              + (f", {p['unknown']} of unknown kind" if p["unknown"] else "")
              + f"; {p['importers']} files import it"
              + (f" ({p['through_barrels']} through a file that re-exports it)" if p["through_barrels"] else "")
              + f", {p['used']} used, {p['reviewed']} reviewed as not needed")
        for n in p["notes"]:
            print(f"  note: {n}")
    for p in report["packages"]:
        if p["uncovered"]:
            n = len(p["uncovered"])
            print(f"\n{p['package']}: {n} export{'' if n == 1 else 's'} neither used nor reviewed")
            for u in p["uncovered"]:
                print(f"  {u['name']}  ({u['kind']}, {u['file']})")
        for n in p["reviewed_gone"]:
            print(f"{p['package']}: the reviewed entry {n} is no longer exported, remove it")
        for u in p["reviewed_used"]:
            print(f"{p['package']}: the reviewed entry {u['name']} is used in {u['file']}, remove it")
    for e in report["errors"]:
        print(f"error: {e}")
    total = sum(len(p["uncovered"]) for p in report["packages"])
    stale = sum(len(p["reviewed_gone"]) + len(p["reviewed_used"]) for p in report["packages"])
    print(f"\n{report['result']}: {total} uncovered, {stale} reviewed entries to remove, "
          f"{len(report['errors'])} errors, over {len(report['packages'])} packages")


# ---------------------------------------------------------------------------------------------
# versions mode

def semver_key(v: str) -> Optional[Tuple]:
    m = _SEMVER_RE.match(v.strip())
    if not m:
        return None
    pre = m.group(4)
    if pre is None:
        pre_key: Tuple = (1,)
    else:
        parts = []
        for p in pre.split("."):
            parts.append((0, int(p), "") if p.isdigit() else (1, 0, p))
        pre_key = (0, tuple(parts))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), pre_key)


def range_floor(spec: str) -> Optional[str]:
    m = re.match(r"^\s*(?:\^|~|>=|=)?\s*v?(" + _SEMVER + r")\s*$", spec)
    return m.group(1) if m else None


def admits(spec: str, version: str) -> Optional[bool]:
    """Whether a simple range (exact, ^, ~, >=, *) allows a version; None for any other range."""
    spec = spec.strip()
    v = semver_key(version)
    if v is None:
        return None
    if spec in ("*", "", "latest", "x"):
        return True
    m = re.match(r"^(\^|~|>=|=)?\s*v?(" + _SEMVER + r")$", spec)
    if not m:
        return None
    op, base = m.group(1) or "=", semver_key(m.group(2))
    if base is None:
        return None
    if op == "=":
        return v == base
    if v < base:
        return False
    if op == ">=":
        return True
    major, minor, patch = base[:3]
    if op == "~":
        return v[:2] == (major, minor)
    if major > 0:
        return v[0] == major
    if minor > 0:
        return v[:2] == (0, minor)
    return v[:3] == (0, 0, patch)


def default_fetch(url: str) -> Any:
    """GET a URL and parse its JSON. A GitHub API request carries GITHUB_TOKEN or GH_TOKEN when
    one is set, which lifts the hourly limit of requests without a key."""
    headers = {"User-Agent": "claude-ops-package-coverage", "Accept": "application/json"}
    if url.startswith("https://api.github.com/"):
        headers["Accept"] = "application/vnd.github+json"
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:   # noqa: S310 (https only, built above)
        return json.loads(resp.read().decode("utf-8"))


MAX_RELEASE_PAGES = 10


def newest_release(owner: str, repo: str, prefix: str, fetch: Fetch) -> Tuple[Optional[str], Optional[str]]:
    """The newest released version among a repository's tags of `prefix` + semver, skipping
    drafts and pre-releases, and the tag. Raises when the listing could not be read whole."""
    best: Optional[Tuple[Tuple, str, str]] = None
    for page in range(1, MAX_RELEASE_PAGES + 1):
        rows = fetch(f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=100&page={page}")
        if not isinstance(rows, list):
            raise ValueError(f"the releases of {owner}/{repo} came back as {type(rows).__name__}, not a list")
        for r in rows:
            if not isinstance(r, dict) or r.get("draft") or r.get("prerelease"):
                continue
            tag = str(r.get("tag_name") or "")
            m = _TAG_RE.match(tag)
            if not m or m.group(1) != prefix:
                continue
            key = semver_key(m.group(2))
            if key and key[3] == (1,) and (best is None or key > best[0]):
                best = (key, m.group(2), tag)
        if len(rows) < 100:
            return (best[1], best[2]) if best else (None, None)
    raise ValueError(f"{owner}/{repo} has more than {MAX_RELEASE_PAGES * 100} releases, not all were read")


def _naming_url(fetch: Fetch) -> Fetch:
    """`fetch`, with an HTTP error turned into one that names the address it was for. The address
    comes from the call, because an HTTPError built without a body has no `url` on Python 3.9."""
    def get(url: str) -> Any:
        try:
            return fetch(url)
        except urllib.error.HTTPError as e:
            raise ValueError(f"HTTP {e.code} from {url}") from None
    return get


def check_versions(root: Path, cfg: Dict[str, Any], fetch: Fetch = default_fetch) -> Dict[str, Any]:
    fetch = _naming_url(fetch)
    pins = []
    npm_cache: Dict[str, Any] = {}
    gh_cache: Dict[Tuple[str, str, str], Any] = {}
    for rel in cfg["manifests"]:
        man = read_manifest(root, rel)
        for pkg in cfg["packages"]:
            spec = pin_of(man, pkg)
            if not spec:
                continue
            row: Dict[str, Any] = {"package": pkg, "manifest": rel, "pin": spec,
                                   "locked": locked_version(root, rel, pkg)}
            m = _RELEASE_URL.match(spec)
            try:
                if m:
                    owner, repo, tag = m.group(1), m.group(2), m.group(3)
                    t = _TAG_RE.match(tag)
                    if not t:
                        raise ValueError(f"the tag {tag} does not end in a version")
                    prefix, pinned = t.group(1), t.group(2)
                    row.update(source=f"github:{owner}/{repo} releases {prefix}*", pinned=pinned)
                    key = (owner, repo, prefix)
                    if key not in gh_cache:
                        try:
                            gh_cache[key] = newest_release(owner, repo, prefix, fetch)
                        except Exception as e:   # noqa: BLE001 (any failure makes the answer unknown)
                            gh_cache[key] = e
                    got = gh_cache[key]
                    if isinstance(got, Exception):
                        raise got
                    row["newest"] = got[0]
                    if got[0] is None:
                        raise ValueError(f"{owner}/{repo} has no release tagged {prefix}<version>")
                elif range_floor(spec) or admits(spec, "0.0.0") is not None:
                    row.update(source="npm", pinned=range_floor(spec))
                    if pkg not in npm_cache:
                        try:
                            npm_cache[pkg] = fetch(f"https://registry.npmjs.org/{pkg}/latest")
                        except Exception as e:   # noqa: BLE001
                            npm_cache[pkg] = e
                    got = npm_cache[pkg]
                    if isinstance(got, Exception):
                        raise got
                    if not isinstance(got, dict) or not isinstance(got.get("version"), str):
                        raise ValueError("the npm registry's answer has no version")
                    row["newest"] = got["version"]
                    row["admits_newest"] = admits(spec, got["version"])
                else:
                    raise ValueError("a pin of this kind is not compared (only semver ranges and GitHub "
                                     "release tarballs are)")
                runs = row["locked"] or row.get("pinned")
                row["runs"] = runs
                if not runs or semver_key(runs) is None or semver_key(row["newest"]) is None:
                    raise ValueError(f"the version run ({runs}) or the newest ({row['newest']}) is not a version")
                row["status"] = "behind" if semver_key(runs) < semver_key(row["newest"]) else "current"
            except Exception as e:   # noqa: BLE001
                row.update(status="unknown", reason=str(e) or type(e).__name__)
            pins.append(row)
    missing = [p for p in cfg["packages"] if not any(r["package"] == p for r in pins)]
    behind = [r for r in pins if r["status"] == "behind"]
    unknown = [r for r in pins if r["status"] == "unknown"]
    result = "behind" if behind else ("unknown" if unknown or missing else "current")
    return {"root": str(root), "pins": pins, "not_pinned": missing, "result": result}


def _behind_hint(r: Dict[str, Any]) -> str:
    if r.get("source") == "npm":
        if r.get("admits_newest"):
            return f"the range {r['pin']} admits it, the lockfile is behind"
        return f"the range {r['pin']} does not admit it"
    return "the pin names an older release"


def print_versions(report: Dict[str, Any]) -> None:
    for r in report["pins"]:
        head = f"{r['package']} in {r['manifest']}"
        if r["status"] == "unknown":
            print(f"{head}: unknown, {r['reason']} (pin {r['pin']})")
        elif r["status"] == "behind":
            print(f"{head}: behind, runs {r['runs']}, newest {r['newest']} ({_behind_hint(r)})")
        else:
            print(f"{head}: current, runs {r['runs']}")
    for p in report["not_pinned"]:
        print(f"{p}: no manifest the config names depends on it")
    n_behind = sum(1 for r in report["pins"] if r["status"] == "behind")
    n_unknown = sum(1 for r in report["pins"] if r["status"] == "unknown")
    print(f"\n{report['result']}: {n_behind} behind, {n_unknown} unknown, over {len(report['pins'])} pins "
          f"in {len({r['manifest'] for r in report['pins']})} manifests")


def markdown_versions(report: Dict[str, Any]) -> str:
    rows = ["| Package | Manifest | Runs | Newest | Status |", "| --- | --- | --- | --- | --- |"]
    for r in report["pins"]:
        status = r["status"]
        if status == "behind":
            status = f"behind, {_behind_hint(r)}"
        elif status == "unknown":
            status = f"unknown, {r['reason']}"
        rows.append(f"| {r['package']} | {r['manifest']} | {r.get('runs') or '?'} | "
                    f"{r.get('newest') or '?'} | {status.replace('|', '/')} |")
    n_behind = sum(1 for r in report["pins"] if r["status"] == "behind")
    lead = (f"{n_behind} of {len(report['pins'])} pins are behind the newest published version."
            if n_behind else f"All {len(report['pins'])} pins run the newest published version.")
    extra = "".join(f"\n- {p} is not a dependency of any manifest named" for p in report["not_pinned"])
    return lead + "\n\n" + "\n".join(rows) + ("\n" + extra if extra else "") + "\n"


# ---------------------------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None, fetch: Fetch = default_fetch) -> int:
    import argparse
    p = argparse.ArgumentParser(
        prog="claude-ops package-coverage",
        description="whether a project uses what its packages export, and runs their newest versions")
    p.add_argument("mode", choices=("exports", "versions"))
    p.add_argument("--config", default=CONFIG_NAME, help=f"the config file (default: {CONFIG_NAME})")
    p.add_argument("--root", help="the project folder the config's paths are relative to "
                                  "(default: the config file's folder)")
    out = p.add_mutually_exclusive_group()
    out.add_argument("--json", action="store_true")
    out.add_argument("--markdown", action="store_true", help="versions only: a summary and a table")
    a = p.parse_args(argv)
    cfg_path = Path(a.config).resolve()
    root = Path(a.root).resolve() if a.root else cfg_path.parent
    try:
        cfg = load_config(cfg_path)
        if a.mode == "exports":
            if a.markdown:
                raise CoverageError("--markdown is for the versions mode")
            report = check_exports(root, cfg)
            if a.json:
                print(json.dumps(report, indent=1))
            else:
                print_exports(report)
            return {"covered": 0, "uncovered": 1, "error": 2}[report["result"]]
        report = check_versions(root, cfg, fetch)
    except CoverageError as e:
        print(f"package-coverage: {e}", file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps(report, indent=1))
    elif a.markdown:
        sys.stdout.write(markdown_versions(report))
    else:
        print_versions(report)
    return {"current": 0, "behind": 1, "unknown": 3}[report["result"]]


if __name__ == "__main__":
    sys.exit(main())
