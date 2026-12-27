"""memory_folder answers where Claude Code keeps auto memory for a conversation started in a folder:
one folder for a whole git repository, its worktrees and subfolders included."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from claude_ops.paths import memory_folder, project_names, repository_root

GIT = shutil.which("git") or "/usr/bin/git"


def git(*args: str, cwd: Path) -> None:
    subprocess.run([GIT, "-c", "user.email=t@example.org", "-c", "user.name=t", *args],
                   cwd=cwd, check=True, capture_output=True)


def repo(tmp_path: Path) -> Path:
    main = (tmp_path / "work" / "app").resolve()
    (main / "src" / "deep").mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=main)
    (main / "README").write_text("x\n")
    git("add", "README", cwd=main)
    git("commit", "-q", "-m", "first", cwd=main)
    return main


def test_a_subfolder_shares_the_repositorys_memory(tmp_path):
    main, projects = repo(tmp_path), tmp_path / "projects"
    want = projects / project_names(main)[0] / "memory"
    assert memory_folder(main, projects) == want
    assert memory_folder(main / "src" / "deep", projects) == want


def test_a_worktree_and_its_subfolder_share_the_main_checkouts_memory(tmp_path):
    main, projects = repo(tmp_path), tmp_path / "projects"
    wt = (tmp_path / "trees" / "app-feature").resolve()
    git("worktree", "add", "-q", "-b", "feature", str(wt), cwd=main)
    (wt / "src" / "deep").mkdir(parents=True, exist_ok=True)
    assert repository_root(wt / "src" / "deep") == main
    assert memory_folder(wt, projects) == memory_folder(wt / "src" / "deep", projects) == memory_folder(main, projects)


def test_a_folder_named_like_the_repository_but_outside_it_keeps_its_own(tmp_path):
    # a near miss: the same name with a suffix, beside the repository, in no repository of its own
    main, projects = repo(tmp_path), tmp_path / "projects"
    beside = (main.parent / "app-accept").resolve()
    beside.mkdir()
    assert repository_root(beside) is None
    assert memory_folder(beside, projects) == projects / project_names(beside)[0] / "memory"
    assert memory_folder(beside, projects) != memory_folder(main, projects)


def test_a_separate_repository_inside_a_folder_named_like_it_is_its_own(tmp_path):
    main, projects = repo(tmp_path), tmp_path / "projects"
    other = (main.parent / "app-copy").resolve()
    other.mkdir()
    git("init", "-q", "-b", "main", cwd=other)
    assert repository_root(other) == other
    assert memory_folder(other, projects) != memory_folder(main, projects)


def test_an_older_spelling_that_already_holds_memory_is_the_one_answered(tmp_path):
    projects = tmp_path / "projects"
    (tmp_path / "work" / "app_x").mkdir(parents=True)
    folder = (tmp_path / "work" / "app_x").resolve()
    older = project_names(folder)[1:]
    assert older, "the folder name needs a character the spellings treat differently"
    (projects / older[-1] / "memory").mkdir(parents=True)
    assert memory_folder(folder, projects) == projects / older[-1] / "memory"


def test_a_removed_worktree_answers_from_its_own_path(tmp_path):
    # a worktree folder that is gone has no .git to read, so it is answered as a folder outside a repository
    main, projects = repo(tmp_path), tmp_path / "projects"
    gone = (tmp_path / "trees" / "app-old").resolve()
    git("worktree", "add", "-q", "-b", "old", str(gone), cwd=main)
    shutil.rmtree(gone)
    assert repository_root(gone) is None
    assert memory_folder(gone, projects) == projects / project_names(gone)[0] / "memory"
