"""npm_lock: the ranges npm uses, who asks for a copy, the smallest repair, and what a change brings."""
from __future__ import annotations

import datetime as dt
import json
import subprocess
from types import SimpleNamespace

import pytest

from claude_ops import cli, npm_lock as nl

URL = "https://registry.npmjs.org/"


def entry(name, version, /, **more):
    return {"version": version, "resolved": f"{URL}{name}/-/{name.split('/')[-1]}-{version}.tgz",
            "integrity": f"sha512-{name}-{version}", **more}


def lock(root, **places):
    return {"name": "shop", "lockfileVersion": 3,
            "packages": {"": root, **{f"node_modules/{k.replace('__', '/node_modules/')}": v for k, v in places.items()}}}


def alert(name, affected, patched, severity="critical", path="package-lock.json", number=1, state="open"):
    return {"number": number, "state": state,
            "dependency": {"manifest_path": path, "package": {"ecosystem": "npm", "name": name}},
            "security_advisory": {"severity": severity},
            "security_vulnerability": {"vulnerable_version_range": affected, "severity": severity,
                                       "first_patched_version": {"identifier": patched} if patched else None}}


def registry(**records):
    """A stand-in for the registry: `name=<record of any version>`, and the calls it got."""
    calls = []

    def fetch(url, method="GET"):
        calls.append(url)
        name, _, version = url[len(URL):].replace("%2F", "/").rpartition("/")
        extra = records.get(name)
        if extra is None:
            return None
        return {}, json.dumps({"name": name, "version": version, "license": "MIT", "dist": {
            "tarball": entry(name, version)["resolved"], "integrity": f"sha512-new-{name}-{version}"}, **extra})
    fetch.calls = calls
    return fetch


def npm(folder, change=None, code=0):
    """A stand-in for npm that applies `change` to the lock file, with the commands it was given."""
    ran = []

    def run(argv, cwd=None, **_):
        ran.append(argv)
        path = folder / "package-lock.json"
        if change and code == 0:
            data = json.loads(path.read_text())
            change(data)
            path.write_text(json.dumps(data))
        return SimpleNamespace(returncode=code, stdout="", stderr="npm error code ERESOLVE" if code else "")
    run.ran = ran
    return run


@pytest.fixture
def project(tmp_path):
    def make(root, **places):
        (tmp_path / "package.json").write_text(json.dumps({"name": "shop", **root}))
        (tmp_path / "package-lock.json").write_text(json.dumps(lock(root, **places), indent=2) + "\n")
        return tmp_path / "package-lock.json"
    return make


@pytest.mark.parametrize("asked, inside, outside", [
    ("^1.2.3", "1.9.0", "2.0.0"), ("^1.2.3", "1.2.3", "1.2.2"), ("^0.2.3", "0.2.9", "0.3.0"),
    ("^0.0.3", "0.0.3", "0.0.4"), ("^0", "0.9.9", "1.0.0"), ("^0.0", "0.0.9", "0.1.0"), ("^1.x", "1.0.0", "2.0.0"),
    ("~1.2.3", "1.2.9", "1.3.0"), ("~1.2", "1.2.0", "1.3.0"), ("~1", "1.9.0", "2.0.0"),
    ("1.2.3", "1.2.3", "1.2.4"), ("=1.2.3", "1.2.3", "1.2.2"), ("1.2", "1.2.9", "1.3.0"), ("1.x", "1.0.0", "0.9.9"),
    (">=1.2", "3.0.0", "1.1.9"), (">1.2", "1.3.0", "1.2.9"), (">1.2.3", "1.2.4", "1.2.3"),
    ("<2", "1.9.9", "2.0.0"), ("<=2", "2.9.9", "3.0.0"), ("<=2.1.0", "2.1.0", "2.1.1"),
    ("^1.0.0 || >=3 <4", "3.5.0", "2.0.0"), ("1.2.3 - 2", "2.9.0", "3.0.0"), ("1.2.3 - 2.3.4", "2.3.4", "2.3.5"),
    (">= 7.0.0, < 7.1.0", "7.0.6", "7.1.0"), ("= 1.4.0", "1.4.0", "1.4.1"), ("npm:other@^2.0.0", "2.1.0", "1.0.0"),
    ("npm:@scope/other@^2.0.0", "2.1.0", "3.0.0"), ("^1.2.3-beta.2", "1.2.3-beta.3", "1.2.4-beta.3"),
    (">=1.0.0", "1.0.0", "1.1.0-rc.1"), ("<2", "1.0.0", "2.0.0-rc.1"), ("~> 1.4.2", "1.4.9", "1.5.0")])
