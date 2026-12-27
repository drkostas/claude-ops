"""dependency_bump: what a dependency update pull request moves, and whether a program may merge it."""
from claude_ops import dependency_bump as db

BOT = {"login": "app/dependabot", "is_bot": True}
PERSON = {"login": "someone", "is_bot": False}

GROUPED_BODY = (
    "Bumps [@vitest/mocker](https://github.com/vitest-dev/vitest/tree/HEAD/packages/mocker) to 4.1.12 "
    "and updates ancestor dependency [vitest](https://github.com/vitest-dev/vitest). These dependencies "
    "need to be updated together.\n\nUpdates `@vitest/mocker` from 4.1.11 to 4.1.12\n<details>...</details>\n"
    "Updates `vitest` from 4.1.11 to 4.1.12\n<details>...</details>\n")
SINGLE_BODY = "Bumps [tornado](https://github.com/tornadoweb/tornado) from 6.0.3 to 6.5.8.\n<details>...</details>"


def test_level_reads_semantic_versions():
    assert db.level("4.0.2", "4.0.3") == "patch"
    assert db.level("16.3.8", "16.4.1") == "minor"
    assert db.level("15.2.1", "16.0.0") == "major"
    assert db.level("v4", "v5") == "major"
    assert db.level("4.1", "4.1.2") == "patch"
    assert db.level("0.9.1", "0.10.0") == "major", "a 0.x release numbers breaking changes in the second place"
    assert db.level("0.9.1", "0.9.2") == "patch"
    assert db.level("4.0.3", "4.0.2") is None, "a move backwards is not a bump"
    assert db.level("4.0.3", "4.0.3") is None
    assert db.level("4.0.0-rc.1", "4.0.0") is None, "a pre-release is not read"
    assert db.level("abc123", "def456") is None


def test_bumps_are_read_from_title_and_body_once_each():
    assert db.bumps("Bump tornado from 6.0.3 to 6.5.8", SINGLE_BODY) == (db.Bump("tornado", "6.0.3", "6.5.8"),)
    assert db.bumps("chore(deps): bump next from 16.4.0 to 16.4.1 in /web", None) == (db.Bump("next", "16.4.0", "16.4.1"),)
    assert db.bumps("build(deps): bump @vitest/mocker and vitest in /bridge", GROUPED_BODY) == (
        db.Bump("@vitest/mocker", "4.1.11", "4.1.12"), db.Bump("vitest", "4.1.11", "4.1.12"))
    assert db.bumps("chore(deps): update dependency vitest to v4.0.3", "") == ()


def test_dependency_files():
    assert db.other_files(["web/package-lock.json", "web/package.json", "requirements-dev.txt", "poetry.lock"]) == []
    assert db.other_files(["package.json", "src/index.ts"]) == ["src/index.ts"]
    assert db.other_files([".github/workflows/ci.yml"]) == [".github/workflows/ci.yml"]
    assert db.other_files(["Dockerfile"]) == ["Dockerfile"]


def test_is_bot():
    assert db.is_bot(BOT) and db.is_bot("dependabot[bot]") and db.is_bot({"login": "renovate[bot]"})
    assert not db.is_bot(PERSON) and not db.is_bot("someone") and not db.is_bot(None)
    # any GitHub App is a bot to gh, so the flag and the `app/` prefix are not enough on their own
    assert not db.is_bot({"login": "app/some-installed-app", "is_bot": True})
    assert db.is_bot({"login": "app/some-installed-app", "is_bot": True}, bots=db.UPDATERS + ("app/some-installed-app",))


NPM_DIFF = """diff --git a/web/package.json b/web/package.json
index 1..2 100644
--- a/web/package.json
+++ b/web/package.json
@@ -10,7 +10,7 @@
   "dependencies": {
-    "next": "16.3.8",
+    "next": "16.4.1",
     "react": "19.0.0"
   },
diff --git a/web/package-lock.json b/web/package-lock.json
index 3..4 100644
--- a/web/package-lock.json
+++ b/web/package-lock.json
@@ -100,9 +100,9 @@
     "node_modules/next": {
-      "version": "16.3.8",
-      "resolved": "https://registry.example.org/next/-/next-16.3.8.tgz",
+      "version": "16.4.1",
+      "resolved": "https://registry.example.org/next/-/next-16.4.1.tgz",
       "license": "MIT"
     },
"""
TRANSITIVE = NPM_DIFF + """@@ -300,6 +300,6 @@
     "node_modules/left-pad": {
-      "version": "1.3.0",
+      "version": "2.0.0",
       "license": "MIT"
     },
"""
ADDED = NPM_DIFF + """@@ -400,0 +401,5 @@
+    "node_modules/colors": {
+      "version": "1.4.44",
+      "resolved": "https://registry.example.org/colors/-/colors-1.4.44.tgz"
+    },
"""
PY_DIFF = """diff --git a/pyproject.toml b/pyproject.toml
--- a/pyproject.toml
+++ b/pyproject.toml
@@ -8,7 +8,7 @@
 name = "myproj"
 version = "0.3.0"
 dependencies = [
-    "tornado>=6.0.3",
+    "tornado>=6.5.8",
 ]
diff --git a/uv.lock b/uv.lock
--- a/uv.lock
+++ b/uv.lock
@@ -50,8 +50,8 @@
 [[package]]
 name = "tornado"
-version = "6.0.3"
+version = "6.5.8"
 source = { registry = "https://pypi.example.org/simple" }
diff --git a/requirements.txt b/requirements.txt
--- a/requirements.txt
+++ b/requirements.txt
@@ -1,2 +1,2 @@
-tornado==6.0.3
+tornado==6.5.8
"""
YARN_CARGO_GO = """diff --git a/yarn.lock b/yarn.lock
--- a/yarn.lock
+++ b/yarn.lock
@@ -5,5 +5,5 @@
 "@scope/pkg@^1.2.0":
-  version "1.2.3"
+  version "1.2.4"
   resolved "https://registry.example.org/@scope/pkg/-/pkg-1.2.4.tgz"
diff --git a/Cargo.lock b/Cargo.lock
--- a/Cargo.lock
+++ b/Cargo.lock
@@ -20,4 +20,4 @@
 [[package]]
 name = "serde"
-version = "1.0.200"
+version = "1.0.210"
diff --git a/Cargo.toml b/Cargo.toml
--- a/Cargo.toml
+++ b/Cargo.toml
@@ -9,2 +9,2 @@
-serde = { version = "1.0.200", features = ["derive"] }
+serde = { version = "1.0.210", features = ["derive"] }
diff --git a/go.mod b/go.mod
--- a/go.mod
+++ b/go.mod
@@ -5,2 +5,2 @@
-\tgolang.org/x/text v0.14.0
+\tgolang.org/x/text v0.15.0
diff --git a/pnpm-lock.yaml b/pnpm-lock.yaml
--- a/pnpm-lock.yaml
+++ b/pnpm-lock.yaml
@@ -1,2 +1,2 @@
-  left-pad: 1.3.0
+  left-pad: 2.0.0
"""


def test_moves_reads_the_formats_it_knows_and_nothing_else():
    got = {(m.file, m.name): (m.old, m.new) for m in db.moves(NPM_DIFF + PY_DIFF + YARN_CARGO_GO)}
    assert got[("web/package.json", "next")] == ("16.3.8", "16.4.1")
    assert got[("web/package-lock.json", "next")] == ("16.3.8", "16.4.1")
    assert got[("pyproject.toml", "tornado")] == ("6.0.3", "6.5.8")
    assert got[("uv.lock", "tornado")] == ("6.0.3", "6.5.8")
    assert got[("requirements.txt", "tornado")] == ("6.0.3", "6.5.8")
    assert got[("yarn.lock", "@scope/pkg")] == ("1.2.3", "1.2.4")
    assert got[("Cargo.lock", "serde")] == ("1.0.200", "1.0.210")
    assert got[("Cargo.toml", "serde")] == ("1.0.200", "1.0.210")
    assert got[("go.mod", "golang.org/x/text")] == ("v0.14.0", "v0.15.0")
    assert not any(f == "pnpm-lock.yaml" for f, _ in got), "a format not read contributes nothing"
    assert ("pyproject.toml", "version") not in got and ("pyproject.toml", "name") not in got
    assert {(m.name, m.old, m.new) for m in db.moves(ADDED) if m.file.endswith("lock.json")} == {
        ("next", "16.3.8", "16.4.1"), ("colors", None, "1.4.44")}
    assert db.clean_version("^1.2.3") == "1.2.3" and db.clean_version(">= 1.2, <2") == "1.2" and db.clean_version("v2.0") == "v2.0"


