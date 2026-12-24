from __future__ import annotations

import os
import shutil
import subprocess
import time

import pytest

from claude_ops import unsaved

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org", GIT_COMMITTER_NAME="t",
           GIT_COMMITTER_EMAIL="t@example.org", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)


def git(where, *args):
    return subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True, text=True,
                          env=ENV).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "app.py").write_text("one\n")
    (root / "old.py").write_text("old\n")
    (root / ".gitignore").write_text("ignored.log\n")
    git(root, "add", "app.py", "old.py", ".gitignore")
    git(root, "commit", "-qm", "first")
    return root


def work(root):
    (root / "app.py").write_text("two\n")
    (root / "old.py").unlink()
    (root / "new dir").mkdir()
    (root / "new dir" / "näw.py").write_text("new\n")
    (root / "run.sh").write_text("#!/bin/sh\n")
    (root / "run.sh").chmod(0o755)
    (root / "ignored.log").write_text("noise\n")


def test_copy_and_restore_after_the_work_is_wiped(repo):
    work(repo)
    status = git(repo, "status", "--porcelain")  # first: it may rewrite the index itself
    index = (repo / ".git" / "index").read_bytes()
    done = unsaved.copy(repo)
    assert done["ref"].startswith("refs/unsaved/project-")
    assert sorted(done["files"]) == ["app.py", "new dir/näw.py", "old.py", "run.sh"]
    assert (repo / ".git" / "index").read_bytes() == index
    assert git(repo, "status", "--porcelain") == status
    assert git(repo, "branch", "--list") == "* main"

    git(repo, "reset", "-q", "--hard")
    git(repo, "clean", "-qfd")
    back = unsaved.restore(repo)
    assert sorted(back["written"]) == ["app.py", "new dir/näw.py", "run.sh"]
    assert back["kept"] == []
    assert (repo / "app.py").read_text() == "two\n"
    assert (repo / "new dir" / "näw.py").read_text() == "new\n"
    assert os.access(repo / "run.sh", os.X_OK)


def test_restore_never_writes_over_later_work(repo, tmp_path):
    work(repo)
    unsaved.copy(repo)
    (repo / "app.py").write_text("three\n")
    back = unsaved.restore(repo)
    assert back["kept"] == [("app.py", "it holds other work now")]
    assert (repo / "app.py").read_text() == "three\n"
    aside = tmp_path / "aside"
    assert "app.py" in unsaved.restore(repo, into=aside)["written"]
    assert (aside / "app.py").read_text() == "two\n"


def test_restore_leaves_a_version_committed_since(repo):
    (repo / "app.py").write_text("two\n")
    unsaved.copy(repo)
    (repo / "app.py").write_text("three\n")
    git(repo, "commit", "-qam", "later")
    assert unsaved.restore(repo)["kept"] == [("app.py", "committed since the copy")]
    assert (repo / "app.py").read_text() == "three\n"
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    assert unsaved.restore(repo)["written"] == ["app.py"]


def test_restore_leaves_a_commit_that_was_moved_onto_another_history(repo):
    git(repo, "switch", "-qc", "topic")
    git(repo, "commit", "-q", "--allow-empty", "-m", "before the work")   # the rebase rewrites the copy's parent
    (repo / "app.py").write_text("two\n")
    unsaved.copy(repo)
    git(repo, "checkout", "-q", "app.py")
    git(repo, "switch", "-q", "main")
    (repo / "old.py").write_text("older work on main\n")
    git(repo, "commit", "-qam", "main moves")
    git(repo, "switch", "-q", "topic")
    (repo / "app.py").write_text("three\n")
    git(repo, "commit", "-qam", "the work, finished")
    git(repo, "rebase", "-q", "--keep-empty", "main")
    assert unsaved.restore(repo, dry_run=True) == {"ref": unsaved.copies(repo)[0]["ref"], "written": [],
                                                    "kept": [("app.py", "committed since the copy")]}
    assert (repo / "app.py").read_text() == "three\n"


def test_restore_after_a_rebase_with_nothing_newer_committed(repo):
    git(repo, "switch", "-qc", "topic")
    (repo / "app.py").write_text("committed on the branch\n")
    git(repo, "commit", "-qam", "the branch's own commit")
    (repo / "app.py").write_text("unfinished\n")
    unsaved.copy(repo)
    git(repo, "checkout", "-q", "app.py")
    git(repo, "switch", "-q", "main")
    (repo / "old.py").write_text("work on main\n")
    git(repo, "commit", "-qam", "main moves")
    git(repo, "switch", "-q", "topic")
    git(repo, "rebase", "-q", "main")
    back = unsaved.restore(repo)
    assert (back["written"], back["kept"]) == (["app.py"], [])
    assert (repo / "app.py").read_text() == "unfinished\n"