def test_a_range_admits_what_npm_admits(asked, inside, outside):
    assert nl.admits(asked, inside) is True
    assert nl.admits(asked, outside) is False


@pytest.mark.parametrize("asked", ["*", "", "x", "npm:other", " * "])
def test_a_range_for_any_version_admits_any_release(asked):
    assert nl.admits(asked, "0.0.1") is True and nl.admits(asked, "1.0.0-rc.1") is False


@pytest.mark.parametrize("asked", ["latest", "next", "git+https://example.org/a.git#1.2.3", "workspace:^1.0.0",
                                   "file:../a", "^1.2.3 and more", None])
def test_a_range_that_cannot_be_read_is_unknown(asked):
    assert nl.admits(asked, "1.2.3") is None


def test_a_version_that_cannot_be_read_is_unknown():
    assert nl.admits("^1.0.0", "a-branch") is None


def test_each_asker_finds_the_copy_node_would_give_it():
    packages = lock({"dependencies": {"a": "^1.0.0", "b": "^1.0.0"}},
                    a=entry("a", "1.0.0", dependencies={"b": "^2.0.0"}, devDependencies={"b": "^9.0.0"}),
                    a__b=entry("b", "2.0.0"), b=entry("b", "1.5.0"))["packages"]
    by = nl.askers(packages)
    assert by["node_modules/a/node_modules/b"] == [("node_modules/a", "^2.0.0")]
    assert by["node_modules/b"] == [("", "^1.0.0")]
    assert nl.copies(packages, "b") == ["node_modules/a/node_modules/b", "node_modules/b"]
    assert nl.chain(packages, by, "node_modules/a/node_modules/b") == "b@2.0.0 < a@1.0.0 < the project"


def test_a_workspace_folder_is_the_project_and_an_alias_is_its_real_package():
    packages = {"": {}, "apps/web": {"dependencies": {"short": "npm:real@^1.0.0"}, "devDependencies": {"tool": "1.x"}},
                "node_modules/web": {"link": True, "resolved": "apps/web"},
                "apps/web/node_modules/short": entry("real", "1.0.1", name="real"), "node_modules/tool": entry("tool", "1.0.0")}
    by = nl.askers(packages)
    assert nl.copies(packages, "real") == ["apps/web/node_modules/short"] and nl.copies(packages, "short") == []
    assert nl.chain(packages, by, "node_modules/tool") == "tool@1.0.0 < the project (apps/web)"


def test_the_first_version_no_alert_covers_can_be_past_the_first_repair():
    alerts, _ = nl.npm_alerts([alert("pool", "<= 2.1.0", "2.1.1"), alert("pool", "< 2.1.2", "2.1.2"),
                               alert("pool", ">= 3.0.0, < 3.0.4", "3.0.4")])
    assert nl.safe_version(alerts, "pool", "1.1.1") == "2.1.2"
    assert nl.safe_version(alerts, "pool", "3.0.0") == "3.0.4"
    assert nl.safe_version(alerts, "pool", "2.2.0") == "2.2.0"


def test_an_alert_with_no_repaired_version_leaves_the_copy_where_it_is():
    alerts, _ = nl.npm_alerts([alert("pool", ">= 0", None)])
    got = nl.plan(lock({"dependencies": {"pool": "^1.0.0"}}, pool=entry("pool", "1.1.1"))["packages"], alerts)
    assert got.moved == [] and got.held[0].needs is None and "alert 1" in got.held[0].why