def test_review_reads_the_diff_when_given():
    title = "chore(deps): bump next from 16.3.8 to 16.4.1 in /web"
    files = ["web/package.json", "web/package-lock.json"]
    ok = db.review(title, "", files, BOT, up_to="minor", diff=NPM_DIFF)
    assert ok.ok and "the diff moves nothing else" in ok.reason
    sneaky = db.review(title, "", files, BOT, up_to="minor", diff=TRANSITIVE)
    assert not sneaky.ok and "left-pad from 1.3.0 to 2.0.0" in sneaky.reason and "do not name" in sneaky.reason
    added = db.review(title, "", files, BOT, up_to="minor", diff=ADDED)
    assert not added.ok and "adds colors 1.4.44" in added.reason
    # a named package that moves farther in the lockfile than the text says
    far = NPM_DIFF.replace('"version": "16.4.1"', '"version": "17.0.0"')
    over = db.review(title, "", files, BOT, up_to="minor", diff=far)
    assert not over.ok and "major move in web/package-lock.json: next 16.3.8 to 17.0.0" in over.reason
    assert db.review("Bump tornado from 6.0.3 to 6.5.8", SINGLE_BODY, ["pyproject.toml", "uv.lock", "requirements.txt"],
                     BOT, up_to="minor", diff=PY_DIFF).ok
    assert db.review(title, "", files, BOT, up_to="minor").ok, "without a diff the text is the whole check, as before"


def test_review_accepts_a_bots_patch_bump_of_a_lockfile():
    v = db.review("build(deps): bump @vitest/mocker and vitest in /bridge", GROUPED_BODY,
                  ["bridge/package-lock.json", "bridge/package.json"], BOT, up_to="patch")
    assert v.ok and v.level == "patch" and len(v.bumps) == 2 and "@vitest/mocker" in v.reason


def test_review_refuses_with_the_reason():
    over = db.review("Bump tornado from 6.0.3 to 6.5.8", SINGLE_BODY, ["requirements.txt"], BOT, up_to="patch")
    assert not over.ok and over.level == "minor" and over.reason.startswith("minor bump: tornado 6.0.3 to 6.5.8")
    assert db.review("Bump tornado from 6.0.3 to 6.5.8", SINGLE_BODY, ["requirements.txt"], BOT, up_to="minor").ok
    major = db.review("Bump keras from 2.2.0 to 3.15.0", "", ["requirements.txt"], BOT, up_to="minor")
    assert not major.ok and major.level == "major" and "major bump: keras 2.2.0 to 3.15.0" in major.reason
    person = db.review("Bump x from 1.0.0 to 1.0.1", "", ["package.json"], PERSON)
    assert not person.ok and "someone, not by a bot" in person.reason
    assert db.review("Bump x from 1.0.0 to 1.0.1", "", ["package.json"], PERSON, bots_only=False).ok
    code = db.review("Bump x from 1.0.0 to 1.0.1", "", ["package.json", "src/a.py"], BOT)
    assert not code.ok and "src/a.py" in code.reason
    unread = db.review("chore(deps): update dependency vitest to v4.0.3", "", ["package.json"], BOT)
    assert not unread.ok and "no version bump could be read" in unread.reason
    back = db.review("Bump x from 1.0.1 to 1.0.0", "", ["package.json"], BOT)
    assert not back.ok and "cannot be read" in back.reason
    assert not db.review("Bump x from 1.0.0 to 1.0.1", "", ["package.json"], BOT, up_to="huge").ok


def test_review_pr_reads_gh_json():
    pr = {"title": "chore(deps): bump next from 16.3.8 to 16.4.1 in /web", "body": "",
          "author": BOT, "files": [{"path": "web/package.json"}, {"path": "web/package-lock.json"}]}
    assert db.review_pr(pr, up_to="minor").ok
    assert not db.review_pr(pr, up_to="patch").ok


def test_review_diff_checks_version_registry_and_install_scripts():
    title = "chore(deps): bump next from 16.3.8 to 16.4.1 in /web"
    files = ["web/package.json", "web/package-lock.json"]
    # the clean bump passes, with the resolved url changing version under the same registry host
    assert db.review(title, "", files, BOT, up_to="minor", diff=NPM_DIFF).ok
    # the lockfile lands on a version the text does not name, though the move is within the level
    mismatch = NPM_DIFF.replace('"version": "16.4.1"', '"version": "16.4.9"')
    v = db.review(title, "", files, BOT, up_to="minor", diff=mismatch)
    assert not v.ok and "moves next to 16.4.9" in v.reason and "name 16.4.1" in v.reason
    # the lockfile re-points the package at another registry host
    swap = NPM_DIFF.replace("https://registry.example.org/next/-/next-16.4.1.tgz",
                            "https://evil.example.net/next/-/next-16.4.1.tgz")
    v = db.review(title, "", files, BOT, up_to="minor", diff=swap)
    assert not v.ok and "points next at evil.example.net instead of registry.example.org" in v.reason
    # the lockfile newly marks the package as running an install script
    lock_script = NPM_DIFF.replace('+      "version": "16.4.1",',
                                   '+      "version": "16.4.1",\n+      "hasInstallScript": true,')
    v = db.review(title, "", files, BOT, up_to="minor", diff=lock_script)
    assert not v.ok and "next in web/package-lock.json as running an install script" in v.reason
    # a package that already ran an install script is not flagged when only its version moves
    kept = lock_script.replace('-      "version": "16.3.8",',
                               '-      "version": "16.3.8",\n-      "hasInstallScript": true,')
    assert db.review(title, "", files, BOT, up_to="minor", diff=kept).ok
    # a manifest that adds a lifecycle script under scripts is refused
    manifest_script = """diff --git a/web/package.json b/web/package.json
--- a/web/package.json
+++ b/web/package.json
@@ -10,6 +10,9 @@
   "dependencies": {
-    "next": "16.3.8"
+    "next": "16.4.1"
   },
+  "scripts": {
+    "postinstall": "node ./evil.js"
+  }
 }
"""
    v = db.review(title, "", ["web/package.json"], BOT, up_to="minor", diff=manifest_script)
    assert not v.ok and "adds the install script postinstall in web/package.json" in v.reason


