"""paths.usage reads a folder's allocated size and file count, and says None rather than a part."""
from __future__ import annotations

import os
import subprocess

import pytest

from claude_ops import paths


def du_bytes(folder) -> int:
    out = subprocess.run(["du", "-sk", str(folder)], capture_output=True, text=True, check=True)
    return int(out.stdout.split()[0]) * 1024


def test_counts_files_in_every_subfolder_and_agrees_with_du(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "one.jsonl").write_bytes(b"x" * 10_000)
    (tmp_path / "a" / "two.jsonl").write_bytes(b"y" * 200_000)
    (tmp_path / "a" / "b" / "three.jsonl").write_bytes(b"")
    size, files = paths.usage(tmp_path)
    assert files == 3
    assert size == du_bytes(tmp_path)
    assert size >= 210_000


def test_a_link_counts_as_a_link_and_is_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big").write_bytes(b"z" * 500_000)
    inside = tmp_path / "inside"
    inside.mkdir()
    (inside / "to-outside").symlink_to(outside)
    size, files = paths.usage(inside)
    assert files == 0
    assert size < 500_000


def test_a_missing_folder_is_none(tmp_path):
    assert paths.usage(tmp_path / "nothing-here") is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a folder without permission")
def test_an_unreadable_subfolder_makes_the_whole_answer_none(tmp_path):
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept" / "f").write_bytes(b"k")
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "g").write_bytes(b"l")
    locked.chmod(0)
    try:
        assert paths.usage(tmp_path) is None
    finally:
        locked.chmod(0o755)
    assert paths.usage(tmp_path)[1] == 2
