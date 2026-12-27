"""package_coverage: whether a project uses what its packages export, and runs their newest versions."""
import json
import urllib.error
from pathlib import Path

import pytest

from claude_ops import package_coverage as pc


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def jwrite(path: Path, data) -> Path:
    return write(path, json.dumps(data))


# ---------------------------------------------------------------------------------------------
# reading declaration files

def test_scan_blanks_comments_and_keeps_positions():
    text = '/** export function fake(): void; */\nexport declare function real(): void;\n// export const no = 1;\n'
    code, starts = pc.scan(text)
    assert len(code) == len(text)
    assert "fake" not in code and "no" not in code.split("\n")[2]
    assert [code[s:s + 6] for s in starts if code.startswith("export", s)] == ["export"]


def test_scan_ignores_braces_in_strings_and_templates():
    text = 'declare const a: "{";\ntype T = `x${"}"}y`;\nexport declare const b: number;\n'
    code, starts = pc.scan(text)
    assert any(code.startswith("export", s) for s in starts)


def test_exports_inside_a_namespace_are_not_top_level(tmp_path):
    f = write(tmp_path / "index.d.ts", "export declare namespace NS {\n  export function inner(): void;\n}\n"
                                       "declare module 'other' {\n  export const hidden: number;\n}\n")
    names = pc.Declarations(tmp_path).of(f)
    assert set(names) == {"NS"}
    assert names["NS"][0] == pc.VALUE


def test_declaration_kinds(tmp_path):
    f = write(tmp_path / "index.d.ts", "\n".join([
        "export declare function f(a: { x: number }): void;",
        "export declare const c1: number, c2: Array<string>, c3: (a: number) => { b: string };",
        "export declare class K {}",
        "export declare abstract class A {}",
        "export declare enum E { One }",
        "export declare const enum CE { Two }",
        "export interface I { a: number }",
        "export type T = string;",
        "export default function main(): void;",
        "export declare const Both: number;",   # a value and a type of one name is a value,
        "export type Both = number;",           # whichever comes first
        "export interface Both2 { a: 1 }",
        "export declare const Both2: Both2;",
        "",
    ]))
    names = pc.Declarations(tmp_path).of(f)
    kinds = {n: k for n, (k, _) in names.items()}
    assert kinds == {"f": "value", "c1": "value", "c2": "value", "c3": "value", "K": "value", "A": "value",
                     "E": "value", "CE": "value", "I": "type", "T": "type", "default": "value",
                     "Both": "value", "Both2": "value"}


def test_reexports_are_followed_and_classified(tmp_path):
    write(tmp_path / "dist/a.d.ts", "export declare function one(): void;\nexport interface Shape { a: 1 }\n"
                                    "export type Sex = 'f' | 'm';\nexport declare const two: number;\n")
    write(tmp_path / "dist/sub/index.d.ts", "export declare function deep(): void;\nexport default 1;\n")
    write(tmp_path / "dist/b.d.ts", "declare function local(): void;\ninterface LocalShape {}\n"
                                    "import { one as imported } from './a';\n"
                                    "export { local, LocalShape, imported as again };\n")
    idx = write(tmp_path / "dist/index.d.ts", "\n".join([
        'export { one, Shape, Sex as AliasSex } from "./a";',
        'export type { two as twoType } from "./a.js";',
        'export { type Shape as Shape2, two } from "./a";',
        'export * from "./sub";',
        'export * as ns from "./a";',
        'export * from "./b";',
        "",
    ]))
    names = pc.Declarations(tmp_path).of(idx)
    kinds = {n: k for n, (k, _) in names.items()}
    assert kinds == {"one": "value", "Shape": "type", "AliasSex": "type", "twoType": "type", "Shape2": "type",
                     "two": "value", "deep": "value", "ns": "value", "local": "value", "LocalShape": "type",
                     "again": "value"}
    assert names["deep"][1] == "dist/sub/index.d.ts"
    assert "default" not in names   # export * never carries a default


def test_an_unfollowed_module_is_a_note_and_its_names_are_unknown(tmp_path):
    f = write(tmp_path / "index.d.ts", 'export * from "other-package";\nexport { x } from "./missing";\n'
                                       "export = something;\n")
    d = pc.Declarations(tmp_path)
    names = d.of(f)
    assert names == {"x": ("unknown", "index.d.ts")}
    assert any("other-package" in n for n in d.notes)
    assert any("./missing" in n for n in d.notes)
    assert any("export =" in n for n in d.notes)