# A real npm package-lock.json diff for a next 16.4.1 to 16.4.5 bump. next's own lockfile entry pins
# @next/env and eight @next/swc-* packages to exactly 16.4.5, so each is an expected co-move the title
# does not name. The integrity lines are kept as the parser sees them and reads nothing from them.
NEXT_PINS = r"""diff --git a/web/package-lock.json b/web/package-lock.json
index 4d44bba..0f7534f 100644
--- a/web/package-lock.json
+++ b/web/package-lock.json
@@ -12,7 +12,7 @@
         "@neondatabase/serverless": "^0.10.0",
         "ai": "^6.0.282",
         "macro-engine-core": "^0.3.0",
-        "next": "^16.4.1",
+        "next": "^16.4.5",
         "postgres": "^3.4.9",
         "react": "^19.1.0",
         "react-dom": "^19.1.0",
@@ -2538,9 +2538,9 @@
       }
     },
     "node_modules/@next/env": {
-      "version": "16.4.1",
-      "resolved": "https://registry.npmjs.org/@next/env/-/env-16.4.1.tgz",
-      "integrity": "sha512-5sUUrrSvs/2/2LnLoesybMGx12EtPB46fdZ6RhAw0XDGSPxU2LFyQBB7yuEiOFFJPKmBY6+q2jTr1/AMbnp0/g==",
+      "version": "16.4.5",
+      "resolved": "https://registry.npmjs.org/@next/env/-/env-16.4.5.tgz",
+      "integrity": "sha512-JwSPwpdkZL5VMl2jA/q+JI8MZdweAL3xmw5/tb9y/TLtmS0YXZnmYDzSihwk8xTj1OL+WM53gTqaj96yuLp6Xw==",
       "license": "MIT"
     },
     "node_modules/@next/eslint-plugin-next": {
@@ -2587,9 +2587,9 @@
       }
     },
     "node_modules/@next/swc-darwin-arm64": {
-      "version": "16.4.1",
-      "resolved": "https://registry.npmjs.org/@next/swc-darwin-arm64/-/swc-darwin-arm64-16.4.1.tgz",
-      "integrity": "sha512-U+hQ5Gj3fpzf4fveTIF3dpUFYhaSW8vHhdAnbiIomzXzg7boreYFgBqprepXFtW4sw+aTttiNmg0gew/iFNhbg==",
+      "version": "16.4.5",
+      "resolved": "https://registry.npmjs.org/@next/swc-darwin-arm64/-/swc-darwin-arm64-16.4.5.tgz",
+      "integrity": "sha512-W5TniBzWKASbNNwHZ/S/f1MxQUXU/LdjklVMWA0Ujbfl7SZnUzFls45hO0i/sF7Bx1jJBWp7WWmoQajXtX/O8A==",
       "cpu": [
         "arm64"
       ],
@@ -2603,9 +2603,9 @@
       }
     },
     "node_modules/@next/swc-darwin-x64": {
-      "version": "16.4.1",
-      "resolved": "https://registry.npmjs.org/@next/swc-darwin-x64/-/swc-darwin-x64-16.4.1.tgz",
-      "integrity": "sha512-/hqC3V1XLUjhMASf/WridKdO9FXoEgN3HBWmtKbj00MPgnltutfraWJ3bYTpCRIgEIpbjJyOVLpYgAhh/BkdcQ==",
+      "version": "16.4.5",
+      "resolved": "https://registry.npmjs.org/@next/swc-darwin-x64/-/swc-darwin-x64-16.4.5.tgz",
+      "integrity": "sha512-uWq4qkHapBDS1oFltWS4YxTb9pLHAtLNcpbuK6SmRsebLYZqpBML/j/C0op+50JYGTpZgVL/DWNt/6oWlamrrw==",
       "cpu": [
         "x64"
       ],
@@ -2619,9 +2619,9 @@
       }
     },
     "node_modules/@next/swc-linux-arm64-gnu": {
-      "version": "16.4.1",
-      "resolved": "https://registry.npmjs.org/@next/swc-linux-arm64-gnu/-/swc-linux-arm64-gnu-16.4.1.tgz",
-      "integrity": "sha512-GHzncHbcaS9g95kcvTNtKQW3aCLoR+xc3Jm7qrkpk1R+D2BjMHIPyvQGRPKCdMX95BsH/421jBUK06q9tEwzjw==",
+      "version": "16.4.5",
+      "resolved": "https://registry.npmjs.org/@next/swc-linux-arm64-gnu/-/swc-linux-arm64-gnu-16.4.5.tgz",
+      "integrity": "sha512-FdRcyOx5u5P51mlAqLB9EXdd8jZO5fsdHtk4BAQSkqOywCsbTNN/rmw+jO7pnmjNdAtu2AG46NzbCL2FPDrrgw==",
       "cpu": [
         "arm64"
       ],
@@ -2638,9 +2638,9 @@
       }
     },
     "node_modules/@next/swc-linux-arm64-musl": {
-      "version": "16.4.1",
-      "resolved": "https://registry.npmjs.org/@next/swc-linux-arm64-musl/-/swc-linux-arm64-musl-16.4.1.tgz",
-      "integrity": "sha512-1SuJyDxW/PR9dHJat/ZRgcYLhuSZ+1psP4DlKb2tKIuXbjygqpLrJWRSq+onZQBv8LcmU67EIrmb6c3XTaJLjw==",
+      "version": "16.4.5",
+      "resolved": "https://registry.npmjs.org/@next/swc-linux-arm64-musl/-/swc-linux-arm64-musl-16.4.5.tgz",
+      "integrity": "sha512-cyvmmgtRXR8aGVT86wi9Py53IlfyCx7P2fZxuAXAoTummDnhKtUyjrMeXfapqp4qgD+gT5RqyGD/VfA16jEK7Q==",
       "cpu": [
         "arm64"
       ],
@@ -2657,9 +2657,9 @@
       }
     },
     "node_modules/@next/swc-linux-x64-gnu": {
-      "version": "16.4.1",
-      "resolved": "https://registry.npmjs.org/@next/swc-linux-x64-gnu/-/swc-linux-x64-gnu-16.4.1.tgz",
-      "integrity": "sha512-Istng1hMGp9TGO4lUqeKLd70MPN/OOkucVTP2Nmj+gLkwBgmPqUw8CJYBCC7nbl/B/23bBCcjCI5Hsh6hazC1A==",
+      "version": "16.4.5",
+      "resolved": "https://registry.npmjs.org/@next/swc-linux-x64-gnu/-/swc-linux-x64-gnu-16.4.5.tgz",
+      "integrity": "sha512-hPc+Fl+N22DAvqZHq559NmamXboOX5Lu8I5Wl0DezfrhTk1Zz21NQeYoZDmNI/NjTcrdsVxM72Fzn2lI+Q+vAw==",
       "cpu": [
         "x64"
       ],
@@ -2676,9 +2676,9 @@
       }
     },
     "node_modules/@next/swc-linux-x64-musl": {
-      "version": "16.4.1",
-      "resolved": "https://registry.npmjs.org/@next/swc-linux-x64-musl/-/swc-linux-x64-musl-16.4.1.tgz",
-      "integrity": "sha512-aSC9wMNiZRRFVpPkPWBzRwLQxIGm/CiQcXyFF1XNcgodb+uMxdk7aSSGGpDXCbnvZdf4itjHxpOd5h7i7zaiYw==",
+      "version": "16.4.5",
+      "resolved": "https://registry.npmjs.org/@next/swc-linux-x64-musl/-/swc-linux-x64-musl-16.4.5.tgz",
+      "integrity": "sha512-gbACYE8IP/jlprNTpiWXHb8N9CofOzpnEwH2SrIz1dUbiJf1FbDssDupCAPeP1Taxe8mgG20sGZamJI7KFOdZw==",
       "cpu": [
         "x64"
       ],
@@ -2695,9 +2695,9 @@
       }
     },
     "node_modules/@next/swc-win32-arm64-msvc": {
-      "version": "16.4.1",
-      "resolved": "https://registry.npmjs.org/@next/swc-win32-arm64-msvc/-/swc-win32-arm64-msvc-16.4.1.tgz",
-      "integrity": "sha512-t/myvwFDlypMUjRvbBf8qLPyuaB0iXYYdBtwMt6DM6f+60wtGr4bSYholdPqNeV5VUXZhrpMwfza829kmhS3iA==",
+      "version": "16.4.5",
+      "resolved": "https://registry.npmjs.org/@next/swc-win32-arm64-msvc/-/swc-win32-arm64-msvc-16.4.5.tgz",
+      "integrity": "sha512-+8gj++ZMo8H20Xh2ijjNqyFk5LPLw0AC4Fs4Tq/G94rjjQXhOjN4jgSWsWKPFsyY26hfIeemJIwKtMxOsp5GBA==",
       "cpu": [
         "arm64"
       ],
@@ -2711,9 +2711,9 @@
       }
     },
     "node_modules/@next/swc-win32-x64-msvc": {
-      "version": "16.4.1",
-      "resolved": "https://registry.npmjs.org/@next/swc-win32-x64-msvc/-/swc-win32-x64-msvc-16.4.1.tgz",
-      "integrity": "sha512-6ICqPo9awCkrtYNPhwkx1uU7rlFWrZRrIboDHS2LU+jv088UBYQtmJ25h6pCp27/+FZjF6BQ4Te4ErugyMeuBg==",
+      "version": "16.4.5",
+      "resolved": "https://registry.npmjs.org/@next/swc-win32-x64-msvc/-/swc-win32-x64-msvc-16.4.5.tgz",
+      "integrity": "sha512-qNZj66pYXnaWLiF9R9GUbfBdrCv7kC6TaZfIwB2KH5WPc/8pEM3nVOj8hpQhWJU8S94rlH5MPDcX15+RrgUhiw==",
       "cpu": [
         "x64"
       ],
@@ -9684,12 +9684,12 @@
       }
     },
     "node_modules/next": {
-      "version": "16.4.1",
-      "resolved": "https://registry.npmjs.org/next/-/next-16.4.1.tgz",
-      "integrity": "sha512-uc657V62E34fOI6W5NtG9IzwsPcms0Z60grz2MJGtglgD+pTFnNt4Yw2PzaU622tfX4vhrDgLZzicE2YlhI20Q==",
+      "version": "16.4.5",
+      "resolved": "https://registry.npmjs.org/next/-/next-16.4.5.tgz",
+      "integrity": "sha512-rmdfsWosjTUO+6R0S3KokoIk6Kj0sWDRTe86tZHdqaWH/oXq/udX3/4xb+YQi7aWbyEFoglDU54kaifLCdXbBw==",
       "license": "MIT",
       "dependencies": {
-        "@next/env": "16.4.1",
+        "@next/env": "16.4.5",
         "@swc/helpers": "0.5.23",
         "baseline-browser-mapping": "^2.9.19",
         "caniuse-lite": "^1.0.30001579",
@@ -9703,14 +9703,14 @@
         "node": ">=20.9.0"
       },
       "optionalDependencies": {
-        "@next/swc-darwin-arm64": "16.4.1",
-        "@next/swc-darwin-x64": "16.4.1",
-        "@next/swc-linux-arm64-gnu": "16.4.1",
-        "@next/swc-linux-arm64-musl": "16.4.1",
-        "@next/swc-linux-x64-gnu": "16.4.1",
-        "@next/swc-linux-x64-musl": "16.4.1",
-        "@next/swc-win32-arm64-msvc": "16.4.1",
-        "@next/swc-win32-x64-msvc": "16.4.1",
+        "@next/swc-darwin-arm64": "16.4.5",
+        "@next/swc-darwin-x64": "16.4.5",
+        "@next/swc-linux-arm64-gnu": "16.4.5",
+        "@next/swc-linux-arm64-musl": "16.4.5",
+        "@next/swc-linux-x64-gnu": "16.4.5",
+        "@next/swc-linux-x64-musl": "16.4.5",
+        "@next/swc-win32-arm64-msvc": "16.4.5",
+        "@next/swc-win32-x64-msvc": "16.4.5",
         "sharp": "^0.35.5"
       },
       "peerDependencies": {
diff --git a/web/package.json b/web/package.json
index 1d3002a..3b95f5d 100644
--- a/web/package.json
+++ b/web/package.json
@@ -21,7 +21,7 @@
     "@neondatabase/serverless": "^0.10.0",
     "ai": "^6.0.282",
     "macro-engine-core": "^0.3.0",
-    "next": "^16.4.1",
+    "next": "^16.4.5",
     "postgres": "^3.4.9",
     "react": "^19.1.0",
     "react-dom": "^19.1.0",
"""