def test_restore_after_a_reset_to_an_older_commit(repo):
    (repo / "app.py").write_text("two\n")
    git(repo, "commit", "-qam", "second")
    (repo / "app.py").write_text("unfinished\n")
    unsaved.copy(repo)
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    assert unsaved.restore(repo)["written"] == ["app.py"]
    assert (repo / "app.py").read_text() == "unfinished\n"


def test_a_dry_run_starts_as_many_git_programs_for_twenty_files_as_for_one(repo, monkeypatch):
    calls = []
    run = subprocess.run

    def counted(args, *a, **kw):
        calls.append(args)
        return run(args, *a, **kw)

    def programs(count):
        for n in range(count):
            (repo / f"f{n}.txt").write_text(f"{n} {count}\n")
        ref = unsaved.copy(repo)["ref"]
        calls.clear()
        monkeypatch.setattr(unsaved.subprocess, "run", counted)
        unsaved.restore(repo, ref, dry_run=True)
        monkeypatch.setattr(unsaved.subprocess, "run", run)
        return len(calls)

    assert programs(1) == programs(20)


def test_nothing_new_makes_no_second_copy(repo):
    assert unsaved.copy(repo)["ref"] is None
    (repo / "app.py").write_text("two\n")
    assert unsaved.copy(repo)["ref"]
    assert unsaved.copy(repo)["ref"] is None
    (repo / "app.py").write_text("three\n")
    assert unsaved.copy(repo)["ref"]
    assert len(unsaved.copies(repo)) == 2


KEY = "ghp_" + "a1B2" * 9
SECRETS = {
    ".env": "A=1\n",
    "server.pem": "x\n",
    "credentials.json": "{}\n",
    "note.txt": f"token {KEY}\n",
    "conf.py": 'password = "' + "hunter2-hunter2" + '"\n',
    "url.txt": "postgres://app:" + "s3cretvalue" + "@db.example.org/app\n",
    "dollar.txt": "postgres://app:" + "s3cr$tvalue" + "@db.example.org/app\n",
    "wide.txt": "mysql://root:" + "pässwörd-ünï" + "@localhost/app\n",
    "wide_user.txt": "mysql://müller:" + "s3cretvalue" + "@localhost/app\n",
}
#: close to a secret and not one, so each must be copied
NEAR_MISSES = {
    ".env.example": "A=\n",
    "secret_shapes.py": "shapes = []\n",
    "tokens.py": "count = 3\n",
    "settings.py": 'password = os.environ["PASSWORD"]\n',
    "docs.txt": "postgres://app:<password>@db.example.org/app\nghp_short\n",
}


def reads(monkeypatch):
    """The names of the files whose text is looked at from here on."""
    seen, real = [], unsaved._left_out
    monkeypatch.setattr(unsaved, "_left_out", lambda p: seen.append(p.name) or real(p))
    return seen


