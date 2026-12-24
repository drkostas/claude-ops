"""The shared npm release workflow, run step by step against a stand-in GitHub and a stand-in npm.

The steps are read from the workflow file itself, with their own conditions, so a change to the file
is what these tests see. git, tar and node are the real ones.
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
    if a[1] in known: print(a[1].rsplit("@", 1)[1])
    elif os.environ.get("NPM_EMPTY"): pass
    else: sys.exit("npm error code E404\nnpm error 404 No match found for version")
elif a[0] == "pack":
    p = json.loads(Path("package.json").read_text())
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
    """One run of the workflow in a repository of its own, whose origin is a bare repository."""

    def __init__(self, tmp, name="tool", version="1.2.0", **inputs):
        self.tmp, self.name, self.version = tmp, name, version
        self.inputs = {k: v["default"] for k, v in INPUTS.items()} | {"before-pack": ""} | inputs
        self.hub, self.bin, self.repo = tmp / "hub", tmp / "bin", tmp / "repo"
        for d in (self.hub / "releases", self.bin, self.repo, tmp / "temp"):
            d.mkdir(parents=True)
        (self.hub / "npm.json").write_text("{}")
        (self.hub / "calls").write_text("")
        for tool, text in (("gh", GH), ("npm", NPM)):
            (self.bin / tool).write_text(text)
            (self.bin / tool).chmod(0o755)
        self.folder = self.repo / self.inputs["directory"]
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / "package.json").write_text(json.dumps({"name": name, "version": version, "made": "here"}))
        self.git("init", "-q", "--bare", str(tmp / "origin.git"), cwd=tmp)
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm", "one")
        self.git("remote", "add", "origin", str(tmp / "origin.git"))

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, check=True, capture_output=True, text=True).stdout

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

    def value(self, text, steps, publish):
        """What GitHub puts in the place of each ${{ ... }}."""
        def one(m):
            expr = m.group(1).strip()
            if expr == "steps.state.outputs.released_tarball == ''":
                return str(steps["state"].get("released_tarball", "") == "").lower()
            for part in expr.split("||"):
                part = part.strip()
                if part.startswith("inputs."):
                    found = self.inputs[part[7:]]
                    found = str(found).lower() if isinstance(found, bool) else found
                elif part.startswith("steps."):
                    _, step, _, key = part.split(".")
                    found = steps.get(step, {}).get(key, "")
                elif part == "github.token":
                    found = "stand-in"
                else:
                    raise AssertionError(f"the test does not know {part}")
                if found:
                    return found
            return ""
        return re.sub(r"\$\{\{(.*?)\}\}", one, str(text))

    def wanted(self, cond, steps, publish):
        for part in (cond or "").split("&&"):
            if not part.strip():
                continue
            left, op, right = re.fullmatch(r"\s*(\S+) (==|!=) '(.*)'\s*", part).groups()
            if left == "vars.NPM_PUBLISH":
                now = "true" if publish else ""
            else:
                _, step, _, key = left.split(".")
                now = steps.get(step, {}).get(key, "")
            if (now == right) != (op == "=="):
                return False
        return True

    def go(self, publish=True, ref=("branch", "main"), **extra):
        steps, self.ran, self.text = {}, [], ""
        job = DOC["jobs"]["release"]
        for step in job["steps"]:
            if "run" not in step or "name" not in step or not self.wanted(step.get("if"), steps, publish):
                continue
            out = self.tmp / "output"
            out.write_text("")
            env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.tmp), "HUB": str(self.hub),
                   "GITHUB_OUTPUT": str(out), "GITHUB_REPOSITORY": "someone/tool", "RUNNER_TEMP": str(self.tmp / "temp"),
                   "GITHUB_REF_TYPE": ref[0], "GITHUB_REF_NAME": ref[1], **extra}
            for k, v in {**job["env"], **step.get("env", {})}.items():
                env[k] = self.value(v, steps, publish)
            r = subprocess.run(["bash", "-c", step["run"]], cwd=self.folder, env=env, capture_output=True, text=True)
            self.ran.append(step["name"])
            self.text += r.stdout + r.stderr
            if r.returncode:
                self.failed = step["name"]
                return self
            steps[step.get("id", step["name"])] = dict(l.split("=", 1) for l in out.read_text().splitlines())
        self.failed = None
        return self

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
    assert "v1.2.0" in r.git("ls-remote", "--tags", "origin")


def test_a_released_version_npm_lacks_is_published_from_the_releases_own_tarball(tmp_path):
    r = Run(tmp_path).released().go()
    assert r.failed is None, r.text
    assert r.npm == {"tool@1.2.0": {"file": "tool-1.2.0.tgz", "provenance": "false", "from": "earlier"}}
    calls = (r.hub / "calls").read_text()
    assert "npm pack" not in calls and "gh release create" not in calls


def test_nothing_is_done_when_both_have_it(tmp_path):
    r = Run(tmp_path).released().on_npm().go()
    assert r.failed is None and r.ran == ["What GitHub and npm have of this version"], r.ran


def test_npm_is_left_alone_until_publishing_is_on(tmp_path):
    r = Run(tmp_path).go(publish=False)
    assert r.failed is None, r.text
    assert r.releases == {"v1.2.0": ["tool-1.2.0.tgz"]} and r.npm == {}
    assert "npm does not have this version" in r.text


def test_a_release_without_a_tarball_gets_one(tmp_path):
    r = Run(tmp_path).released(tarball=False).go()
    assert r.failed is None, r.text
    assert r.releases == {"v1.2.0": ["tool-1.2.0.tgz"]} and "tool@1.2.0" in r.npm


def test_a_version_npm_has_and_github_lacks_is_released(tmp_path):
    r = Run(tmp_path).on_npm().go()
    assert r.failed is None, r.text
    assert r.releases == {"v1.2.0": ["tool-1.2.0.tgz"]}
    assert r.npm == {"tool@1.2.0": {"file": "old"}}


def test_a_scoped_package_in_a_folder_with_its_own_tag(tmp_path):
    r = Run(tmp_path, name="@me/tool", directory="packages/core", **{"tag-prefix": "core-v"}).go()
    assert r.failed is None, r.text
    assert r.releases == {"core-v1.2.0": ["me-tool-1.2.0.tgz"]} and "@me/tool@1.2.0" in r.npm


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
    assert r.failed == "Take the tarball of the GitHub release" and r.npm == {}, r.text


def test_a_failing_build_releases_nothing(tmp_path):
    r = Run(tmp_path, **{"before-pack": "false && true"}).go()
    assert r.failed == "Build, test and pack the new version"
    assert r.releases == {} and r.npm == {}


def test_a_package_that_stays_on_github_never_reaches_npm(tmp_path):
    r = Run(tmp_path, npm=False).go()
    assert r.failed is None, r.text
    assert r.releases == {"v1.2.0": ["tool-1.2.0.tgz"]} and r.npm == {}
    assert "npm publish" not in (r.hub / "calls").read_text()


def test_the_job_may_ask_for_an_identity():
    assert DOC["permissions"] == {"contents": "write", "id-token": "write"}