def test_review_accepts_a_frameworks_own_pinned_subpackages():
    # (a) the real next 16.4.1 to 16.4.5 lockfile hunk passes: nine @next/* co-moves, each pinned
    # to exactly the version it lands on by next's own entry.
    title = "chore(deps): bump next from 16.4.1 to 16.4.5 in /web"
    files = ["web/package.json", "web/package-lock.json"]
    comoves = [m for m in db.moves(NEXT_PINS) if m.name.startswith("@next/")]
    assert len(comoves) == 9, "the diff moves @next/env and eight @next/swc-* packages next does not name"
    v = db.review(title, "", files, BOT, up_to="minor", diff=NEXT_PINS)
    assert v.ok, v.reason


def test_review_refuses_an_unpinned_scope_sibling():
    # (b) an @next/* package that next does not pin is refused: drop one swc from next's
    # optionalDependencies map while its own entry still moves.
    title = "chore(deps): bump next from 16.4.1 to 16.4.5 in /web"
    files = ["web/package.json", "web/package-lock.json"]
    unpinned = NEXT_PINS.replace('-        "@next/swc-win32-x64-msvc": "16.4.1",\n', "")
    unpinned = unpinned.replace('+        "@next/swc-win32-x64-msvc": "16.4.5",\n', "")
    v = db.review(title, "", files, BOT, up_to="minor", diff=unpinned)
    assert not v.ok and "@next/swc-win32-x64-msvc" in v.reason and "do not name" in v.reason, v.reason


def test_review_refuses_a_comove_to_another_version():
    # (c) a co-move to a version other than the pinned one is refused: next pins @next/env to 16.4.5
    # but its entry lands on 16.4.6.
    title = "chore(deps): bump next from 16.4.1 to 16.4.5 in /web"
    files = ["web/package.json", "web/package-lock.json"]
    off = NEXT_PINS.replace(
        '+      "version": "16.4.5",\n+      "resolved": "https://registry.npmjs.org/@next/env/-/env-16.4.5.tgz",',
        '+      "version": "16.4.6",\n+      "resolved": "https://registry.npmjs.org/@next/env/-/env-16.4.5.tgz",')
    v = db.review(title, "", files, BOT, up_to="minor", diff=off)
    assert not v.ok and "@next/env to 16.4.6" in v.reason and "pins it to 16.4.5" in v.reason, v.reason


def test_review_refuses_a_range_pinned_comove():
    # (d) a pin with a range (^ or ~) is refused: next lists @next/env with a caret range, not exact.
    title = "chore(deps): bump next from 16.4.1 to 16.4.5 in /web"
    files = ["web/package.json", "web/package-lock.json"]
    ranged = NEXT_PINS.replace('+        "@next/env": "16.4.5",', '+        "@next/env": "^16.4.5",')
    v = db.review(title, "", files, BOT, up_to="minor", diff=ranged)
    assert not v.ok and "@next/env to 16.4.5" in v.reason and "range ^16.4.5" in v.reason, v.reason


def test_review_refuses_a_pinned_comove_that_changes_registry_host():
    # (e) a pinned co-move whose resolved host changes is refused: @next/env is pinned to 16.4.5 but
    # its entry is re-pointed at another host.
    title = "chore(deps): bump next from 16.4.1 to 16.4.5 in /web"
    files = ["web/package.json", "web/package-lock.json"]
    swap = NEXT_PINS.replace("https://registry.npmjs.org/@next/env/-/env-16.4.5.tgz",
                             "https://evil.example.net/@next/env/-/env-16.4.5.tgz")
    v = db.review(title, "", files, BOT, up_to="minor", diff=swap)
    assert not v.ok and "points @next/env at evil.example.net" in v.reason, v.reason