def test_with_a_cache_only_a_changed_file_is_read_again(repo, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    (repo / "a.txt").write_text("a\n")
    (repo / "b.txt").write_text("b\n")
    (repo / "c.txt").write_text("password = 'hunter2hunter2'\n")
    seen = reads(monkeypatch)
    first = unsaved.copy(repo, cache=cache)
    assert first["ref"] and sorted(seen) == ["a.txt", "b.txt", "c.txt"]
    seen.clear()
    programs = []
    real = unsaved._git
    monkeypatch.setattr(unsaved, "_git", lambda folder, *a, **k: programs.append(a[0]) or real(folder, *a, **k))
    again = unsaved.copy(repo, cache=cache)
    assert again["ref"] is None and seen == [] and "write-tree" not in programs
    assert again["left_out"] == first["left_out"] == [("c.txt", "holds what looks like a key or a password")]
    (repo / "b.txt").write_text("B\n")
    after = unsaved.copy(repo, cache=cache)
    assert after["ref"] and seen == ["b.txt"]
    assert git(repo, "show", f"{after['ref']}:b.txt") == "B"
    assert "c.txt" not in [n for _, _, n in unsaved.files(repo, after["ref"])]


def test_a_secret_written_with_the_old_size_and_time_is_still_seen(repo, tmp_path, monkeypatch):
    cache, note = tmp_path / "cache", repo / "note.txt"
    secret = "password = 'hunter2hunter2'\n"
    note.write_text("x" * len(secret))
    at = note.stat()
    unsaved.copy(repo, cache=cache)
    note.write_text(secret)
    os.utime(note, ns=(at.st_atime_ns, at.st_mtime_ns))
    assert unsaved.copy(repo, cache=cache)["left_out"] == [("note.txt", "holds what looks like a key or a password")]


def test_a_cache_never_stands_in_for_a_copy_that_is_gone_or_for_a_new_commit(repo, tmp_path):
    cache = tmp_path / "cache"
    (repo / "a.txt").write_text("a\n")
    first = unsaved.copy(repo, cache=cache)["ref"]
    git(repo, "update-ref", "-d", first)
    assert unsaved.copy(repo, cache=cache)["ref"], "the copy was deleted, so the unchanged files are copied again"
    (repo / "app.py").write_text("two\n")
    git(repo, "commit", "-qam", "second")
    assert unsaved.copy(repo, cache=cache)["ref"], "the files are the same and the commit under them is not"


def test_a_verdict_of_other_rules_and_a_broken_cache_are_not_used(repo, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    (repo / "a.txt").write_text("a\n")
    unsaved.copy(repo, cache=cache)
    seen = reads(monkeypatch)
    monkeypatch.setattr(unsaved, "MAX_FILE", unsaved.MAX_FILE - 1)
    unsaved.copy(repo, cache=cache)
    assert seen == ["a.txt"]
    next(cache.glob("*.json")).write_text("{")
    unsaved.copy(repo, cache=cache)
    assert seen == ["a.txt", "a.txt"]


def test_secrets_are_never_stored_and_near_misses_are(repo):
    for name, text in {**SECRETS, **NEAR_MISSES}.items():
        (repo / name).write_text(text)
    done = unsaved.copy(repo)
    assert sorted(n for n, _ in done["left_out"]) == sorted(SECRETS)
    assert sorted(done["files"]) == sorted(NEAR_MISSES)
    assert sorted(n for _, _, n in unsaved.files(repo, done["ref"])) == sorted(NEAR_MISSES)
    for name in SECRETS:
        blob = git(repo, "hash-object", name)
        found = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", blob], capture_output=True)
        assert found.returncode != 0, f"{name} was written into the repository"
    message = git(repo, "log", "-1", "--format=%B", done["ref"])
    assert "left out: .env (named like a secret)" in message
    assert KEY not in message


def test_a_full_copy_keeps_changes_and_the_newest_files(repo, monkeypatch):
    monkeypatch.setattr(unsaved, "MAX_FILES", 2)
    for i, name in enumerate(["a_old.txt", "b_mid.txt", "c_new.txt"]):
        (repo / name).write_text("x\n")
        os.utime(repo / name, (1_000_000 + i, 1_000_000 + i))
    (repo / "app.py").write_text("two\n")
    done = unsaved.copy(repo)
    assert done["files"] == ["app.py", "c_new.txt"]
    assert sorted(n for n, _ in done["left_out"]) == ["a_old.txt", "b_mid.txt"]


def test_random_bytes_are_not_an_address_with_a_password(repo):
    (repo / "shot.bin").write_bytes(b"\0\x89PNG c://\x81\x02:\x93\x94\x95\x96\x97\x98@ \0")
    assert unsaved.copy(repo)["files"] == ["shot.bin"]


def test_a_push_does_not_send_the_copies(repo, tmp_path):
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    (repo / "app.py").write_text("two\n")
    unsaved.copy(repo)
    git(repo, "push", "-q", "--all", "origin")
    assert "refs/unsaved" not in git(remote, "for-each-ref")


def test_prune_names_what_it_deletes(repo):
    (repo / "app.py").write_text("two\n")
    first = unsaved.copy(repo)["ref"]
    assert unsaved.prune(repo) == []
    git(repo, "checkout", "-q", "--", "app.py")
    assert unsaved.prune(repo) == [], "a wiped folder keeps its copy"
    old = unsaved.prune(repo, now=time.time() + 31 * 86400, dry_run=True)
    assert [(d["ref"], d["why"]) for d in old] == [(first, "older than 30 days")]
    (repo / "app.py").write_text("two\n")
    git(repo, "commit", "-qam", "saved")
    assert [(d["ref"], d["why"]) for d in unsaved.prune(repo)] == [(first, "every file in it is committed")]
    assert unsaved.copies(repo) == []


def test_each_worktree_has_its_own_copies(repo, tmp_path):
    other = tmp_path / "other"
    git(repo, "worktree", "add", "-q", "-b", "side", str(other))
    (other / "app.py").write_text("side\n")
    ref = unsaved.copy(other)["ref"]
    assert unsaved.copies(repo) == []
    assert [c["ref"] for c in unsaved.copies(repo, every=True)] == [ref]
    shutil.rmtree(other)
    assert unsaved.restore(repo, ref, into=tmp_path / "aside")["written"] == ["app.py"]
    assert unsaved.prune(repo) == []


def test_a_new_repository_and_no_repository(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(unsaved.NotARepository):
        unsaved.copy(empty)
    git(empty, "init", "-q")
    (empty / "a.txt").write_text("a\n")
    done = unsaved.copy(empty)
    (empty / "a.txt").unlink()
    assert unsaved.restore(empty, done["ref"], into=tmp_path / "back")["written"] == ["a.txt"]


def test_a_file_added_then_removed(repo):
    (repo / "gone.py").write_text("x\n")
    git(repo, "add", "gone.py")
    (repo / "gone.py").unlink()
    (repo / "app.py").write_text("two\n")
    assert unsaved.copy(repo)["ref"]
