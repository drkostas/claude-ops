import contextlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from claude_ops import folder_history as fh

LATER = 3600 * 24


def git_out(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def made(tmp_path, monkeypatch):
    for k, v in (("GIT_CONFIG_GLOBAL", os.devnull), ("HOME", str(tmp_path))):
        monkeypatch.setenv(k, v)
    (tmp_path / ".gitconfig").write_text("[user]\n name = T\n email = t@example.org\n")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    folder, remote = tmp_path / "notes", tmp_path / "remote.git"
    folder.mkdir()
    git_out("init", "-q", "--bare", "-b", "main", str(remote))
    conf = tmp_path / "c.json"
    conf.write_text(json.dumps({"folder": str(folder), "history": str(tmp_path / "h.git"), "remote": str(remote),
                                "leave_out": ["private", "work/client"]}))
    return folder, remote, fh.load(conf)


def put(folder, rel, text):
    p = folder / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def yes(_):
    return True


def in_history(cfg):
    return set(git_out("--git-dir", str(cfg["history"]), "ls-tree", "-r", "--name-only", "HEAD").split("\n")) - {""}


def test_saves_text_uploads_and_leaves_the_folder_alone(made):
    folder, remote, cfg = made
    put(folder, "a.md", "one\n")
    put(folder, "figs/a.svg", "<svg/>\n")
    put(folder, "big.json", "x" * 1_000_001)
    put(folder, "picture.png", "not saved")
    out = fh.run(cfg, private=yes)
    assert out["ok"] and out["saved"] == 2 and out["upload"] == "uploaded"
    assert in_history(cfg) == {"a.md", "figs/a.svg"}
    assert "Save 2 files" in git_out("--git-dir", str(remote), "log", "--format=%s", "main")
    assert not (folder / ".git").exists()
    assert fh.run(cfg, private=yes)["saved"] == 0


def test_left_out_folders_are_never_saved(made):
    folder, _, cfg = made
    for rel in ("private/x.md", "deep/private/x.md", "work/client/x.md", "work/clientele.md", "ok.md"):
        put(folder, rel, "text\n")
    fh.run(cfg, private=yes)
    assert in_history(cfg) == {"work/clientele.md", "ok.md"}


@pytest.mark.parametrize("answer", [False, None])
def test_nothing_goes_up_unless_the_repository_is_private(made, answer):
    folder, remote, cfg = made
    put(folder, "a.md", "one\n")
    out = fh.run(cfg, private=lambda _: bool(answer))
    assert out["upload"].startswith("not uploaded")
    assert git_out("--git-dir", str(remote), "for-each-ref") == ""


def test_privacy_is_read_from_github_and_a_failed_read_is_not_private():
    def says(code, text):
        return lambda *a, **k: subprocess.CompletedProcess(a, code, text, "")
    assert fh.is_private("https://github.com/o/r.git", run=says(0, "true\n"))
    assert not fh.is_private("https://github.com/o/r.git", run=says(0, "false\n"))
    assert not fh.is_private("https://github.com/o/r.git", run=says(1, "true\n"))
    assert not fh.is_private("/a/local/folder", run=says(0, "true\n"))


def test_a_secret_is_held_and_its_value_is_never_reported(made):
    folder, _, cfg = made
    put(folder, "a.md", "clean\n")
    fh.run(cfg, private=yes)
    value = "ghp_" + "a1B2" * 9
    put(folder, "a.md", f"clean\n{value}\n")
    put(folder, "keys/.env.json", "{}")
    put(folder, "bank.md", "pay to GR16 0110 1250 0000 0001 2300 695\n")
    out = fh.run(cfg, private=yes)
    assert out["ok"]
    assert out["held"]["a.md"] == ["GitHub token"] and "bank.md" in out["held"] and "keys/.env.json" in out["held"]
    assert value not in json.dumps(out)
    history = git_out("--git-dir", str(cfg["history"]), "log", "-p")
    assert value not in history and "+clean" in history
    assert "bank.md" not in in_history(cfg)


@pytest.mark.parametrize("text,kind", [
    ("-----BEGIN OPENSSH PRIVATE KEY-----", "private key"),
    ('password = "hunter2hunter2"', "password or key value"),
    ("postgres://me:s3cretpass@db.example.org/x", "password in a web address"),
    ("card 4111 1111 1111 1111 ok", "card number"),
])
def test_kinds(text, kind):
    assert kind in fh.kinds_in("a.md", text)


@pytest.mark.parametrize("text", [
    "the password is kept in the vault", "token: ${GITHUB_TOKEN}", "password=<your-password>",
    "postgres://user:${PASSWORD}@host/db", '<path d="M 4111.5 1111 1111 1112"/>', "task-list and risk-based",
    "id 4111 1111 1111 1112", "max_tokens: 1000000",
    '<path d="M 1 2\nC 4111 1111 1111 1111 Z"/>',
])
def test_near_misses_are_not_secrets(text):
    assert fh.kinds_in("a.md", text) == []


def test_a_removed_file_stays_in_the_older_saves(made):
    folder, _, cfg = made
    p = put(folder, "a.md", "one\n")
    fh.run(cfg, private=yes)
    p.unlink()
    fh.run(cfg, private=yes)
    assert "a.md" not in in_history(cfg)
    assert git_out("--git-dir", str(cfg["history"]), "show", "HEAD~1:a.md") == "one\n"


def test_the_check_sees_a_saver_that_saved_nothing(made):
    folder, _, cfg = made
    put(folder, "a.md", "one\n")
    fh.run(cfg, private=yes)
    put(folder, "a.md", "two\n")
    put(folder, "new.md", "new\n")
    assert fh.check(cfg)["ok"]                                    # just written, not late yet
    out = fh.check(cfg, now=time.time() + LATER)
    assert out["late"] == ["a.md", "new.md"] and not out["ok"]


def test_the_check_sees_an_upload_that_stopped(made):
    folder, _, cfg = made
    put(folder, "a.md", "one\n")
    fh.run(cfg, private=lambda _: False)
    assert fh.check(cfg, now=time.time() + LATER)["upload_late"]


def test_it_never_forces_over_what_the_remote_has(made, tmp_path):
    folder, remote, cfg = made
    other = tmp_path / "other"
    git_out("clone", "-q", str(remote), str(other))
    put(other, "theirs.md", "theirs\n")
    git_out("-C", str(other), "add", "theirs.md")
    git_out("-C", str(other), "commit", "-qm", "theirs")
    git_out("-C", str(other), "push", "-q", "origin", "HEAD:main")
    put(folder, "a.md", "one\n")
    assert fh.run(cfg, private=yes)["upload"].startswith("not uploaded")
    assert "theirs" in git_out("--git-dir", str(remote), "log", "--format=%s", "main")


def test_the_history_must_sit_outside_the_folder(tmp_path):
    conf = tmp_path / "c.json"
    conf.write_text(json.dumps({"folder": str(tmp_path), "history": str(tmp_path / "h.git")}))
    with pytest.raises(ValueError):
        fh.load(conf)


def test_scan_reads_left_out_files_too(made):
    folder, _, cfg = made
    put(folder, "private/a.md", "-----BEGIN PRIVATE KEY-----\n")
    assert fh.scan(cfg) == {"private/a.md": ["private key"]}


def test_a_configured_pattern_holds_a_file(made):
    folder, _, cfg = made
    cfg.update(hold={"draft": r"DO NOT SHARE"})
    put(folder, "a.md", "DO NOT SHARE\n")
    put(folder, "b.md", "text\n")
    assert fh.run(cfg, private=yes)["held"] == {"a.md": ["draft"]}
    assert in_history(cfg) == {"b.md"}


@pytest.mark.parametrize("remote,own", [
    ("nas:notes.git", True), ("me@nas:notes.git", True), ("ssh://me@nas/srv/notes.git", True),
    ("nas.example.org:notes.git", False), ("https://nas/notes.git", False), ("/a/nas/notes.git", False),
    ("git@github.com:o/r.git", False),
])
def test_only_an_ssh_address_on_a_named_machine_is_ones_own(remote, own):
    assert fh.on_own_host(remote, ["nas", "github.com"]) is own


def test_what_is_saved_is_what_was_scanned(made, monkeypatch):
    folder, _, cfg = made
    p = put(folder, "a.md", "one\n")
    scan_then = fh.files

    def written_after_the_scan(c):
        out = scan_then(c)
        p.write_text("-----BEGIN PRIVATE KEY-----\n")
        return out

    monkeypatch.setattr(fh, "files", written_after_the_scan)
    assert fh.commit(cfg)["saved"] == 0
    monkeypatch.setattr(fh, "files", scan_then)
    assert fh.run(cfg, private=yes)["held"] == {"a.md": ["private key"]}
    assert git_out("--git-dir", str(cfg["history"]), "log", "--all", "--format=%H") == ""


def test_a_file_too_long_to_scan_is_held(made, monkeypatch):
    folder, _, cfg = made
    monkeypatch.setattr(fh, "SCAN_LIMIT", 100)
    put(folder, "long.md", "x\n" * 100)
    put(folder, "short.md", "x\n")
    assert fh.run(cfg, private=yes)["held"] == {"long.md": ["too long to scan"]}
    assert in_history(cfg) == {"short.md"}


@pytest.mark.parametrize("rel", ["Private/a.md", "deep/PRIVATE/a.md", "Work/Client/a.md"])
def test_left_out_names_are_compared_without_case(rel):
    assert fh.left_out(rel, ["private", "work/client"])


def test_nothing_goes_to_a_second_push_address(made, tmp_path):
    folder, remote, cfg = made
    put(folder, "a.md", "one\n")
    fh.commit(cfg)
    git_out("--git-dir", str(cfg["history"]), "config", "remote.origin.pushurl", str(tmp_path / "elsewhere.git"))
    assert "another address" in fh.upload(cfg, private=yes)
    assert git_out("--git-dir", str(remote), "for-each-ref") == ""


def test_an_address_with_a_space_in_it_is_one_address(made, tmp_path):
    folder, _remote, cfg = made
    put(folder, "a.md", "x\n")
    home = tmp_path / "a folder with spaces.git"
    git_out("init", "-q", "--bare", "-b", "main", str(home))
    cfg["remote"] = str(home)
    assert fh.run(cfg, private=yes)["upload"] == "uploaded"


def while_listing(monkeypatch, folder, moment, then):
    """Run `then` once: before `folder` is opened, once it is open, or once all its names were read."""
    real, done = os.scandir, []

    def scandir(path):
        if done or Path(path) != folder:
            return real(path)
        done.append(True)
        if moment == "before":
            then()
            return real(path)
        it = real(path)
        if moment == "listed":
            with it:
                it = contextlib.nullcontext(list(it))
        then()
        return it

    monkeypatch.setattr(os, "scandir", scandir)


def after_files(monkeypatch, then):
    """Run `then` once the files were listed and scanned, and before they are read again."""
    real = fh.files

    def files(cfg):
        out = real(cfg)
        then()
        return out

    monkeypatch.setattr(fh, "files", files)


def test_a_path_deleted_during_a_save_is_left_out(made, monkeypatch):
    folder, _, cfg = made
    gone, inner = put(folder, "gone.md", "old\n"), put(folder, "a-gone/x.md", "x\n")
    fh.run(cfg, private=yes)
    put(folder, "kept.md", "k\n")
    put(folder, "b-later/y.md", "y\n")
    while_listing(monkeypatch, cfg["folder"], "listed", lambda: (gone.unlink(), shutil.rmtree(inner.parent)))
    fh.commit(cfg)
    assert in_history(cfg) == {"kept.md", "b-later/y.md"}
    assert git_out("--git-dir", str(cfg["history"]), "show", "HEAD~1:gone.md") == "old\n"


@pytest.mark.parametrize("now_a_file", [False, True])
def test_a_folder_that_goes_before_it_is_listed_is_left_out(made, monkeypatch, tmp_path, now_a_file):
    folder, _, cfg = made
    put(folder, "sub/a.md", "x\n")
    put(folder, "kept.md", "k\n")

    def away():
        (folder / "sub").rename(tmp_path / "moved")
        if now_a_file:
            put(folder, "sub", "a file now\n")

    while_listing(monkeypatch, cfg["folder"] / "sub", "before", away)
    assert set(fh.files(cfg)[0]) == {"kept.md"}


def lose(folder, how):
    """Take the saved folder away, and perhaps put something else in its place."""
    if how == "deleted":
        return shutil.rmtree(folder)
    folder.rename(folder.with_name("moved"))
    if how == "an empty folder":
        folder.mkdir()
    elif how == "a file":
        folder.write_text("a file now\n")


PASSES = {"files": fh.files, "scan": fh.scan, "commit": fh.commit,
          "check": lambda cfg: fh.check(cfg, now=time.time() + LATER)}


@pytest.mark.parametrize("how,moment", [
    ("deleted", "start"), ("a file", "start"),
    *((how, moment) for how in ("deleted", "moved", "an empty folder", "a file") for moment in ("opened", "listed")),
])
@pytest.mark.parametrize("name", ["files", "scan", "commit"])
def test_a_saved_folder_that_goes_ends_the_pass(made, monkeypatch, name, how, moment):
    folder, _, cfg = made
    put(folder, "a.md", "one\n")
    put(folder, "sub/b.md", "two\n")
    fh.run(cfg, private=yes)
    if moment == "start":
        lose(folder, how)
    else:
        while_listing(monkeypatch, cfg["folder"], moment, lambda: lose(folder, how))
    with pytest.raises(fh.GONE):
        PASSES[name](cfg)
    assert in_history(cfg) == {"a.md", "sub/b.md"}


@pytest.mark.parametrize("how", ["deleted", "moved", "an empty folder", "a file"])
@pytest.mark.parametrize("name", ["commit", "check"])
def test_a_saved_folder_that_goes_after_its_scan_ends_the_pass(made, monkeypatch, name, how):
    folder, _, cfg = made
    put(folder, "a.md", "one\n")
    fh.run(cfg, private=yes)
    put(folder, "new.md", "new\n")
    after_files(monkeypatch, lambda: lose(folder, how))
    with pytest.raises(fh.GONE):
        PASSES[name](cfg)
    assert in_history(cfg) == {"a.md"}


@pytest.mark.parametrize("read,seam", [("files", "wanted"), ("commit", "files"), ("check", "files"), ("scan", "walk")])
def test_a_file_deleted_before_its_read_is_left_out(made, monkeypatch, read, seam):
    folder, _, cfg = made
    text = "-----BEGIN PRIVATE KEY-----\n" if read == "scan" else "x\n"
    gone = put(folder, "gone.md", text)
    put(folder, "kept.md", text)
    fh.ready(cfg)
    real = getattr(fh, seam)

    def deleting(*args):
        out = list(real(*args)) if seam == "walk" else real(*args)
        if seam != "wanted" or args[1] == "gone.md":
            gone.unlink(missing_ok=True)
        return out

    monkeypatch.setattr(fh, seam, deleting)
    if read == "files":
        assert set(fh.files(cfg)[0]) == {"kept.md"}
        assert "gone.md" not in (cfg["history"] / "folder-history-scan.json").read_text()
    elif read == "commit":
        assert fh.commit(cfg)["saved"] == 1 and in_history(cfg) == {"kept.md"}
    elif read == "check":
        assert fh.check(cfg, now=time.time() + LATER)["late"] == ["kept.md"]
    else:
        assert set(fh.scan(cfg)) == {"kept.md"}


def test_another_error_still_ends_the_pass(made, monkeypatch):
    folder, _, cfg = made
    put(folder, "sub/a.md", "x\n")
    real = os.scandir

    def scandir(path):
        if Path(path) == cfg["folder"] / "sub":
            raise PermissionError(13, "not allowed", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(PermissionError):
        fh.files(cfg)


def test_a_file_that_became_a_folder_still_ends_the_pass(made, monkeypatch):
    folder, _, cfg = made
    a = put(folder, "a.md", "x\n")
    fh.ready(cfg)
    after_files(monkeypatch, lambda: (a.unlink(), a.mkdir()))
    with pytest.raises(IsADirectoryError):
        fh.commit(cfg)


def test_a_file_written_again_during_its_removal_is_not_saved_unscanned(made, monkeypatch):
    folder, _, cfg = made
    a = put(folder, "a.md", "one\n")
    put(folder, "kept.md", "k\n")
    fh.run(cfg, private=yes)
    a.unlink()
    real, wrote = fh.git, []

    def git(cfg, *args, **kw):
        if args[0] == "update-index" and kw.get("data") == b"a.md\0":
            wrote.append(put(folder, "a.md", "-----BEGIN PRIVATE KEY-----\n"))
        return real(cfg, *args, **kw)

    monkeypatch.setattr(fh, "git", git)
    fh.commit(cfg)
    assert wrote and in_history(cfg) == {"kept.md"}
    assert "PRIVATE KEY" not in git_out("--git-dir", str(cfg["history"]), "log", "-p", "--all")
    assert set(fh.commit(cfg)["held"]) == {"a.md"} and in_history(cfg) == {"kept.md"}
