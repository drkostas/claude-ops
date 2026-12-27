"""The shared npm release workflow, run step by step against a stand-in GitHub and a stand-in npm.

The jobs and steps are read from the workflow file itself, with their own conditions, so a change to the
file is what these tests see. Each job runs in a folder of its own, as on GitHub, and only the tarball it
uploads reaches the next one. tar and node are the real ones.
"""
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="the workflow's steps read package.json with node")

FILE = Path(__file__).resolve().parents[1] / ".github/workflows/npm-release.yml"
DOC = yaml.safe_load(FILE.read_text())
INPUTS = DOC.get("on", DOC.get(True))["workflow_call"]["inputs"]   # YAML 1.1 reads a bare `on` as True

GH = r'''#!/usr/bin/env python3
import json, os, shutil, sys
from pathlib import Path
hub = Path(os.environ["HUB"]); a = sys.argv[1:]
with open(hub / "calls", "a") as f: f.write("gh " + " ".join(a) + "\n")
if os.environ.get("GH_DOWN"): sys.exit("HTTP 502: bad gateway")
verb, tag = a[1], a[2]
home = hub / "releases" / tag
if verb == "view":
    if not home.is_dir(): sys.exit("release not found")
    print(next((p.name for p in sorted(home.iterdir()) if p.name.endswith(".tgz")), ""))
elif verb == "download":
    to = Path(a[a.index("--dir") + 1]); to.mkdir(parents=True, exist_ok=True)
    shutil.copy(home / a[a.index("--pattern") + 1], to)
elif verb == "create":
    home.mkdir(parents=True); shutil.copy(a[3], home)
    shutil.copy(a[a.index("--notes-file") + 1], hub / "notes")
elif verb == "upload":
    shutil.copy(a[3], home)
'''
NPM = r'''#!/usr/bin/env python3
import io, json, os, shutil, sys, tarfile
from pathlib import Path
hub = Path(os.environ["HUB"]); a = sys.argv[1:]
with open(hub / "calls", "a") as f: f.write("npm " + " ".join(a) + "\n")
have = hub / "npm.json"; known = json.loads(have.read_text())
if a[0] == "view":
    if os.environ.get("NPM_DOWN"): sys.exit("npm error code ECONNRESET")
    looks = (hub / "calls").read_text().count("--prefer-online")
    if a[1] in known and looks >= int(os.environ.get("NPM_SHOWS_AFTER", 0)): print(a[1].rsplit("@", 1)[1])
    elif os.environ.get("NPM_EMPTY"): pass
    else: sys.exit("npm error code E404\nnpm error 404 No match found for version")
elif a[0] == "pack":
    p = json.loads(Path("package.json").read_text())
    if not a[1].startswith("-"):                              # a version npm already has, taken from npm
        of, version = a[1].rsplit("@", 1); p = {"name": of, "version": version, "made": "npm"}
        Path(os.environ["HUB"], "package.json").write_text(json.dumps(p)); os.chdir(os.environ["HUB"])
    name = p["name"].lstrip("@").replace("/", "-") + "-" + p["version"] + ".tgz"
    with tarfile.open(Path(a[a.index("--pack-destination") + 1]) / name, "w:gz") as t:
        t.add("package.json", "package/package.json")
    print(json.dumps([{"filename": name}]))
elif a[0] == "publish":
    with tarfile.open(a[1]) as t: p = json.load(t.extractfile("package/package.json"))
    known[p["name"] + "@" + p["version"]] = {"file": Path(a[1]).name,
        "provenance": os.environ.get("NPM_CONFIG_PROVENANCE"), "from": p.get("made", "")}
    have.write_text(json.dumps(known))
'''