def test_alerts_are_read_by_severity_and_other_formats_are_named():
    keep, left = nl.npm_alerts([alert("a", "< 2", "2.0.0"), alert("b", "< 2", "2.0.0", "low"),
                                alert("c", "< 2", "2.0.0", path="web/yarn.lock", number=7),
                                alert("d", "< 2", "2.0.0", state="fixed")], ["critical"])
    assert [x.name for x in keep] == ["a"] and left == ["alert 7, c in web/yarn.lock, which is not an npm lock file"]


def test_a_repair_moves_what_its_askers_admit_and_names_what_holds_the_rest(project):
    path = project({"dependencies": {"shell": "^1.0.0"}, "devDependencies": {"tester": "^2.0.0"}},
                   shell=entry("shell", "1.6.0", dependencies={"old": "^1.0.0"}), old=entry("old", "1.0.0"),
                   tester=entry("tester", "2.1.9", dev=True, dependencies={"pool": "^1.0.1"}),
                   pool=entry("pool", "1.1.1", dev=True))
    alerts, _ = nl.npm_alerts([alert("shell", "< 1.8.1", "1.8.1"), alert("pool", "< 2.1.2", "2.1.2", number=2)])
    run, fetch = npm(path.parent), registry(shell={"dependencies": {"fresh": "^3.0.0"}, "bin": "cli.js"})
    got = nl.repair(path, alerts, fetch=fetch, run=run, before=dt.date(2026, 1, 2))
    assert got.moved == [("node_modules/shell", "1.6.0", "1.8.1")]
    assert [(h.place, h.needs) for h in got.held] == [("node_modules/pool", "2.1.2")]
    assert got.held[0].why == "tester@2.1.9 asks for ^1.0.1 (tester@2.1.9 < the project)"
    now = nl.read(path)["packages"]
    assert now["node_modules/shell"] == {
        "version": "1.8.1", "resolved": f"{URL}shell/-/shell-1.8.1.tgz", "integrity": "sha512-new-shell-1.8.1",
        "license": "MIT", "dependencies": {"fresh": "^3.0.0"}, "bin": {"shell": "cli.js"}}
    assert now["node_modules/pool"]["version"] == "1.1.1"
    assert run.ran == [["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund",
                        "--before=2026-01-02"]]


def test_a_moved_package_can_free_what_it_held_back(project):
    path = project({"dependencies": {"outer": "^1.0.0"}},
                   outer=entry("outer", "1.0.0", dependencies={"inner": "~1.0.0"}), inner=entry("inner", "1.0.0"))
    alerts, _ = nl.npm_alerts([alert("outer", "< 1.1.0", "1.1.0"), alert("inner", "< 1.2.0", "1.2.0")])
    run = npm(path.parent)
    got = nl.repair(path, alerts, run=run, fetch=registry(outer={"dependencies": {"inner": "^1.0.0"}}, inner={}))
    assert [m[0] for m in got.moved] == ["node_modules/outer", "node_modules/inner"] and got.held == []
    assert len(run.ran) == 2


def test_a_copy_npm_brings_back_is_still_open(project):
    path = project({"dependencies": {"a": "^1.0.0"}}, a=entry("a", "1.0.0"))
    alerts, _ = nl.npm_alerts([alert("a", "< 1.1.0", "1.1.0")])

    def back(data):
        data["packages"]["node_modules/a"] = entry("a", "1.0.0")
    got = nl.repair(path, alerts, fetch=registry(a={}), run=npm(path.parent, back))
    assert [h.why for h in got.held] == ["npm brought it back when it settled the lock file"]


def test_a_dry_run_and_a_refused_entry_write_nothing(project):
    path = project({"dependencies": {"a": "^1.0.0"}}, a=entry("a", "1.0.0"))
    was, run = path.read_text(), npm(path.parent)
    alerts, _ = nl.npm_alerts([alert("a", "< 1.1.0", "1.1.0")])
    assert nl.repair(path, alerts, dry_run=True, fetch=registry(), run=run).moved == [("node_modules/a", "1.0.0", "1.1.0")]
    got = nl.repair(path, alerts, fetch=registry(a={"scripts": {"postinstall": "node x.js"}}), run=run)
    assert got.moved == [] and "runs a script when it is installed (postinstall), and 1.0.0 did not" in got.held[0].why
    got = nl.repair(path, alerts, fetch=registry(), run=run)
    assert "the registry has no a@1.1.0" in got.held[0].why
    assert path.read_text() == was and run.ran == []