def test_a_cycle_of_reexports_ends(tmp_path):
    write(tmp_path / "a.d.ts", 'export * from "./b";\nexport declare const a: 1;\n')
    write(tmp_path / "b.d.ts", 'export * from "./a";\nexport declare const b: 1;\n')
    names = pc.Declarations(tmp_path).of(tmp_path / "a.d.ts")
    assert set(names) == {"a", "b"}


# ---------------------------------------------------------------------------------------------
# entry points

def test_entry_files_from_conditional_exports(tmp_path):
    pkg = tmp_path / "pkg"
    jwrite(pkg / "package.json", {"name": "pkg", "version": "1.0.0", "exports": {
        ".": {"types": "./dist/index.d.ts", "default": "./dist/index.js"},
        "./tool": {"import": {"types": "./dist/tool.d.mts", "default": "./dist/tool.mjs"}},
        "./plain": "./dist/plain.js",
        "./styles.css": "./dist/styles.css",
        "./package.json": "./package.json",
        "./gone": {"types": "./dist/gone.d.ts"},
    }})
    for f in ("dist/index.d.ts", "dist/tool.d.mts", "dist/plain.d.ts"):
        write(pkg / f, "export declare const x: 1;\n")
    files, notes = pc.entry_files(pkg)
    assert [str(f.relative_to(pkg.resolve())) for f in files] == ["dist/index.d.ts", "dist/tool.d.mts",
                                                                  "dist/plain.d.ts"]
    assert notes == ["./dist/gone.d.ts is named by package.json and does not exist"]


def test_entry_files_wildcard_and_fallbacks(tmp_path):
    pkg = tmp_path / "pkg"
    jwrite(pkg / "package.json", {"name": "pkg", "version": "1.0.0",
                                  "exports": {"./*": {"types": "./dist/*.d.ts", "default": "./dist/*.js"}}})
    write(pkg / "dist/a.d.ts", "")
    write(pkg / "dist/deep/b.d.ts", "")
    files, notes = pc.entry_files(pkg)
    assert sorted(str(f.relative_to(pkg.resolve())) for f in files) == ["dist/a.d.ts", "dist/deep/b.d.ts"]
    jwrite(pkg / "package.json", {"name": "pkg", "version": "1.0.0", "main": "lib/main.js"})
    write(pkg / "lib/main.d.ts", "")
    files, _ = pc.entry_files(pkg)
    assert [f.name for f in files] == ["main.d.ts"]
    jwrite(pkg / "package.json", {"name": "pkg", "version": "1.0.0", "typings": "types.d.ts"})
    write(pkg / "types.d.ts", "")
    assert [f.name for f in pc.entry_files(pkg)[0]] == ["types.d.ts"]


# ---------------------------------------------------------------------------------------------
# exports mode against a small project

def project(tmp_path: Path, unneeded=None, lock_version="1.2.0", installed="1.2.0", **cfg_extra):
    root = tmp_path / "proj"
    jwrite(root / "web/package.json", {"dependencies": {"engine": "^1.2.0", "other": "1.0.0"}})
    jwrite(root / "web/package-lock.json", {"packages": {"node_modules/engine": {"version": lock_version}}})
    pkg = root / "web/node_modules/engine"
    jwrite(pkg / "package.json", {"name": "engine", "version": installed, "types": "dist/index.d.ts"})
    write(pkg / "dist/index.d.ts", "\n".join([
        "export declare function used(): void;",
        "export declare function viaNamespace(): void;",
        "export declare function onlyInComment(): void;",
        "export declare function onlyElsewhere(): void;",
        "export declare function onlyInTest(): void;",
        "export declare function reviewed(): void;",
        "export declare function reviewedButUsed(): void;",
        "export interface Shape { a: number }",
        "",
    ]))
    write(root / "web/lib/a.ts", 'import { used, reviewedButUsed } from "engine";\n'
                                 "// onlyInComment is mentioned here and never called\n"
                                 "used(); reviewedButUsed();\n")
    write(root / "web/lib/b.tsx", 'import * as e from "engine/sub";\nexport const x = e.viaNamespace();\n')
    write(root / "web/lib/c.ts", "export function onlyElsewhere() {}\n")   # never imports the package
    write(root / "web/lib/a.test.ts", 'import { onlyInTest } from "engine";\nonlyInTest();\n')
    write(root / "web/node_modules/stray/x.ts", 'import { onlyElsewhere } from "engine";\n')
    write(root / "web/.next/x.js", 'require("engine").onlyElsewhere();\n')
    cfg = {"packages": ["engine"], "manifests": ["web/package.json"], "search": ["web"],
           "exclude": ["*.test.ts"],
           "unneeded": unneeded if unneeded is not None else {"engine": {
               "reviewed": "the project has no screen for it", "reviewedButUsed": "was not needed once",
               "removedLongAgo": "gone"}}}
    cfg.update(cfg_extra)
    jwrite(root / pc.CONFIG_NAME, cfg)
    return root