class Run:
    """One run of the workflow in a repository of its own."""

    def __init__(self, tmp, name="tool", version="1.2.0", **inputs):
        self.tmp, self.name, self.version = tmp, name, version
        self.inputs = {k: v["default"] for k, v in INPUTS.items()} | {"before-pack": ""} | inputs
        self.hub, self.bin, self.repo = tmp / "hub", tmp / "bin", tmp / "repo"
        for d in (self.hub / "releases", self.bin, self.repo):
            d.mkdir(parents=True)
        (self.hub / "npm.json").write_text("{}")
        (self.hub / "calls").write_text("")
        for tool, text in (("gh", GH), ("npm", NPM), ("sleep", "#!/bin/sh\n")):   # no test waits for real
            (self.bin / tool).write_text(text)
            (self.bin / tool).chmod(0o755)
        self.folder = self.repo / self.inputs["directory"]
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / "package.json").write_text(json.dumps({"name": name, "version": version, "made": "here"}))

    def released(self, tarball=True, made="earlier", version=None):
        """GitHub already has the release, with or without its tarball."""
        home = self.hub / "releases" / (self.inputs["tag-prefix"] + self.version)
        home.mkdir()
        if tarball:
            inside = self.tmp / "inside.json"
            inside.write_text(json.dumps({"name": self.name, "version": version or self.version, "made": made}))
            with tarfile.open(home / f"{self.name.lstrip('@').replace('/', '-')}-{self.version}.tgz", "w:gz") as t:
                t.add(inside, "package/package.json")
        return self

    def on_npm(self):
        (self.hub / "npm.json").write_text(json.dumps({f"{self.name}@{self.version}": {"file": "old"}}))
        return self

    def expr(self, text, known):
        """The value of one GitHub expression, with `known` holding what each context has."""
        def one(m):
            now = known
            for part in m.group(0).split("."):
                now = now.get(part, "") if isinstance(now, dict) else ""
            return repr(now)
        text = re.sub(r"\b(?:steps|needs|inputs|vars|github|runner)(?:\.[\w-]+)+", one, text)
        return eval(text.replace("||", " or ").replace("&&", " and "), {})   # the repository's own file

    def value(self, text, known):
        """`text` with what GitHub puts in the place of each ${{ ... }}."""
        def one(m):
            v = self.expr(m.group(1).strip(), known)
            return str(v).lower() if isinstance(v, bool) else str(v)
        return re.sub(r"\$\{\{(.*?)\}\}", one, str(text))

    def go(self, publish=True, ref=("branch", "main"), **extra):
        self.ran, self.text, self.failed, self.jobs = [], "", None, []
        needs, kept = {}, {}
        for name, job in DOC["jobs"].items():
            temp, empty = self.tmp / name / "temp", self.tmp / name / "work"
            temp.mkdir(parents=True)
            empty.mkdir()
            uses = [step.get("uses", "") for step in job["steps"]]
            where = self.folder if any(u.startswith("actions/checkout@") for u in uses) else empty
            steps = {}
            known = {"inputs": self.inputs, "needs": needs, "steps": steps, "runner": {"temp": str(temp)},
                     "github": {"token": "stand-in"}, "vars": {"NPM_PUBLISH": "true" if publish else ""}}
            if not self.expr(job.get("if", "True"), known):
                continue
            self.jobs.append(name)
            for step in job["steps"]:
                if not self.expr(step.get("if", "True"), known):
                    continue
                with_ = {k: self.value(v, known) for k, v in step.get("with", {}).items()}
                if step.get("uses", "").startswith("actions/upload-artifact@"):
                    assert re.fullmatch(r"[\w.-]+", with_["name"]) and list(Path(with_["path"]).iterdir())
                    kept[with_["name"]] = shutil.copytree(with_["path"], self.tmp / "kept" / with_["name"])
                elif step.get("uses", "").startswith("actions/download-artifact@"):
                    shutil.copytree(kept[with_["name"]], with_["path"])
                if "run" not in step or "name" not in step:
                    continue
                out = self.tmp / "output"
                out.write_text("")
                env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.tmp), "HUB": str(self.hub),
                       "GITHUB_OUTPUT": str(out), "GITHUB_REPOSITORY": "someone/tool", "RUNNER_TEMP": str(temp),
                       "GITHUB_REF_TYPE": ref[0], "GITHUB_REF_NAME": ref[1], "GITHUB_SHA": "a1b2c3", **extra}
                for k, v in {**job.get("env", {}), **step.get("env", {})}.items():
                    env[k] = self.value(v, known)
                r = subprocess.run(["bash", "-c", step["run"]], cwd=where, env=env, capture_output=True, text=True)
                self.ran.append(step["name"])
                self.text += r.stdout + r.stderr
                if r.returncode:
                    self.failed = step["name"]
                    return self
                steps[step.get("id", step["name"])] = {
                    "outputs": dict(l.split("=", 1) for l in out.read_text().splitlines())}
            needs[name] = {"outputs": {k: self.value(v, known) for k, v in job.get("outputs", {}).items()}}
        return self

    def inside(self, tag, file):
        """The package.json in a release's tarball."""
        with tarfile.open(self.hub / "releases" / tag / file) as t:
            return json.load(t.extractfile("package/package.json"))

    @property
    def npm(self):
        return json.loads((self.hub / "npm.json").read_text())

    @property
    def releases(self):
        return {p.name: sorted(f.name for f in p.iterdir()) for p in (self.hub / "releases").iterdir()}


def test_a_new_version_goes_to_both(tmp_path):
    r = Run(tmp_path).go()
    assert r.failed is None, r.text
    assert r.releases == {"v1.2.0": ["tool-1.2.0.tgz"]}
    assert r.npm == {"tool@1.2.0": {"file": "tool-1.2.0.tgz", "provenance": "true", "from": "here"}}
    calls = (r.hub / "calls").read_text()
    assert "gh release create v1.2.0 " in calls and " --target a1b2c3 " in calls


def test_a_released_version_npm_lacks_is_published_from_the_releases_own_tarball(tmp_path):
    r = Run(tmp_path).released().go()
    assert r.failed is None, r.text
    assert r.npm == {"tool@1.2.0": {"file": "tool-1.2.0.tgz", "provenance": "false", "from": "earlier"}}
    calls = (r.hub / "calls").read_text()
    assert "npm pack" not in calls and "gh release create" not in calls


