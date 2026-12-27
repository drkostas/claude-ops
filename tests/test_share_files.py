import os
import subprocess
import sys
import time

import pytest

from claude_ops import share_files as sf

mac = pytest.mark.skipif(sys.platform != "darwin", reason="only APFS shares files here")
CLEAN = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_GLOBAL": "/dev/null"}


def git(cwd, *args):
    r = subprocess.run(["git", "-C", str(cwd), "-c", "user.name=a", "-c", "user.email=a@example.org", *args],
                       capture_output=True, text=True, env=CLEAN)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.fixture
def repo(tmp_path):
    """A repository with one checkout that stays, and what makes a second one."""
    top = tmp_path / "app"
    top.mkdir()
    git(top, "init", "-q")
    (top / "sub").mkdir()
    (top / "sub" / "a b.txt").write_text("same\n" * 3000)
    (top / "changed.txt").write_text("one\n")
    (top / "run.sh").write_text("#!/bin/sh\n")
    (top / "run.sh").chmod(0o755)
    (top / "empty").touch()
    os.symlink("run.sh", top / "link")
    git(top, "add", "-A")
    git(top, "commit", "-qm", "a")
    return top


def held(folder):
    return {n: (os.readlink(folder / n) if (folder / n).is_symlink() else (folder / n).read_bytes(), (folder / n).lstat().st_mode)
            for n in git(folder, "ls-files", "-z").split("\0") if n}


@mac
def test_equal_files_share_and_nothing_else_moves(repo, tmp_path):
    new = tmp_path / "new"
    git(repo, "worktree", "add", "-q", "--detach", str(new))
    (repo / "changed.txt").write_text("two\n")                        # the other checkout has work in it, of the same size
    (repo / "run.sh").chmod(0o644)
    before, seen = held(new), {n: os.lstat(new / n) for n in ("sub/a b.txt", "changed.txt")}
    done = sf.share(new, repo)
    assert done == {"shared": 1, "own": 4, "bytes": 15000}            # own: the two changed ones, the empty file, the link
    assert held(new) == before
    assert os.lstat(new / "sub/a b.txt").st_ino != seen["sub/a b.txt"].st_ino
    assert os.lstat(new / "sub/a b.txt").st_mtime_ns == seen["sub/a b.txt"].st_mtime_ns
    assert os.lstat(new / "changed.txt").st_ino == seen["changed.txt"].st_ino
    assert git(new, "status", "--porcelain") == "" and git(new, "diff-files", "--name-only") == ""
    (repo / "sub" / "a b.txt").write_text("another\n")                # and a change there stays there
    assert held(new) == before


@mac
def test_a_file_that_changes_in_the_other_checkout_meanwhile_is_written_again(repo, tmp_path, monkeypatch):
    new = tmp_path / "new"
    git(repo, "worktree", "add", "-q", "--detach", str(new))
    before = held(new)
    asked = sf._paths

    def then_changed(cwd, env):
        said = asked(cwd, env)
        if cwd == repo:                                              # git has just said that nothing is changed there
            (repo / "changed.txt").write_text("two\n")
        return said

    monkeypatch.setattr(sf, "_paths", then_changed)
    assert sf.share(new, repo) == {"shared": 2, "own": 3, "bytes": 15000 + 10}
    assert held(new) == before and git(new, "status", "--porcelain") == ""


@mac
def test_without_an_answer_about_the_clones_a_wrong_one_is_still_written_again(repo, tmp_path, monkeypatch):
    new = tmp_path / "new"
    git(repo, "worktree", "add", "-q", "--detach", str(new))
    before = held(new)
    (repo / "changed.txt").write_text("two\n")
    answers = [set(), None, None]                                    # nothing unsaved, and then git says no more
    monkeypatch.setattr(sf, "_paths", lambda cwd, env: answers.pop(0))
    assert sf.share(new, repo)["shared"] == 0
    assert held(new) == before and git(new, "status", "--porcelain") == ""


@mac
def test_git_reads_the_clones_also_when_it_is_set_to_trust_the_time(repo, tmp_path, monkeypatch):
    git(repo, "config", "core.checkStat", "minimal")
    git(repo, "config", "core.trustctime", "false")
    test_a_file_that_changes_in_the_other_checkout_meanwhile_is_written_again(repo, tmp_path, monkeypatch)


@mac
def test_unsaved_work_in_the_folder_stays(repo, tmp_path):
    new = tmp_path / "new"
    git(repo, "worktree", "add", "-q", "--detach", str(new))
    (new / "changed.txt").write_text("an hour of work\n")
    git(new, "update-index", "--assume-unchanged", "run.sh")          # and work that git was told not to look at
    (new / "run.sh").write_text("#!/bin/zsh")
    assert sf.share(new, repo) == {"shared": 1, "own": 4, "bytes": 15000}
    assert (new / "changed.txt").read_text() == "an hour of work\n" and (new / "run.sh").read_text() == "#!/bin/zsh"


@mac
def test_a_file_saved_between_the_clone_and_its_place_stays(repo, tmp_path, monkeypatch):
    new = tmp_path / "new"
    git(repo, "worktree", "add", "-q", "--detach", str(new))
    swap = sf._swap

    def saved_first(part, to):
        if to.name == "changed.txt" and to.read_text() == "one\n" and part.read_text() == "one\n":
            to.write_text("two\n")                                    # of the same size
        swap(part, to)

    monkeypatch.setattr(sf, "_swap", saved_first)
    assert sf.share(new, repo)["shared"] == 2
    assert (new / "changed.txt").read_text() == "two\n"
    assert git(new, "status", "--porcelain").split() == ["M", "changed.txt"]