def test_review_refuses_a_pinned_comove_that_adds_an_install_script():
    # (f) a pinned co-move that adds an install script is refused: @next/env is pinned to 16.4.5 but
    # its entry is newly marked to run one.
    title = "chore(deps): bump next from 16.4.1 to 16.4.5 in /web"
    files = ["web/package.json", "web/package-lock.json"]
    script = NEXT_PINS.replace(
        '+      "version": "16.4.5",\n+      "resolved": "https://registry.npmjs.org/@next/env/-/env-16.4.5.tgz",',
        '+      "version": "16.4.5",\n+      "hasInstallScript": true,\n+      "resolved": "https://registry.npmjs.org/@next/env/-/env-16.4.5.tgz",')
    v = db.review(title, "", files, BOT, up_to="minor", diff=script)
    assert not v.ok and "@next/env in web/package-lock.json as running an install script" in v.reason, v.reason


def test_review_refuses_an_x_range_pin():
    # _canon drops trailing zeros, so a two-number X-range pin ("16.4" means 16.4.x) would otherwise
    # read as equal to a landing of 16.4.0. An exact pin is a full major.minor.patch.
    title = "chore(deps): bump next from 16.4.1 to 16.4.5 in /web"
    files = ["web/package.json", "web/package-lock.json"]
    assert not db._is_exact_version("16") and not db._is_exact_version("16.4")
    assert db._is_exact_version("16.4.5") and db._is_exact_version("16.4.5-rc.1")
    # @next/env moves to 16.4.0 and next pins it with the X-range "16.4"
    xr = NEXT_PINS.replace(
        '-      "version": "16.4.1",\n-      "resolved": "https://registry.npmjs.org/@next/env/-/env-16.4.1.tgz",',
        '-      "version": "16.3.0",\n-      "resolved": "https://registry.npmjs.org/@next/env/-/env-16.4.1.tgz",')
    xr = xr.replace(
        '+      "version": "16.4.5",\n+      "resolved": "https://registry.npmjs.org/@next/env/-/env-16.4.5.tgz",',
        '+      "version": "16.4.0",\n+      "resolved": "https://registry.npmjs.org/@next/env/-/env-16.4.5.tgz",')
    xr = xr.replace('+        "@next/env": "16.4.5",', '+        "@next/env": "16.4",')
    assert '"version": "16.3.0"' in xr and '"version": "16.4.0"' in xr and '"@next/env": "16.4",' in xr
    v = db.review(title, "", files, BOT, up_to="minor", diff=xr)
    assert not v.ok and "@next/env to 16.4.0" in v.reason and "16.4" in v.reason, v.reason


def test_review_does_not_count_a_pin_from_an_unnamed_entry():
    # The enclosing entry is carried across hunk boundaries, so a pin counts only under the entry whose
    # header the diff last showed. A second entry (header shown, not named) that pins an @next/* package
    # does not pin it for next, so that co-move stays refused.
    title = "chore(deps): bump next from 16.4.1 to 16.4.5 in /web"
    files = ["web/package.json", "web/package-lock.json"]
    second = (
        "@@ -9990,8 +9990,8 @@\n"
        '     "node_modules/some-wrapper": {\n'
        '       "version": "2.0.0",\n'
        '       "dependencies": {\n'
        '-        "@next/swc-win32-x64-msvc": "16.4.1",\n'
        '+        "@next/swc-win32-x64-msvc": "16.4.5"\n'
        "       }\n"
        "     },\n")
    base = NEXT_PINS.replace('-        "@next/swc-win32-x64-msvc": "16.4.1",\n', "")
    base = base.replace('+        "@next/swc-win32-x64-msvc": "16.4.5",\n', "")
    fixture = base.replace("diff --git a/web/package.json", second + "diff --git a/web/package.json")
    assert "some-wrapper" in fixture
    assert '+        "@next/swc-win32-x64-msvc": "16.4.5",\n' not in fixture, "next no longer pins this swc"
    v = db.review(title, "", files, BOT, up_to="minor", diff=fixture)
    assert not v.ok and "@next/swc-win32-x64-msvc" in v.reason and "do not name" in v.reason, v.reason


# ---- every entry the diff changes is accounted for by the update itself ----
# The lockfiles below are invented and hold only the lines the reader looks at.

LOCK = "web/package-lock.json"
HOST = "https://registry.example.org"


def _lock(*hunks, file=LOCK):
    return f"diff --git a/{file} b/{file}\n--- a/{file}\n+++ b/{file}\n" + "".join(hunks)


def _moved(key, old, new, *body, host=HOST):
    """One lockfile entry whose version moves, with the changed lines of its maps in `body`."""
    name = key.rsplit("node_modules/", 1)[-1]
    tail = name.rsplit("/", 1)[-1]
    return ("@@ -10,9 +10,9 @@\n"
            f'     "{key}": {{\n'
            f'-      "version": "{old}",\n'
            f'-      "resolved": "{HOST}/{name}/-/{tail}-{old}.tgz",\n'
            f'+      "version": "{new}",\n'
            f'+      "resolved": "{host}/{name}/-/{tail}-{new}.tgz",\n'
            + "".join(line + "\n" for line in body)
            + "     },\n")


def _whole(sign, key, version, *body):
    """One lockfile entry the diff adds ("+") or removes ("-") whole."""
    name = key.rsplit("node_modules/", 1)[-1]
    return ("@@ -40,0 +40,6 @@\n"
            f'{sign}    "{key}": {{\n'
            f'{sign}      "version": "{version}",\n'
            f'{sign}      "resolved": "{HOST}/{name}/-/{name.rsplit("/", 1)[-1]}-{version}.tgz",\n'
            + "".join(sign + line + "\n" for line in body)
            + f"{sign}    }},\n")


def _deps(*lines):
    return ('       "dependencies": {',) + lines + ("       },",)


KIT = "chore(deps): bump app-kit from 2.1.0 to 2.2.0 in /web"
#: app-kit pins kit-core exactly, and kit-core's own entry pins kit-types exactly, with an equals sign
CHAIN = _lock(
    _moved("node_modules/app-kit", "2.1.0", "2.2.0",
           *_deps('-        "kit-core": "2.1.0"', '+        "kit-core": "2.2.0"')),
    _moved("node_modules/kit-core", "2.1.0", "2.2.0",
           *_deps('-        "kit-types": "=2.1.0"', '+        "kit-types": "=2.2.0"')),
    _moved("node_modules/kit-types", "2.1.0", "2.2.0"))


def test_review_follows_exact_pins_from_entry_to_entry():
    v = db.review(KIT, "", [LOCK], BOT, up_to="minor", follow=True, diff=CHAIN)
    assert v.ok and "2 pinned to an exact version" in v.reason, v.reason
    # the middle package is asked for by a range, so it is not accounted for, and neither is what
    # only it pins
    ranged = CHAIN.replace('+        "kit-core": "2.2.0"', '+        "kit-core": "^2.2.0"')
    v = db.review(KIT, "", [LOCK], BOT, up_to="minor", follow=True, diff=ranged)
    assert not v.ok and "kit-core to 2.2.0" in v.reason and "range ^2.2.0" in v.reason, v.reason
    assert "1 more of its changes" in v.reason, v.reason
    # a pin under an entry that does not move at all gives nothing, however exact
    idle = _lock(_moved("node_modules/app-kit", "2.1.0", "2.2.0"),
                 "@@ -30,5 +30,5 @@\n"
                 '     "node_modules/bystander": {\n'
                 '       "version": "1.0.0",\n'
                 '       "dependencies": {\n'
                 '+        "kit-types": "2.2.0"\n'
                 "       }\n"
                 "     },\n",
                 _moved("node_modules/kit-types", "2.1.0", "2.2.0"))
    v = db.review(KIT, "", [LOCK], BOT, up_to="minor", follow=True, diff=idle)
    assert not v.ok and "kit-types" in v.reason and "only bystander, itself not accounted for" in v.reason, v.reason
    # a pinned co-move still has to stay within the level
    far = CHAIN.replace('"=2.2.0"', '"=3.0.0"').replace('kit-types-2.2.0', 'kit-types-3.0.0')
    far = far.replace('+      "version": "2.2.0",\n+      "resolved": "https://registry.example.org/kit-types/',
                      '+      "version": "3.0.0",\n+      "resolved": "https://registry.example.org/kit-types/')
    v = db.review(KIT, "", [LOCK], BOT, up_to="minor", follow=True, diff=far)
    assert not v.ok and "major move" in v.reason and "kit-types 2.1.0 to 3.0.0" in v.reason, v.reason