def test_nothing_is_done_when_both_have_it(tmp_path):
    r = Run(tmp_path).released().on_npm().go()
    assert r.failed is None and r.jobs == ["prepare"], r.jobs
    assert r.ran == ["What GitHub and npm have of this version"]


def test_npm_is_left_alone_until_publishing_is_on(tmp_path):
    r = Run(tmp_path).go(publish=False)
    assert r.failed is None, r.text
    assert r.releases == {"v1.2.0": ["tool-1.2.0.tgz"]} and r.npm == {}
    assert "npm does not have this version" in r.text


def test_a_release_without_a_tarball_gets_one(tmp_path):
    r = Run(tmp_path).released(tarball=False).go()
    assert r.failed is None, r.text
    assert r.releases == {"v1.2.0": ["tool-1.2.0.tgz"]} and "tool@1.2.0" in r.npm


@pytest.mark.parametrize("released", [False, True])
def test_a_version_github_lacks_is_released_with_npms_own_tarball(tmp_path, released):
    r = Run(tmp_path).on_npm()
    r = (r.released(tarball=False) if released else r).go()
    assert r.failed is None, r.text
    assert r.releases == {"v1.2.0": ["tool-1.2.0.tgz"]}
    assert r.inside("v1.2.0", "tool-1.2.0.tgz")["made"] == "npm"
    assert "Build, test and pack the new version" not in r.ran
    assert r.npm == {"tool@1.2.0": {"file": "old"}}


def test_a_scoped_package_in_a_folder_with_its_own_tag(tmp_path):
    r = Run(tmp_path, name="@me/tool", directory="packages/core", **{"tag-prefix": "core@v"}).go()
    assert r.failed is None, r.text
    assert r.releases == {"core@v1.2.0": ["me-tool-1.2.0.tgz"]} and "@me/tool@1.2.0" in r.npm


def test_npm_may_take_minutes_to_show_what_it_took(tmp_path):
    r = Run(tmp_path).released().go(NPM_SHOWS_AFTER="25")   # 25 looks, 10 seconds apart
    assert r.failed is None and "npm has tool 1.2.0" in r.text, r.text


def test_npm_answers_a_missing_version_with_nothing(tmp_path):
    r = Run(tmp_path).released().go(NPM_EMPTY="1")
    assert "tool@1.2.0" in r.npm, r.text


@pytest.mark.parametrize("down", ["GH_DOWN", "NPM_DOWN"])
def test_no_answer_is_not_read_as_missing(tmp_path, down):
    r = Run(tmp_path).released().go(**{down: "1"})
    assert r.failed == "What GitHub and npm have of this version"
    assert "did not say whether" in r.text and r.npm == {}


def test_a_tag_that_is_not_the_packages_version_is_refused(tmp_path):
    r = Run(tmp_path).go(ref=("tag", "v1.3.0"))
    assert r.failed and "package.json makes it v1.2.0" in r.text and r.releases == {}


def test_a_tarball_of_another_version_is_not_published(tmp_path):
    r = Run(tmp_path).released(version="1.1.0").go()
    assert r.failed == "The tarball holds this version" and r.npm == {}, r.text


def test_a_failing_build_releases_nothing(tmp_path):
    r = Run(tmp_path, **{"before-pack": "false && true"}).go()
    assert r.failed == "Build, test and pack the new version"
    assert r.releases == {} and r.npm == {}


def test_a_package_that_stays_on_github_never_reaches_npm(tmp_path):
    r = Run(tmp_path, npm=False).go()
    assert r.failed is None, r.text
    assert r.releases == {"v1.2.0": ["tool-1.2.0.tgz"]} and r.npm == {}
    assert "npm publish" not in (r.hub / "calls").read_text()


def test_only_the_job_that_builds_nothing_may_write():
    jobs = DOC["jobs"]
    assert DOC["permissions"] == {"contents": "read"} and jobs["prepare"]["permissions"] == {"contents": "read"}
    assert jobs["release"]["permissions"] == {"contents": "write", "id-token": "write"}


def test_the_job_that_may_publish_runs_no_code_of_the_package():
    steps = DOC["jobs"]["release"]["steps"]
    assert not [s for s in steps if s.get("uses", "").startswith("actions/checkout@")]
    text = json.dumps(DOC["jobs"]["release"])
    assert "before-pack" not in text and "BEFORE_PACK" not in text
    runs = [re.sub(r'\becho "[^"]*"', "", s.get("run", "")) for s in steps]   # what a step says is no command
    npm = [c for run in runs for c in re.findall(r"\bn(?:pm|px) [^|;)\n]+", run)]
    assert [c.split()[1] for c in npm] == ["install", "publish", "view"], npm
    assert npm[0].split()[2] == "-g" and "--ignore-scripts" in npm[1]


def test_the_build_sees_no_token():
    job = DOC["jobs"]["prepare"]
    checkout = next(s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@"))
    build = next(s for s in job["steps"] if "BEFORE_PACK" in s.get("env", {}))
    assert checkout["with"]["persist-credentials"] is False
    assert "env" not in job and set(build["env"]) == {"BEFORE_PACK"} and "token" not in build["run"].lower()