def test_npm_settles_a_changed_package_json_first(project):
    path = project({"devDependencies": {"tester": "^2.0.0"}}, tester=entry("tester", "2.1.9"))
    (path.parent / "package.json").write_text(json.dumps({"devDependencies": {"tester": "^4.0.0"}}))

    def newer(data):
        data["packages"][""]["devDependencies"] = {"tester": "^4.0.0"}
        data["packages"]["node_modules/tester"] = entry("tester", "4.1.0")
    run = npm(path.parent, newer)
    alerts, _ = nl.npm_alerts([alert("tester", "< 3.2.6", "3.2.6")])
    assert nl.repair(path, alerts, fetch=registry(), run=run) == nl.Repair([], []) and len(run.ran) == 1


def test_npm_that_fails_is_said(project):
    path = project({"dependencies": {"a": "^1.0.0"}}, a=entry("a", "1.0.0"))
    alerts, _ = nl.npm_alerts([alert("a", "< 1.1.0", "1.1.0")])
    with pytest.raises(nl.Refused, match="ERESOLVE"):
        nl.repair(path, alerts, fetch=registry(a={}), run=npm(path.parent, code=1))


def test_an_entry_keeps_its_place_in_the_tree_and_the_checksum_is_the_registrys():
    packages = lock({}, x=entry("@scope/x", "1.0.0", name="@scope/x", devOptional=True, peer=True, hasInstallScript=True))["packages"]
    fetch = registry(**{"@scope/x": {"scripts": {"install": "make"}, "cpu": ["arm64"], "deprecated": "no"}})
    nl.set_entry(packages, "node_modules/x", "1.0.1", fetch)
    assert packages["node_modules/x"] == {
        "name": "@scope/x", "version": "1.0.1", "resolved": f"{URL}@scope/x/-/x-1.0.1.tgz",
        "integrity": "sha512-new-@scope/x-1.0.1", "devOptional": True, "peer": True, "hasInstallScript": True,
        "license": "MIT", "cpu": ["arm64"]}
    assert fetch.calls == [f"{URL}@scope%2Fx/1.0.1"]


@pytest.mark.parametrize("dist", [{"tarball": "https://example.org/a-1.1.0.tgz", "integrity": "sha512-a"},
                                  {"tarball": f"{URL}a/-/a-1.1.0.tgz"}])
def test_a_file_from_elsewhere_or_without_a_checksum_is_refused(dist):
    packages = lock({}, a=entry("a", "1.0.0"))["packages"]
    with pytest.raises(nl.Refused, match="names a file elsewhere or gives no checksum"):
        nl.set_entry(packages, "node_modules/a", "1.1.0", registry(a={"dist": dist}))


def test_a_copy_inside_its_parents_file_is_not_moved():
    packages = lock({"dependencies": {"big": "1.0.0"}}, big=entry("big", "1.0.0", dependencies={"a": "^1.0.0"}),
                    big__a={"version": "1.0.0", "inBundle": True})["packages"]
    alerts, _ = nl.npm_alerts([alert("a", "< 1.1.0", "1.1.0")])
    got = nl.plan(packages, alerts)
    assert got.moved == [] and got.held[0].why == "it came inside the file of big@1.0.0 < the project"
    with pytest.raises(nl.Refused, match="inside its parent's own file"):
        nl.set_entry(packages, "node_modules/big/node_modules/a", "1.1.0", registry(a={}))


def test_the_file_keeps_its_indent_and_its_letters(tmp_path):
    path = tmp_path / "package-lock.json"
    path.write_text('{\n\t"name": "café",\n\t"packages": {\n\t\t"": {}\n\t}\n}\n', encoding="utf-8")
    was = path.read_text(encoding="utf-8")
    nl.write(path, nl.read(path))
    assert path.read_text(encoding="utf-8") == was