def test_exports_reports_uncovered_and_stale_entries(tmp_path):
    root = project(tmp_path)
    report = pc.check_exports(root, pc.load_config(root / pc.CONFIG_NAME))
    assert report["errors"] == []
    assert report["files"] == 3   # a.ts, b.tsx, c.ts; the test file, node_modules and .next are skipped
    (p,) = report["packages"]
    assert p["copies"] == [{"manifest": "web/package.json", "path": "web/node_modules/engine",
                            "version": "1.2.0", "entries": 1}]
    assert (p["exports"], p["values"], p["types"], p["importers"]) == (8, 7, 1, 2)
    assert [u["name"] for u in p["uncovered"]] == ["onlyElsewhere", "onlyInComment", "onlyInTest"]
    assert p["reviewed_gone"] == ["removedLongAgo"]
    assert p["reviewed_used"] == [{"name": "reviewedButUsed", "file": "web/lib/a.ts"}]
    assert report["result"] == "uncovered"


def test_exports_clean_project_passes_and_prints_what_it_read(tmp_path, capsys):
    root = project(tmp_path, unneeded={"engine": {
        "reviewed": "no screen for it", "onlyElsewhere": "the project has its own",
        "onlyInComment": "not wired", "onlyInTest": "only a test helper"}})
    assert pc.main(["exports", "--config", str(root / pc.CONFIG_NAME)]) == 0
    out = capsys.readouterr().out
    assert "searched 3 source files under web" in out
    assert ("engine (1.2.0 at web/node_modules/engine): 8 exports, 7 values, 1 types; 2 files import it, "
            "3 used, 4 reviewed as not needed") in out
    assert out.rstrip().endswith("covered: 0 uncovered, 0 reviewed entries to remove, 0 errors, over 1 packages")


def test_exports_with_types_checks_types_too(tmp_path):
    root = project(tmp_path, types=True)
    report = pc.check_exports(root, pc.load_config(root / pc.CONFIG_NAME))
    assert "Shape" in [u["name"] for u in report["packages"][0]["uncovered"]]


def test_exports_refuses_a_copy_the_lockfile_does_not_name(tmp_path, capsys):
    root = project(tmp_path, installed="1.1.0")
    assert pc.main(["exports", "--config", str(root / pc.CONFIG_NAME)]) == 2
    assert "is 1.1.0 and the lockfile beside web/package.json says 1.2.0" in capsys.readouterr().out


def test_exports_refuses_a_missing_install(tmp_path, capsys):
    root = project(tmp_path)
    import shutil
    shutil.rmtree(root / "web/node_modules/engine")
    assert pc.main(["exports", "--config", str(root / pc.CONFIG_NAME)]) == 2
    assert "is not installed beside it" in capsys.readouterr().out


def test_config_errors_exit_2(tmp_path, capsys):
    assert pc.main(["exports", "--config", str(tmp_path / "none.json")]) == 2
    jwrite(tmp_path / "c.json", {"packages": ["a"], "manifests": ["package.json"],
                                 "unneeded": {"a": {"x": " "}}})
    assert pc.main(["exports", "--config", str(tmp_path / "c.json")]) == 2
    assert "has no reason" in capsys.readouterr().err
    jwrite(tmp_path / "c.json", {"packages": ["a"], "manifests": ["package.json"], "unneeded": {"b": {}}})
    assert pc.main(["exports", "--config", str(tmp_path / "c.json")]) == 2


# ---------------------------------------------------------------------------------------------
# versions mode