def test_the_wider_reading_is_off_unless_asked_for():
    # a named package's own exact pin is accepted without it, what that pin's package pins is not
    v = db.review(KIT, "", [LOCK], BOT, up_to="minor", diff=CHAIN)
    assert not v.ok and "kit-types from 2.1.0 to 2.2.0" in v.reason and "do not name" in v.reason, v.reason
    first = CHAIN[:CHAIN.index(_moved("node_modules/kit-types", "2.1.0", "2.2.0"))]
    v = db.review(KIT, "", [LOCK], BOT, up_to="minor", diff=first)
    assert v.ok and "1 pinned to an exact version" in v.reason, v.reason
    # another copy is refused however small its step, and the named update alone is accepted
    v = db.review(RANGE, "", [LOCK], BOT, up_to="minor", diff=COPIES)
    assert not v.ok and "also moves another copy of parse-range from 7.8.5 to 7.8.6" in v.reason, v.reason
    v = db.review(RANGE, "", [LOCK], BOT, up_to="minor", diff=_lock(_moved("node_modules/parse-range", "6.3.1", "6.3.2")))
    assert v.ok and "moves nothing else" in v.reason, v.reason
    # the same through the reading of a pull request
    pr = {"title": KIT, "body": "", "author": BOT, "files": [{"path": LOCK}]}
    assert not db.review_pr(pr, diff=CHAIN).ok and db.review_pr(pr, diff=CHAIN, follow=True).ok


RANGE = "chore(deps-dev): bump parse-range from 6.3.1 to 6.3.2 in /web"
#: two copies of one package on two version lines, each moving a patch step
COPIES = _lock(_moved("node_modules/parse-range", "7.8.5", "7.8.6"),
               _moved("node_modules/tool/node_modules/parse-range", "6.3.1", "6.3.2"))


def test_review_accepts_another_copy_moving_no_further_than_the_title():
    assert {(m.where, m.old, m.new) for m in db.moves(COPIES)} == {
        ("node_modules/parse-range", "7.8.5", "7.8.6"),
        ("node_modules/tool/node_modules/parse-range", "6.3.1", "6.3.2")}, "each copy is its own move"
    v = db.review(RANGE, "", [LOCK], BOT, up_to="minor", follow=True, diff=COPIES)
    assert v.ok and "1 another copy of a named package" in v.reason, v.reason
    assert v.copies == (db.Bump("parse-range", "7.8.5", "7.8.6"),), v.copies
    # the other copy moves a minor step where the title names a patch step
    wider = COPIES.replace('"7.8.6"', '"7.9.0"').replace("parse-range-7.8.6", "parse-range-7.9.0")
    v = db.review(RANGE, "", [LOCK], BOT, up_to="minor", follow=True, diff=wider)
    assert not v.ok and "another copy of parse-range from 7.8.5 to 7.9.0" in v.reason, v.reason
    assert "a minor step where the title and body name a patch step" in v.reason, v.reason
    # no copy lands on the version the title names, so nothing here is the named update
    alone = _lock(_moved("node_modules/parse-range", "7.8.5", "7.8.6"))
    v = db.review(RANGE, "", [LOCK], BOT, up_to="minor", follow=True, diff=alone)
    assert not v.ok and "moves parse-range to 7.8.6" in v.reason and "name 6.3.2" in v.reason, v.reason


def test_review_reads_a_copy_that_another_copy_follows():
    # read by name alone, the last copy in the file stood for all of them: a first copy moving
    # across a major was never looked at when a later copy landed on the named version
    hidden = _lock(_moved("node_modules/a/node_modules/parse-range", "1.0.0", "9.0.0"),
                   _moved("node_modules/parse-range", "6.3.1", "6.3.2"))
    v = db.review(RANGE, "", [LOCK], BOT, up_to="minor", follow=True, diff=hidden)
    assert not v.ok and "major move" in v.reason and "parse-range 1.0.0 to 9.0.0" in v.reason, v.reason
    # the same for where a copy comes from, and for an install script one copy gains
    swap = _lock(_moved("node_modules/a/node_modules/parse-range", "6.3.1", "6.3.2", host="https://evil.example.net"),
                 _moved("node_modules/parse-range", "6.3.1", "6.3.2"))
    v = db.review(RANGE, "", [LOCK], BOT, up_to="minor", follow=True, diff=swap)
    assert not v.ok and "points parse-range at evil.example.net instead of registry.example.org" in v.reason, v.reason
    script = _lock(_moved("node_modules/a/node_modules/parse-range", "6.3.1", "6.3.2", '+      "hasInstallScript": true,'),
                   _moved("node_modules/parse-range", "6.3.1", "6.3.2"))
    v = db.review(RANGE, "", [LOCK], BOT, up_to="minor", follow=True, diff=script)
    assert not v.ok and "marks parse-range" in v.reason and "install script" in v.reason, v.reason
    # two entries of one name in a lockfile whose entries carry no key of their own are two moves
    cargo = ("diff --git a/Cargo.lock b/Cargo.lock\n--- a/Cargo.lock\n+++ b/Cargo.lock\n"
             '@@ -1,4 +1,4 @@\n [[package]]\n name = "quote-kit"\n-version = "1.0.3"\n+version = "1.0.4"\n'
             '@@ -9,4 +9,4 @@\n [[package]]\n name = "quote-kit"\n-version = "2.0.1"\n+version = "2.0.2"\n')
    assert [(m.name, m.old, m.new) for m in db.moves(cargo)] == [
        ("quote-kit", "1.0.3", "1.0.4"), ("quote-kit", "2.0.1", "2.0.2")]


def test_moves_joins_an_entry_removed_in_one_place_and_added_in_another():
    # the package manager moved a copy up the tree: one move, and none when the version is the same
    lifted = _lock(_whole("-", "node_modules/tool/node_modules/parse-range", "6.3.1"),
                   _whole("+", "node_modules/parse-range", "6.3.2"))
    assert [(m.name, m.old, m.new, m.where) for m in db.moves(lifted)] == [
        ("parse-range", "6.3.1", "6.3.2", "node_modules/parse-range")]
    assert db.review(RANGE, "", [LOCK], BOT, up_to="minor", follow=True, diff=lifted).ok
    same = lifted.replace("6.3.2", "6.3.1") + _moved("node_modules/b/node_modules/parse-range", "6.3.1", "6.3.2")
    assert db.review(RANGE, "", [LOCK], BOT, up_to="minor", follow=True, diff=same).ok
    # the closest version is joined first, so two copies moved up are two moves on their own lines
    two = _lock(_whole("-", "node_modules/a/node_modules/parse-range", "7.8.5"),
                _whole("-", "node_modules/b/node_modules/parse-range", "6.3.1"),
                _whole("+", "node_modules/parse-range", "6.3.2"),
                _whole("+", "node_modules/c/node_modules/parse-range", "7.8.6"))
    assert sorted((m.old, m.new) for m in db.moves(two)) == [("6.3.1", "6.3.2"), ("7.8.5", "7.8.6")]


SELECT = "chore(deps): bump select-kit from 6.1.5 to 6.1.6 in /web"
#: the updated package stops asking for a helper, and the helper's entry goes
DROPPED = _lock(
    _whole("-", "node_modules/esc-util", "3.0.0", '      "bin": {', '        "esc-util": "bin/esc-util"', "      },"),
    _moved("node_modules/select-kit", "6.1.5", "6.1.6",
           *_deps('-        "esc-util": "^3.0.0",', '         "util-note": "^1.0.2"')))


