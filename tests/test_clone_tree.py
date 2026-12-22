import errno
import os
import sys

import pytest

from claude_ops import clone_tree as ct


def _tree(root):
    (root / "pkg" / "deep").mkdir(parents=True)
    (root / "pkg" / "deep" / "a.js").write_text("one")
    (root / "pkg" / "run.sh").write_text("#!/bin/sh\n")
    os.chmod(root / "pkg" / "run.sh", 0o755)
    os.utime(root / "pkg" / "run.sh", (1_000_000_000, 1_000_000_000))
    (root / ".bin").mkdir()
    os.symlink("../pkg/run.sh", root / ".bin" / "run")
    os.symlink("nowhere", root / "broken")
    (root / ".lock").write_text("sum")
    (root / "empty").mkdir()


def _read(root):
    out = {}
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            p = os.path.join(folder, name)
            s = os.lstat(p)
            what = os.readlink(p) if os.path.islink(p) else "folder" if os.path.isdir(p) else open(p).read()
            out[os.path.relpath(p, root)] = (what, None if os.path.islink(p) else (s.st_mode, None if what == "folder" else int(s.st_mtime)))
    return out


@pytest.fixture
def src(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    _tree(root)
    return root


def test_the_clone_holds_what_the_folder_holds(src, tmp_path):
    did = ct.clone_tree(src, tmp_path / "dst")
    assert _read(tmp_path / "dst") == _read(src) and sum(did.values()) == 5
    (tmp_path / "dst" / ".lock").write_text("changed")
    assert (src / ".lock").read_text() == "sum"


@pytest.mark.skipif(sys.platform != "darwin", reason="clonefile is a macOS call")
def test_on_apfs_every_entry_is_one_clone_and_none_is_copied(src, tmp_path):
    assert ct.clone_tree(src, tmp_path / "dst") == {"cloned": 5, "copied": 0}


@pytest.mark.parametrize("there", [False, True])
def test_where_it_cannot_clone_it_copies_the_same(src, tmp_path, monkeypatch, there):
    asked = []

    def refuses(a, b, flags):
        asked.append(a)
        ct.ctypes.set_errno(errno.ENOTSUP)
        return -1

    monkeypatch.setattr(ct, "_clonefile", lambda: refuses if there else None)
    assert ct.clone_tree(src, tmp_path / "dst") == {"cloned": 0, "copied": 5}
    assert _read(tmp_path / "dst") == _read(src)
    assert len(asked) == (1 if there else 0)   # a file system that refuses one refuses all


def test_a_failure_is_said_and_leaves_nothing(src, tmp_path, monkeypatch):
    def full(a, b, flags):
        ct.ctypes.set_errno(errno.ENOSPC)
        return -1

    monkeypatch.setattr(ct, "_clonefile", lambda: full)
    with pytest.raises(OSError) as e:
        ct.clone_tree(src, tmp_path / "dst")
    assert e.value.errno == errno.ENOSPC and not (tmp_path / "dst").exists()


def test_a_place_that_exists_is_refused_and_left_as_it_is(src, tmp_path):
    (tmp_path / "dst").mkdir()
    (tmp_path / "dst" / "mine").write_text("keep")
    with pytest.raises(FileExistsError):
        ct.clone_tree(src, tmp_path / "dst")
    assert (tmp_path / "dst" / "mine").read_text() == "keep"


def test_as_a_command_it_says_what_it_did_or_why_not(src, tmp_path, capsys):
    assert ct.main([str(src), str(tmp_path / "dst")]) == 0 and _read(tmp_path / "dst") == _read(src)
    assert "5" in capsys.readouterr().out
    assert ct.main([str(src), str(tmp_path / "dst")]) == 1 and "could not be cloned" in capsys.readouterr().err
    assert ct.main([str(src)]) == 2 and "usage" in capsys.readouterr().err