def test_an_older_format_is_refused(tmp_path):
    (tmp_path / "package-lock.json").write_text('{"lockfileVersion": 1, "dependencies": {}}')
    with pytest.raises(nl.Refused, match="no packages map"):
        nl.read(tmp_path / "package-lock.json")


def test_what_a_change_brings():
    old = lock({}, a=entry("a", "1.0.0"), b=entry("b", "1.0.0"), c=entry("c", "1.0.0"), gone=entry("gone", "1.0.0"))
    new = lock({}, a=entry("a", "1.1.0", hasInstallScript=True), b=entry("b", "1.0.0", resolved="https://example.org/b.tgz"),
               c=entry("c", "1.0.0"), d={"version": "2.0.0", "resolved": f"{URL}d/-/d-2.0.0.tgz"},
               e={"version": "1.0.0", "inBundle": True})
    got = nl.changes(old["packages"], new["packages"])
    assert got.moved == [("node_modules/a", "1.0.0", "1.1.0"), ("node_modules/b", "1.0.0", "1.0.0")]
    assert [p for p, _, _ in got.added] == ["node_modules/d", "node_modules/e"]
    assert [p for p, _, _ in got.removed] == ["node_modules/gone"]
    assert (got.elsewhere, got.scripts, got.unchecked) == (["node_modules/b"], ["node_modules/a"], ["node_modules/d"])


def test_young_versions_are_named_and_an_unread_time_is_not_old():
    now = dt.datetime(2026, 1, 20, tzinfo=dt.timezone.utc)
    times = {"a": "Mon, 19 Jan 2026 00:00:00 GMT", "b": "Thu, 01 Jan 2026 00:00:00 GMT"}

    def fetch(url, method):
        name = url[len(URL):].split("/")[0]
        return ({"Last-Modified": times[name]}, "") if name in times else None
    packages = lock({}, a=entry("a", "1.0.0"), b=entry("b", "1.0.0"), c=entry("c", "1.0.0"))["packages"]
    fresh, unknown = nl.young(packages, list(packages)[1:], 7, now=now, fetch=fetch)
    assert fresh == [("a@1.0.0", 1.0)] and unknown == ["c@1.0.0"]


def test_what_an_install_would_fetch_on_this_kind_of_machine():
    packages = lock({}, same=entry("same", "1.0.0"), new=entry("new", "1.0.0"), up=entry("up", "2.0.0"),
                    win=entry("win", "1.0.0", os=["win32"]), nomac=entry("nomac", "1.0.0", os=["!darwin"]),
                    musl=entry("musl", "1.0.0", libc=["musl"]), arm=entry("arm", "1.0.0", cpu=["arm64"]))["packages"]
    installed = lock({}, same=entry("same", "1.0.0"), up=entry("up", "1.0.0"), old=entry("old", "1.0.0"))["packages"]
    got = nl.download(packages, installed, system="Darwin", machine="arm64")
    assert (got.add, got.change, got.remove, got.same) == (
        ["node_modules/arm", "node_modules/new"], ["node_modules/up"], ["node_modules/old"], 1)
    assert len(nl.download(packages, {}, system="Linux", machine="x86_64").add) == 5


def put_installed(folder, record, **on_disk):
    """A node_modules folder whose packages have the versions `on_disk`, and npm's record of it."""
    for name, version in on_disk.items():
        (folder / "node_modules" / name).mkdir(parents=True)
        (folder / "node_modules" / name / "package.json").write_text(json.dumps({"name": name, "version": version}))
    (folder / nl.INSTALLED).write_text(json.dumps({"packages": {f"node_modules/{k}": v for k, v in record.items()}}))