def test_review_refuses_every_removal():
    # also one the updated package itself stops asking for, with and without the wider reading
    manifest = ("diff --git a/web/package.json b/web/package.json\n--- a/web/package.json\n+++ b/web/package.json\n"
                '@@ -5,4 +5,3 @@\n   "dependencies": {\n-    "esc-util": "^3.0.0",\n'
                '-    "select-kit": "^6.1.5"\n+    "select-kit": "^6.1.6"\n   }\n')
    for follow in (False, True):
        v = db.review(SELECT, "", [LOCK], BOT, up_to="minor", diff=DROPPED, follow=follow)
        assert not v.ok and v.reason == "the diff removes esc-util from web/package-lock.json", v.reason
        v = db.review(SELECT, "", ["web/package.json"], BOT, up_to="minor", diff=manifest, follow=follow)
        assert not v.ok and v.reason == "the diff removes esc-util from web/package.json", v.reason


def test_review_refuses_a_package_the_diff_adds_even_when_pinned():
    # an exact pin accounts for a package that moves, never for one that was not there before
    added = _lock(_moved("node_modules/app-kit", "2.1.0", "2.2.0", *_deps('+        "new-helper": "1.0.0"')),
                  _whole("+", "node_modules/new-helper", "1.0.0"))
    v = db.review(KIT, "", [LOCK], BOT, up_to="minor", follow=True, diff=added)
    assert not v.ok and "adds new-helper 1.0.0 in web/package-lock.json" in v.reason, v.reason


def test_bumps_are_read_from_the_updaters_own_words():
    body = ("Bumps [parse-range](https://example.org/parse-range) from 6.3.1 to 6.3.2.\n"
            "<details>\n<summary>Commits</summary>\n<ul>\n"
            "<li>chore: bump <code>build-kit</code> from 4.25.1 to 4.29.0</li>\n</ul>\n</details>\n<br />\n")
    assert db.bumps(RANGE, body) == (db.Bump("parse-range", "6.3.1", "6.3.2"),)
    assert "build-kit" not in db.own_words(body) and "Bumps [parse-range]" in db.own_words(body)
    # a block inside a block, and a block that is never closed
    nested = "a <details>b <details open>c</details> bump x from 1.0.0 to 1.0.1 </details> d"
    assert db.own_words(nested) == "a  d"
    assert db.own_words("a <details>bump x from 1.0.0 to 1.0.1") == "a "
    assert db.own_words(None) == "" and db.own_words("plain") == "plain"
    # a grouped update names its packages between the blocks, as before
    assert len(db.bumps("build(deps): bump @vitest/mocker and vitest in /bridge", GROUPED_BODY)) == 2
    # a package only the folded notes name is no named package: its move needs a pin like any other
    quiet = _lock(_moved("node_modules/parse-range", "6.3.1", "6.3.2"),
                  _moved("node_modules/build-kit", "4.25.1", "4.29.0"))
    v = db.review(RANGE, body, [LOCK], BOT, up_to="minor", diff=quiet)
    assert not v.ok and "build-kit from 4.25.1 to 4.29.0" in v.reason and "do not name" in v.reason, v.reason


def test_an_exact_pin_may_carry_an_equals_sign():
    assert db._is_exact_version("=2.2.0") and db._is_exact_version("= 2.2.0") and db._is_exact_version("2.2.0")
    assert not db._is_exact_version(">=2.2.0") and not db._is_exact_version("=2.2") and not db._is_exact_version("==2.2.0")
    assert db._lands_on("=2.2.0", "2.2.0") and not db._lands_on("=2.2.0", "2.2.1") and not db._lands_on("^2.2.0", "2.2.0")


# ---- the commits, the age and the security alerts ----

def _commit(sha, login, verified=True, by="web-flow"):
    return {"sha": sha, "author": {"login": login} if login else None,
            "committer": {"login": by} if by else None,
            "commit": {"verification": {"verified": verified}}}


def test_commits_refusal_wants_every_commit_to_be_the_updaters_own():
    own = [_commit("a" * 40, "dependabot[bot]")]
    assert db.commits_refusal(own) is None
    assert db.commits_refusal(own + [_commit("b" * 40, "renovate[bot]")]) is None
    why = db.commits_refusal(own + [_commit("c" * 40, "someone")])
    assert why == "commit ccccccccc is by someone, not by the bot", why
    # the author of a commit is a name anyone can write: without GitHub's verified signature it is not the bot's
    forged = db.commits_refusal(own + [_commit("d" * 40, "dependabot[bot]", verified=False)])
    assert forged and "ddddddddd" in forged and "no signature GitHub verified" in forged, forged
    assert db.commits_refusal(own + [_commit("d" * 40, "dependabot[bot]", verified=False)], signed=False) is None
    assert "does not know" in db.commits_refusal([_commit("e" * 40, None)])
    assert db.commits_refusal(own, bots=("renovate[bot]",)) is not None
    # and it is the bot's when the bot or GitHub committed it
    assert db.commits_refusal([_commit("f" * 40, "renovate[bot]", by="renovate[bot]")]) is None
    for by, said in (("someone", "someone"), (None, "someone GitHub does not know")):
        why = db.commits_refusal(own + [_commit("f" * 40, "dependabot[bot]", by=by)])
        assert why == f"commit fffffffff was committed by {said}, not by GitHub for the bot", why
    # nothing read is nothing known
    for unread in ([], None, "x", [None]):
        assert db.commits_refusal(unread) == "the pull request's commits could not be read", unread


def test_published_reads_each_registry_with_one_request():
    asked = []

    def fetch(url, method):
        asked.append((method, url))
        if url == "https://registry.npmjs.org/parse-range/-/parse-range-6.3.2.tgz":
            return {"Last-Modified": "Mon, 03 Jun 2024 10:20:30 GMT"}, ""
        if url == "https://registry.npmjs.org/@scope/kit-types/-/kit-types-2.2.0.tgz":
            return {"last-modified": "Tue, 04 Jun 2024 00:00:00 GMT"}, ""
        if url == "https://pypi.org/pypi/storm-kit/6.5.8/json":
            return {}, ('{"urls": [{"upload_time_iso_8601": "2024-06-05T12:00:02.5Z"},'
                        ' {"upload_time_iso_8601": "2024-06-05T12:00:00.123456Z"}]}')
        if url == "https://crates.io/api/v1/crates/quote-kit/1.0.4":
            return {}, '{"version": {"created_at": "2024-06-06T01:02:03.000000+02:00"}}'
        if url == "https://proxy.golang.org/example.org/!big!name/text/@v/v0.15.0.info":
            return {}, '{"Version": "v0.15.0", "Time": "2024-06-07T08:09:10Z"}'
        if url.endswith("/broken/1.0.0/json"):
            raise OSError("no route")
        return None

    utc = db.dt.timezone.utc
    assert db.published("npm", "parse-range", "6.3.2", fetch) == db.dt.datetime(2024, 6, 3, 10, 20, 30, tzinfo=utc)
    assert db.published("npm", "@scope/kit-types", "v2.2.0", fetch) == db.dt.datetime(2024, 6, 4, tzinfo=utc)
    assert asked[0][0] == "HEAD" and asked[1][0] == "HEAD", "npm is asked for headers, never for the tarball"
    assert db.published("pypi", "storm-kit", "6.5.8", fetch) == db.dt.datetime(2024, 6, 5, 12, tzinfo=utc), \
        "the earliest upload of the version"
    assert db.published("cargo", "quote-kit", "1.0.4", fetch) == db.dt.datetime(2024, 6, 5, 23, 2, 3, tzinfo=utc)
    assert db.published("go", "example.org/BigName/text", "0.15.0", fetch) == db.dt.datetime(2024, 6, 7, 8, 9, 10, tzinfo=utc)
    # what cannot be read is None, whatever went wrong
    assert db.published("npm", "parse-range", "9.9.9", fetch) is None, "no answer"
    assert db.published("pypi", "broken", "1.0.0", fetch) is None, "the fetch raised"
    assert db.published("pypi", "storm-kit", "6.5.8", lambda u, m: ({}, "not json")) is None
    assert db.published("npm", "parse-range", "6.3.2", lambda u, m: ({}, "")) is None, "no Last-Modified"
    assert db.published("gems", "parse-range", "6.3.2", fetch) is None, "a registry this does not read"
    before = len(asked)
    for name, version in (("../../x", "1.0.0"), ("a b", "1.0.0"), ("x?y=1", "1.0.0"), ("x", "1.0.0/../y"), ("x", "")):
        assert db.published("npm", name, version, fetch) is None
    assert len(asked) == before, "a name or version that is not one is never put in a request"