def test_semver_order_and_ranges():
    keys = [pc.semver_key(v) for v in ("0.9.0", "0.10.0", "1.0.0-alpha", "1.0.0-alpha.2", "1.0.0-beta", "1.0.0")]
    assert keys == sorted(keys)
    assert pc.semver_key("not.a.version") is None
    assert pc.admits("^0.24.0", "0.24.3") and not pc.admits("^0.24.0", "0.25.0")
    assert pc.admits("^1.2.3", "1.9.0") and not pc.admits("^1.2.3", "2.0.0")
    assert pc.admits("^0.0.3", "0.0.3") and not pc.admits("^0.0.3", "0.0.4")
    assert pc.admits("~1.2.3", "1.2.9") and not pc.admits("~1.2.3", "1.3.0")
    assert pc.admits("1.2.3", "1.2.3") and not pc.admits("1.2.3", "1.2.4")
    assert pc.admits(">=1.0.0", "7.0.0") and not pc.admits("^1.2.3", "1.2.2")
    assert pc.admits("1.x || 2.x", "1.0.0") is None


def releases(*tags, draft=(), pre=()):
    return [{"tag_name": t, "draft": t in draft, "prerelease": t in pre} for t in tags]


def fake_fetch(answers):
    calls = []

    def fetch(url):
        calls.append(url)
        got = answers[url]
        if isinstance(got, Exception):
            raise got
        return got
    fetch.calls = calls
    return fetch


GH = "https://api.github.com/repos/owner/mono/releases?per_page=100&page="


def versions_project(tmp_path):
    root = tmp_path / "proj"
    jwrite(root / "web/package.json", {"dependencies": {
        "core": "https://github.com/owner/mono/releases/download/core-v0.8.0/core-0.8.0.tgz",
        "lib": "^0.24.0", "pinned": "2.0.0", "gitdep": "github:owner/gitdep"}})
    jwrite(root / "web/package-lock.json", {"packages": {"node_modules/lib": {"version": "0.24.1"}}})
    jwrite(root / "app/package.json", {"devDependencies": {
        "core": "https://github.com/owner/mono/releases/download/core-v0.10.0/core-0.10.0.tgz"}})
    jwrite(root / pc.CONFIG_NAME, {"packages": ["core", "lib", "pinned", "gitdep", "absent"],
                                   "manifests": ["web/package.json", "app/package.json"]})
    return root


def test_versions_compares_npm_and_release_pins(tmp_path):
    root = versions_project(tmp_path)
    fetch = fake_fetch({
        GH + "1": releases(*[f"cli-v{i}.0.0" for i in range(97)], "core-v0.10.0", "core-v0.9.0", "core-v1.0.0",
                           draft=("core-v1.0.0",)),
        GH + "2": releases("core-v0.11.0-rc.1", "core-v0.8.0", "cli-v99.0.0", pre=("core-v0.11.0-rc.1",)),
        "https://registry.npmjs.org/lib/latest": {"version": "0.24.3"},
        "https://registry.npmjs.org/pinned/latest": {"version": "2.0.0"},
    })
    report = pc.check_versions(root, pc.load_config(root / pc.CONFIG_NAME), fetch)
    rows = {(r["package"], r["manifest"]): r for r in report["pins"]}
    core_web = rows[("core", "web/package.json")]
    assert (core_web["runs"], core_web["newest"], core_web["status"]) == ("0.8.0", "0.10.0", "behind")
    assert rows[("core", "app/package.json")]["status"] == "current"
    lib = rows[("lib", "web/package.json")]
    assert (lib["runs"], lib["newest"], lib["status"], lib["admits_newest"]) == ("0.24.1", "0.24.3", "behind", True)
    assert rows[("pinned", "web/package.json")]["status"] == "current"
    assert rows[("gitdep", "web/package.json")]["status"] == "unknown"
    assert report["not_pinned"] == ["absent"]
    assert report["result"] == "behind"
    assert fetch.calls.count(GH + "1") == 1   # one listing serves both manifests


def test_versions_exit_codes_and_markdown(tmp_path, capsys):
    root = versions_project(tmp_path)
    cfg = root / pc.CONFIG_NAME
    jwrite(cfg, {"packages": ["core", "pinned"], "manifests": ["app/package.json", "web/package.json"]})
    current = {GH + "1": releases("core-v0.10.0", "core-v0.8.0"),
               "https://registry.npmjs.org/pinned/latest": {"version": "2.0.0"}}
    jwrite(root / "web/package.json", {"dependencies": {
        "core": "https://github.com/owner/mono/releases/download/core-v0.10.0/core-0.10.0.tgz", "pinned": "2.0.0"}})
    assert pc.main(["versions", "--config", str(cfg)], fetch=fake_fetch(current)) == 0
    capsys.readouterr()
    current["https://registry.npmjs.org/pinned/latest"] = {"version": "2.1.0"}
    assert pc.main(["versions", "--config", str(cfg), "--markdown"], fetch=fake_fetch(current)) == 1
    md = capsys.readouterr().out
    assert md.startswith("1 of 3 pins are behind the newest published version.")
    assert "| pinned | web/package.json | 2.0.0 | 2.1.0 | behind, the range 2.0.0 does not admit it |" in md
    current["https://registry.npmjs.org/pinned/latest"] = urllib.error.HTTPError(
        "https://registry.npmjs.org/pinned/latest", 503, "unavailable", {}, None)
    assert pc.main(["versions", "--config", str(cfg)], fetch=fake_fetch(current)) == 3
    assert "unknown, HTTP 503 from https://registry.npmjs.org/pinned/latest" in capsys.readouterr().out


