import os

from claude_ops import restore


def make(path, text, mtime=1_500_000_000):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.utime(path, (mtime, mtime))


def test_only_missing_chats_come_back_with_their_time(tmp_path):
    arc, live = tmp_path / "archive", tmp_path / "projects"
    make(arc / "-a" / "one.jsonl", "old copy")
    make(arc / "-a" / "two.jsonl", "archived")
    make(live / "-a" / "one.jsonl", "newer live chat", 1_600_000_000)
    r = restore.restore(arc, live)
    assert r["restored"] == [str(live / "-a" / "two.jsonl")]
    assert (live / "-a" / "one.jsonl").read_text() == "newer live chat"
    assert os.stat(live / "-a" / "two.jsonl").st_mtime == 1_500_000_000
    assert restore.restore(arc, live)["missing"] == 0
    assert not list(live.glob("*/*.restore.*"))


def test_mass_restore_is_refused_and_dry_run_writes_nothing(tmp_path):
    arc, live = tmp_path / "archive", tmp_path / "projects"
    for i in range(5):
        make(arc / "-a" / f"{i}.jsonl", "x")
    assert restore.restore(arc, live, max_missing=3)["result"] == "refused"
    r = restore.restore(arc, live, dry_run=True)
    assert r["result"] == "dry-run" and len(r["restored"]) == 5 and not live.exists()


def test_a_chat_that_moved_to_another_folder_does_not_come_back_under_the_old_one(tmp_path):
    arc, live = tmp_path / "archive", tmp_path / "projects"
    make(arc / "-old" / "moved.jsonl", "older copy")
    make(arc / "-old" / "gone.jsonl", "really gone")
    make(live / "-new" / "moved.jsonl", "the chat goes on here", 1_600_000_000)
    r = restore.restore(arc, live)
    assert r["restored"] == [str(live / "-old" / "gone.jsonl")] and r["missing"] == 1
    assert not (live / "-old" / "moved.jsonl").exists()


def test_a_chat_with_two_copies_comes_back_once_from_the_newest(tmp_path):
    arc, live = tmp_path / "archive", tmp_path / "projects"
    make(arc / "-a" / "one.jsonl", "newest", 1_600_000_000)
    make(arc / "-b" / "one.jsonl", "older")
    assert restore.restore(arc, live)["restored"] == [str(live / "-a" / "one.jsonl")]
    assert restore.restore(arc, live)["missing"] == 0


def test_a_chat_that_appears_elsewhere_while_it_is_copied_wins(tmp_path, monkeypatch):
    arc, live = tmp_path / "archive", tmp_path / "projects"
    make(arc / "-old" / "one.jsonl", "older copy")
    copy = restore.shutil.copy2

    def moved_meanwhile(src, dst):
        make(live / "-new" / "one.jsonl", "the chat goes on here")
        return copy(src, dst)
    monkeypatch.setattr(restore.shutil, "copy2", moved_meanwhile)
    assert restore.restore(arc, live)["restored"] == []
    assert [str(p.relative_to(live)) for p in live.glob("*/*")] == ["-new/one.jsonl"]