@mac
def test_a_file_saved_before_git_has_checked_stays(repo, tmp_path, monkeypatch):
    new = tmp_path / "new"
    git(repo, "worktree", "add", "-q", "--detach", str(new))
    asked, times = sf._paths, []

    def saved_first(cwd, env):
        if cwd == new.resolve():
            times.append(1)
            if len(times) == 2:                                      # the clones are in place, and git checks them now
                (new / "changed.txt").write_text("two\n")
        return asked(cwd, env)

    monkeypatch.setattr(sf, "_paths", saved_first)
    assert sf.share(new, repo)["shared"] == 2
    assert (new / "changed.txt").read_text() == "two\n"


@mac
def test_nothing_is_shared_while_git_cannot_say_what_is_unsaved(repo, tmp_path, monkeypatch):
    new = tmp_path / "new"
    git(repo, "worktree", "add", "-q", "--detach", str(new))
    (new / "changed.txt").write_text("two\n")
    monkeypatch.setattr(sf, "_paths", lambda cwd, env: None)
    assert sf.share(new, repo) == {"shared": 0, "own": 0, "bytes": 0}
    assert (new / "changed.txt").read_text() == "two\n"


@mac
def test_other_rules_for_line_ends_share_nothing(repo, tmp_path):
    new = tmp_path / "new"
    git(repo, "worktree", "add", "-q", "--detach", str(new))
    (repo / ".gitattributes").write_text("*.txt eol=crlf\n")
    git(repo, "add", ".gitattributes")
    assert sf.share(new, repo)["shared"] == 0


@mac
def test_a_limit_leaves_the_rest_as_it_is(repo, tmp_path):
    new = tmp_path / "new"
    git(repo, "worktree", "add", "-q", "--detach", str(new))
    before = held(new)
    assert sf.share(new, repo, limit_s=-1) == {"shared": 0, "own": 5, "bytes": 0}
    assert held(new) == before


def test_where_the_disk_cannot_share_every_file_stays(repo, tmp_path, monkeypatch):
    new = tmp_path / "new"
    git(repo, "worktree", "add", "-q", "--detach", str(new))
    before, asked = held(new), []

    def cannot(a, b, flags):
        import ctypes
        import errno
        asked.append(a)
        ctypes.set_errno(errno.ENOTSUP)
        return -1

    monkeypatch.setattr(sf, "_clonefile", lambda: cannot)
    assert sf.share(new, repo, at_once=1)["shared"] == 0 and len(asked) == 1
    monkeypatch.setattr(sf, "_clonefile", lambda: None)
    assert sf.share(new, repo)["shared"] == 0
    assert held(new) == before


def test_no_checkout_to_share_with_is_no_error(repo, tmp_path):
    assert sf.share(repo, repo)["shared"] == 0
    assert sf.share(repo, tmp_path / "nowhere")["shared"] == 0
    assert sf.share(tmp_path, repo)["shared"] == 0


@mac
def test_as_a_hook_of_git(repo, tmp_path):
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.parent.mkdir(exist_ok=True)
    src = os.path.dirname(os.path.dirname(sf.__file__))
    hook.write_text(f'#!/bin/sh\ncase "$1" in *[!0]*) exit 0 ;; esac\n'
                    f'PYTHONPATH="{src}" "{sys.executable}" -m claude_ops.share_files --hook "{repo}" --under "{tmp_path}/work"\nexit 0\n')
    hook.chmod(0o755)
    git(repo, "worktree", "add", "-q", "-b", "idea", str(tmp_path / "work" / "in"))
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "out"))
    now = time.time()
    for name, shares in (("work/in", True), ("out", False)):
        f = tmp_path / name / "sub" / "a b.txt"
        # APFS says how much of a file belongs to it alone (ATTR_CMNEXT_PRIVATESIZE)
        assert (own_bytes(f) == 0) is shares, name
        assert git(tmp_path / name, "status", "--porcelain") == ""
        assert abs(f.stat().st_mtime - now) < 600


def own_bytes(path):
    import ctypes
    import struct

    class Asked(ctypes.Structure):
        _fields_ = [("count", ctypes.c_ushort), ("reserved", ctypes.c_ushort), ("common", ctypes.c_uint32), ("volume", ctypes.c_uint32),
                    ("folder", ctypes.c_uint32), ("file", ctypes.c_uint32), ("fork", ctypes.c_uint32)]
    asked, buf = Asked(5, 0, 0, 0, 0, 0, 8), ctypes.create_string_buffer(64)
    assert ctypes.CDLL(None).getattrlist(os.fsencode(path), ctypes.byref(asked), buf, 64, ctypes.c_ulong(0x21)) == 0
    return struct.unpack_from("=q", buf.raw, 4)[0]


@mac
def test_the_command_says_what_it_did(repo, tmp_path, capsys):
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "new"))
    assert sf.main([str(tmp_path / "new"), str(repo)]) == 0
    assert capsys.readouterr().out == "3 files share their place now (0.0 MB), 2 stay their own\n"