def test_npms_record_of_the_installed_tree_is_put_back(project):
    path = project({"dependencies": {"a": "^1.0.0"}}, a=entry("a", "1.0.0"))
    put_installed(path.parent, {"a": entry("a", "1.0.0")}, a="1.0.0")
    kept = path.parent / nl.INSTALLED
    was = (kept.read_text(), kept.stat().st_mtime_ns)

    def also_the_record(_):       # what npm 11 does with --package-lock-only
        kept.write_text(json.dumps({"packages": {"node_modules/a": entry("a", "1.1.0")}}))
    alerts, _ = nl.npm_alerts([alert("a", "< 1.1.0", "1.1.0")])
    got = nl.repair(path, alerts, fetch=registry(a={}), run=npm(path.parent, also_the_record))
    assert got.moved and (kept.read_text(), kept.stat().st_mtime_ns) == was


def test_what_is_installed_is_read_from_the_folders_and_not_from_npms_record(tmp_path):
    packages = lock({}, a=entry("a", "1.1.0"), b=entry("b", "1.0.0"), c=entry("c", "1.0.0"))["packages"]
    put_installed(tmp_path, {"a": entry("a", "1.1.0"), "b": entry("b", "1.0.0"), "c": entry("c", "1.0.0"),
                             "old": entry("old", "1.0.0")}, a="1.0.0", b="1.0.0", old="1.0.0")
    got = nl.download(packages, nl.installed_in(tmp_path, packages), system="Linux", machine="x86_64")
    assert (got.add, got.change, got.remove, got.same) == (["node_modules/c"], ["node_modules/a"], ["node_modules/old"], 1)


def test_the_command_repairs_reads_and_compares(project, monkeypatch, capsys):
    path = project({"dependencies": {"a": "^1.0.0"}, "devDependencies": {"t": "^2.0.0"}},
                   a=entry("a", "1.0.0"), t=entry("t", "2.0.0", dev=True))
    folder = path.parent
    git = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "package.json", "package-lock.json"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "first"], check=True)
    from claude_ops import merge
    asked = []
    monkeypatch.setattr(merge, "security_alerts", lambda repo: asked.append(repo) or [
        alert("a", "< 1.1.0", "1.1.0"), alert("t", "< 3.0.0", "3.0.0", number=2), alert("a", "< 9", "9.0.0", "low", number=3)])
    monkeypatch.setattr(nl.dependency_bump, "registry_fetch", registry(a={}))
    argv = ["npm-lock", "repair", ".", "--repo", "owner/name", "--root", str(folder), "--severity", "critical"]
    assert cli.main([*argv, "--dry-run"]) == 3 and asked == ["owner/name"]
    assert "would move a 1.0.0 -> 1.1.0" in capsys.readouterr().out
    real = nl.repair
    monkeypatch.setattr(nl, "repair", lambda *x, **k: real(*x, **{**k, "fetch": registry(a={}), "run": npm(folder)}))
    assert cli.main(argv) == 3
    out = capsys.readouterr().out
    assert "moved a 1.0.0 -> 1.1.0" in out and "still open t 2.0.0, needs 3.0.0: the project asks for ^2.0.0" in out
    assert cli.main(["npm-lock", "changes", str(folder), "--base", "HEAD"]) == 0
    assert "1 moved, 0 added, 0 removed, of 2 in the file" in capsys.readouterr().out
    assert cli.main(["npm-lock", "why", str(folder), "t"]) == 0
    assert "2.0.0 at node_modules/t (dev)\n    '^2.0.0' asked by the project" in capsys.readouterr().out
    assert cli.main(["npm-lock", "download", str(folder)]) == 0
    assert "0 stay, 2 to add, 0 to change, 0 to remove (nothing is installed)" in capsys.readouterr().out
    assert cli.main(["npm-lock", "changes", str(folder), "--base", "no-such"]) == 1


def test_alerts_that_cannot_be_read_are_not_an_empty_list(monkeypatch, capsys):
    from claude_ops import merge
    monkeypatch.setattr(merge, "security_alerts", lambda repo: merge.Unreadable("GitHub refused the alerts", False))
    assert cli.main(["npm-lock", "repair", "--repo", "owner/name"]) == 1
    assert "GitHub refused the alerts" in capsys.readouterr().err