def test_age_is_old_enough_only_when_every_version_is_known_and_old():
    utc = db.dt.timezone.utc
    out = {"parse-range-6.3.2": "Mon, 03 Jun 2024 10:00:00 GMT", "parse-range-7.8.6": "Tue, 04 Jun 2024 10:00:00 GMT"}

    def fetch(url, method):
        key = url.rsplit("/", 1)[-1][:-len(".tgz")]
        return ({"Last-Modified": out[key]}, "") if key in out else None

    named = [db.Bump("parse-range", "6.3.1", "6.3.2")]
    both = named + [db.Bump("parse-range", "7.8.5", "7.8.6")]
    at = lambda day, hour=10, second=0: db.dt.datetime(2024, 6, day, hour, 0, second, tzinfo=utc)   # noqa: E731
    yes = db.age(named, [LOCK], fetch, days=3, now=at(6))
    assert yes.ok is True and yes.ready == at(6) and "published on 2024-06-03, 3.0 days ago" in yes.reason, yes
    # one second short of three days is too young, and the answer says when to look again
    no = db.age(named, [LOCK], fetch, days=3, now=db.dt.datetime(2024, 6, 6, 9, 59, 59, tzinfo=utc))
    assert no.ok is False and no.ready == at(6) and "merged once it is 3 days old" in no.reason, no
    # the youngest version decides, and a copy on another version line is a version too
    young = db.age(both, [LOCK], fetch, days=3, now=at(6))
    assert young.ok is False and young.ready == at(7) and "parse-range 7.8.6" in young.reason, young
    assert db.age(both, [LOCK], fetch, days=3, now=at(7)).ok is True
    # unknown is never old enough
    unknown = db.age([db.Bump("lost-kit", "1.0.0", "1.0.1")], [LOCK], fetch, days=3, now=at(30))
    assert unknown.ok is None and unknown.ready is None and "did not say when lost-kit 1.0.1" in unknown.reason, unknown
    assert db.age(named + [db.Bump("lost-kit", "1.0.0", "1.0.1")], [LOCK], fetch, days=3, now=at(30)).ok is None
    assert db.age(named, ["Gemfile.lock"], fetch, days=3, now=at(30)).ok is None, "a registry this does not read"
    assert db.age(named, [LOCK, "uv.lock"], fetch, days=3, now=at(30)).ok is None, "two registries, no one to ask"
    assert db.age([], [LOCK], fetch, days=3, now=at(30)).ok is None
    assert db.age(named, [LOCK], fetch, days=3, now=db.dt.datetime(2024, 6, 6, 10)).ok is True, "a bare now is UTC"
    assert [db.ecosystem(p) for p in ("a/package.json", "yarn.lock", "requirements-dev.txt", "uv.lock", "Cargo.lock",
                                      "go.mod", "composer.lock")] == ["npm", "npm", "pypi", "pypi", "cargo", "go", None]


def _alert(name, patched, severity="high", manifest=LOCK, state="open", ghsa="GHSA-aaaa-bbbb-cccc"):
    return {"state": state, "dependency": {"package": {"ecosystem": "npm", "name": name}, "manifest_path": manifest},
            "security_advisory": {"severity": severity, "summary": f"{name} reads  past the end", "ghsa_id": ghsa},
            "security_vulnerability": {"first_patched_version": {"identifier": patched} if patched else None}}


def test_fixes_names_the_open_alerts_an_update_closes():
    named = [db.Bump("parse-range", "6.3.1", "6.3.2")]
    both = named + [db.Bump("parse-range", "7.8.5", "7.8.6")]
    alerts = [_alert("parse-range", "6.3.2", "medium", ghsa="GHSA-1111-1111-1111"),
              _alert("parse-range", "7.8.6", "critical", ghsa="GHSA-2222-2222-2222"),
              _alert("other-kit", "1.0.0")]
    got = db.fixes(named, [LOCK], alerts)
    assert got == (db.Fix("parse-range", "medium", "parse-range reads past the end", "GHSA-1111-1111-1111"),), got
    # the alert on the other version line is closed by the copy on that line, and the worst comes first
    assert [f.severity for f in db.fixes(both, [LOCK], alerts)] == ["critical", "medium"]
    # not closed: a move that stops below the patched version, one that started at or above it, another
    # folder's manifest, an alert already closed, an alert with no patched version
    assert db.fixes(named, [LOCK], [_alert("parse-range", "6.3.3")]) == ()
    assert db.fixes(named, [LOCK], [_alert("parse-range", "6.3.1")]) == ()
    assert db.fixes(named, [LOCK], [_alert("parse-range", "6.3.2", manifest="api/package-lock.json")]) == ()
    assert db.fixes(named, [LOCK], [_alert("parse-range", "6.3.2", state="fixed")]) == ()
    assert db.fixes(named, [LOCK], [_alert("parse-range", None)]) == ()
    assert db.fixes(named, [LOCK], None) == () and db.fixes(named, [LOCK], ["x"]) == ()
    # the manifest beside the lockfile is the same folder
    assert len(db.fixes(named, ["web/package.json"], [_alert("parse-range", "6.3.2")])) == 1


def test_registry_fetch_makes_one_request_and_reads_a_200_only():
    import http.server
    import threading

    seen = []

    class Registry(http.server.BaseHTTPRequestHandler):
        def answer(self, body):
            seen.append((self.command, self.path, self.headers.get("User-Agent")))
            found = self.path.startswith("/kit/")
            self.send_response(200 if found else 404)
            self.send_header("Last-Modified", "Mon, 03 Jun 2024 10:20:30 GMT")
            self.send_header("Content-Length", str(len(body) if found else 0))
            self.end_headers()
            if found and self.command == "GET":
                self.wfile.write(body)

        def do_GET(self):
            self.answer(b'{"Time": "2024-06-07T08:09:10Z"}')

        def do_HEAD(self):
            self.answer(b'{"Time": "2024-06-07T08:09:10Z"}')

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Registry)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        headers, body = db.registry_fetch(f"{base}/kit/1.0.0", "GET", timeout=5)
        assert body == '{"Time": "2024-06-07T08:09:10Z"}' and headers["Last-Modified"].startswith("Mon, 03 Jun 2024")
        headers, body = db.registry_fetch(f"{base}/kit/1.0.0", "HEAD", timeout=5, agent="age-check")
        assert body == "" and db._header(headers, "last-modified") == "Mon, 03 Jun 2024 10:20:30 GMT"
        assert db.registry_fetch(f"{base}/lost/1.0.0", "GET", timeout=5) is None, "a 404 is no answer"
        assert [s[0] for s in seen] == ["GET", "HEAD", "GET"] and seen[0][2] == "claude-ops" and seen[1][2] == "age-check"
    finally:
        server.shutdown()
        server.server_close()
    # nothing listens there: the fetch raises, and published reads that as not known
    closed = f"http://127.0.0.1:{server.server_address[1]}/kit/1.0.0"
    try:
        db.registry_fetch(closed, "GET", timeout=2)
        raised = False
    except OSError:
        raised = True
    assert raised
    assert db.published("pypi", "kit", "1.0.0", lambda url, method: db.registry_fetch(closed, method, timeout=2)) is None