def test_a_release_listing_that_is_not_read_whole_is_unknown(tmp_path):
    root = versions_project(tmp_path)
    jwrite(root / pc.CONFIG_NAME, {"packages": ["core"], "manifests": ["app/package.json"]})
    full = releases(*[f"other-v{i}.0.0" for i in range(100)])
    answers = {GH + str(i): full for i in range(1, pc.MAX_RELEASE_PAGES + 1)}
    report = pc.check_versions(root, pc.load_config(root / pc.CONFIG_NAME), fake_fetch(answers))
    assert report["pins"][0]["status"] == "unknown"
    assert "not all were read" in report["pins"][0]["reason"]
    answers = {GH + "1": {"message": "API rate limit exceeded"}}
    report = pc.check_versions(root, pc.load_config(root / pc.CONFIG_NAME), fake_fetch(answers))
    assert report["pins"][0]["status"] == "unknown"
    answers = {GH + "1": releases("cli-v1.0.0")}
    report = pc.check_versions(root, pc.load_config(root / pc.CONFIG_NAME), fake_fetch(answers))
    assert "no release tagged core-v<version>" in report["pins"][0]["reason"]


def test_registered_with_the_cli():
    from claude_ops import cli
    assert cli.TOOLS["package-coverage"][0] == "package_coverage"


def test_a_local_barrel_passes_the_package_on(tmp_path):
    root = project(tmp_path, unneeded={})
    write(root / "web/tsconfig.json", '{\n  // comments and a trailing comma, as tsconfig allows\n'
                                      '  "compilerOptions": {"paths": {"@/*": ["./*"],},},\n}\n')
    write(root / "web/lib/engine.ts", 'export * from "engine";\n')                  # the barrel
    write(root / "web/lib/engine2.ts", 'export * from "./engine";\n')               # a barrel of the barrel
    write(root / "web/app/page.tsx", 'import { onlyInComment } from "@/lib/engine";\nonlyInComment();\n')
    write(root / "web/app/deep.ts", 'import { onlyInTest } from "../lib/engine2.js";\nonlyInTest();\n')
    write(root / "web/app/near.ts", 'import { x } from "@/lib/c";\nexport const reviewed = x;\n')  # not a barrel
    report = pc.check_exports(root, pc.load_config(root / pc.CONFIG_NAME))
    (p,) = report["packages"]
    assert p["barrels"] == ["web/lib/engine.ts", "web/lib/engine2.ts"]
    assert p["through_barrels"] == 3   # page.tsx, deep.ts, and engine2.ts, which imports the first barrel
    uncovered = [u["name"] for u in p["uncovered"]]
    assert "onlyInComment" not in uncovered and "onlyInTest" not in uncovered
    assert "reviewed" in uncovered and "onlyElsewhere" in uncovered


def test_project_resolver_reads_paths_and_extends(tmp_path):
    root = tmp_path / "proj"
    write(root / "base.json", '{"compilerOptions": {"baseUrl": "src", "paths": {"~/*": ["*"], "exact": ["x/y.ts"]}}}')
    write(root / "tsconfig.json", '{"extends": "./base.json"}')
    write(root / "src/a/b.tsx", "")
    write(root / "src/x/y.ts", "")
    write(root / "src/c/index.ts", "")
    r = pc.ProjectResolver(root)
    importer = root / "src/app.ts"
    assert r.resolve("~/a/b", importer) == (root / "src/a/b.tsx").resolve()
    assert r.resolve("exact", importer) == (root / "src/x/y.ts").resolve()
    assert r.resolve("./c", importer) == (root / "src/c/index.ts").resolve()
    assert r.resolve("~/missing", importer) is None
    assert r.resolve("react", importer) is None
