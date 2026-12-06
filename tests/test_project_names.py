"""Every spelling of a folder's project folder name, and the folder a conversation is stored under."""
from __future__ import annotations

from pathlib import Path

from claude_ops import chat, worktree
from claude_ops.paths import LONG, conversation_folder, project_names

ID = "0d0e0f10-1111-4222-8333-944455556677"


def test_all_three_spellings_for_a_folder_with_an_underscore_and_a_dot():
    assert project_names("/home/user/code/my_app.v2") == [
        "-home-user-code-my-app-v2",   # newest: every character not a letter or digit
        "-home-user-code-my_app-v2",   # older: "/" and "."
        "-home-user-code-my_app.v2",   # oldest: "/" only
    ]


def test_spellings_that_coincide_are_given_once():
    assert project_names("/home/user/code/app") == ["-home-user-code-app"]
    assert project_names(Path("/a/b.c")) == ["-a-b-c", "-a-b.c"]
    assert project_names("/home/user/my_app") == ["-home-user-my-app", "-home-user-my_app"]


def test_a_character_outside_the_bmp_is_two_dashes_as_in_javascript():
    assert project_names("/a/é/\U0001F600")[0] == "-a---" + "--"


def test_a_long_name_is_cut_and_given_a_hash():
    folder = "/x" * 150
    name = project_names(folder)[0]
    # the value Claude Code's own rule gives for this folder, worked out with node
    assert name == "-x" * 100 + "-4y6yx2"
    assert len(name) == LONG + 1 + len("4y6yx2")
    assert project_names(folder)[1] == "-x" * 150


def test_conversation_folder_finds_the_parent_that_holds_the_transcript(tmp_path):
    transcript = tmp_path / "-home-user-code-my-app" / f"{ID}.jsonl"
    assert conversation_folder("/home/user/code/my_app/src/lib", transcript) == (
        "/home/user/code/my_app", "transcript")


def test_conversation_folder_matches_the_folder_itself_under_an_older_spelling(tmp_path):
    transcript = tmp_path / "-home-user-code-my_app" / f"{ID}.jsonl"
    assert conversation_folder(Path("/home/user/code/my_app"), transcript) == (
        "/home/user/code/my_app", "transcript")


def test_conversation_folder_prefers_the_nearest_folder(tmp_path):
    transcript = tmp_path / "-home-user-code-my-app-src" / f"{ID}.jsonl"
    assert conversation_folder("/home/user/code/my_app/src", transcript)[0] == "/home/user/code/my_app/src"


def test_conversation_folder_matches_a_long_name_whole_from_a_subfolder(tmp_path):
    folder = "/x" * 150
    transcript = tmp_path / project_names(folder)[0] / f"{ID}.jsonl"
    assert conversation_folder(folder + "/sub", transcript) == (folder, "transcript")


def test_a_long_name_with_another_hash_matches_only_when_one_folder_fits(tmp_path):
    other = tmp_path / ("-" + "y" * LONG + "-otherhash") / f"{ID}.jsonl"
    assert conversation_folder("/" + "y" * 250, other) == ("/" + "y" * 250, "transcript")
    # every folder below a long one shares the part before the hash, so that is no answer
    deep = "/x" * 150
    folder, why = conversation_folder(deep + "/sub", tmp_path / ("-x" * 100 + "-otherhash") / f"{ID}.jsonl")
    assert folder == deep + "/sub" and "cut for length" in why


def test_conversation_folder_with_no_match_keeps_cwd_and_says_why(tmp_path):
    transcript = tmp_path / "-home-user-code-other" / f"{ID}.jsonl"
    folder, why = conversation_folder("/home/user/code/my_app", transcript)
    assert folder == "/home/user/code/my_app"
    assert why != "transcript" and "-home-user-code-other" in why


def test_conversation_folder_with_missing_inputs():
    assert conversation_folder(None, "/p/-a/x.jsonl") == (None, "no working folder was given")
    assert conversation_folder("", "/p/-a/x.jsonl")[0] is None
    folder, why = conversation_folder("/home/user/code/my_app", None)
    assert folder == "/home/user/code/my_app" and "no transcript path" in why
    folder, why = conversation_folder("/home/user/code/my_app", "")
    assert folder == "/home/user/code/my_app" and why != "transcript"


def test_worktree_project_dirs_gives_the_newest_spelling_first():
    assert worktree.project_dirs(Path("/home/user/my_app"), Path("/p")) == [
        Path("/p/-home-user-my-app"), Path("/p/-home-user-my_app")]


def test_transcripts_are_found_under_every_spelling(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "PROJECTS", tmp_path / "projects")
    cwd = tmp_path / "my_app"
    cwd.mkdir()
    newest, oldest = project_names(cwd.resolve())[0], project_names(cwd.resolve())[-1]
    assert newest != oldest
    assert chat.project_dir(cwd) == tmp_path / "projects" / newest   # nothing exists yet
    (tmp_path / "projects" / oldest).mkdir(parents=True)
    (tmp_path / "projects" / oldest / "0d0e0f10-1111-4222-8333-000000000001.jsonl").write_text("")
    assert chat.project_dir(cwd) == tmp_path / "projects" / oldest   # the one that holds them
    (tmp_path / "projects" / newest).mkdir()
    (tmp_path / "projects" / newest / f"{ID}.jsonl").write_text("")
    assert chat.project_dir(cwd) == tmp_path / "projects" / newest   # newest first when both exist
    assert chat.transcripts(cwd) == {ID, "0d0e0f10-1111-4222-8333-000000000001"}
