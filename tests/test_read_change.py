"""read-change gives a fresh Claude one change in a closed folder. A stand-in for Claude writes down what it was given."""
import json
import os
import subprocess
import sys
import time

import pytest

from claude_ops import cli
from claude_ops import read_change as rc

GOOD = {"what_it_does": "It adds a greeting.", "answer": "approve", "faults": [], "smaller": ["a name"], "can_be_undone": "yes, revert it"}
FAULT = {"title": "it greets twice", "file": "app.py:2", "case": "a second call greets again", "harm": "noise", "proved": "ran code"}

STAND_IN = '''#!{python}
import json, os, pathlib, sys, time
here = pathlib.Path.cwd()
args = sys.argv[1:]
seen = {{"args": args, "cwd": str(here), "files": sorted(p.name for p in here.iterdir()), "tmp": os.environ["TMPDIR"],
        "chat": os.environ.get("CLAUDECODE"), "extra": os.environ.get("EXTRA"), "keys": os.environ.get("SSH_AUTH_SOCK"), "diff": (here / "CHANGE.diff").read_text(),
        "author": (here / "AUTHOR.txt").read_text(), "app": (here / "app.py").read_text(),
        "settings": json.loads(pathlib.Path(args[args.index("--settings") + 1]).read_text())}}
pathlib.Path({seen!r}).write_text(json.dumps(seen))
{act}
'''


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=a", "-c", "user.email=a@example.org", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, words, **files):
    for name, text in files.items():
        (repo / name.replace("_", ".")).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", words)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    commit(r, "start", app_py="x = 1\n", gone_txt="old\n", photo_png="picture")
    git(r, "checkout", "-q", "-b", "topic")
    (r / "gone.txt").unlink()
    commit(r, "Say hello\n\nBecause nobody did.", app_py="x = 1\nprint('hello')\n")
    git(r, "checkout", "-q", "main")
    commit(r, "work of somebody else", other_txt="new\n")
    return r


@pytest.fixture
def reader(tmp_path):
    """reader(act) makes a stand-in that runs `act`; reader.seen() is what it was given."""
    seen, program = tmp_path / "seen.json", tmp_path / "claude"

    def make(act):
        program.write_text(STAND_IN.format(python=sys.executable, seen=str(seen), act=act))
        program.chmod(0o755)
        return str(program)
    make.seen = lambda: json.loads(seen.read_text())
    return make


def answers(said, **more):
    return f"print(json.dumps({dict(structured_output=said, total_cost_usd=0.5, num_turns=7, **more)!r}))"


def test_the_reader_gets_the_change_and_nothing_else(repo, reader):
    r = rc.read_change(repo, "main", "topic", about="A small greeter.", claude=reader(answers(GOOD)), env={**os.environ, "CLAUDECODE": "1", "SSH_AUTH_SOCK": "/k", "EXTRA": "x"})
    seen = reader.seen()
    assert (r.answer, r.error, r.faults, r.dollars, r.turns) == ("approve", "", [], 0.5, 7)
    assert r.head == git(repo, "rev-parse", "topic") and r.base == git(repo, "merge-base", "main", "topic")
    assert seen["files"] == [".git", ".tmp", "AUTHOR.txt", "CHANGE.diff", "app.py"], "no file the change deleted and no picture"
    assert "+print('hello')" in seen["diff"] and "-old" in seen["diff"]
    assert "other.txt" not in seen["diff"], "what main gained since is not part of the change"
    assert seen["author"].strip() == "Say hello\n\nBecause nobody did." and "hello" in seen["app"]
    assert "A small greeter." in seen["args"][1] and "{about}" not in seen["args"][1]
    assert seen["chat"] is None and seen["keys"] is None and seen["extra"] == "x" and seen["tmp"].startswith(seen["cwd"])
    assert not os.path.exists(seen["cwd"]), "the folder is gone afterwards"


def test_the_folder_is_closed(repo, reader):
    rc.read_change(repo, "main", "topic", claude=reader(answers(GOOD)))
    seen, args = reader.seen(), reader.seen()["args"]
    box = seen["settings"]["sandbox"]
    assert box["enabled"] and not box["allowUnsandboxedCommands"]
    assert box["network"] == {"allowedDomains": [], "allowLocalBinding": False}
    assert box["filesystem"]["allowWrite"] == box["filesystem"]["allowRead"] == [seen["cwd"]]
    assert os.path.realpath(os.path.expanduser("~")) in box["filesystem"]["denyRead"]
    assert "--safe-mode" in args and "--strict-mcp-config" in args and args[args.index("--tools") + 1] == "Read,Bash"
    assert float(args[args.index("--max-budget-usd") + 1]) == rc.BUDGET


def test_a_hold_brings_its_faults(repo, reader):
    r = rc.read_change(repo, "main", "topic", claude=reader(answers({**GOOD, "answer": "hold", "faults": [FAULT]})))
    assert r.answer == "hold" and r.faults == [FAULT]
    assert "it greets twice (app.py:2, ran code)" in rc.said(r)


@pytest.mark.parametrize("act, why", [
    ("sys.exit(1)", "exit 1"),
    ("print('not json')", "gave no answer"),
    ("print('[]')", "gave no answer"),
    (answers(None, is_error=True, subtype="error_max_budget_usd"), "error_max_budget_usd"),
    (answers(GOOD, is_error=True), "gave no answer"),
    (answers(GOOD) + "; sys.exit(3)", "exit 3"),
    (answers({**GOOD, "answer": "maybe"}), "gave no answer"),
    (answers({"answer": "approve"}), "gave no answer"),
    (answers({**GOOD, "faults": [FAULT]}), "approved and named a reason to hold"),
], ids=["it failed", "words", "an empty list", "out of money", "an error with an answer", "an answer and a failure", "another word",
        "half an answer", "both at once"])
def test_anything_but_a_whole_answer_is_no_approval(repo, reader, act, why):
    r = rc.read_change(repo, "main", "topic", claude=reader(act))
    assert r.answer == "" and why in r.error


def test_every_message_printed_as_a_list_ends_with_the_answer(repo, reader):
    messages = [{"type": "system"}, {"structured_output": GOOD, "total_cost_usd": 0.1}]
    act = f"print(json.dumps({messages!r}))"
    assert rc.read_change(repo, "main", "topic", claude=reader(act)).answer == "approve"


def test_a_reader_past_its_limit_is_ended_with_what_it_started(repo, reader, tmp_path):
    left = tmp_path / "left"
    act = f"import subprocess; p = subprocess.Popen(['sleep', '300']); pathlib.Path({str(left)!r}).write_text(str(p.pid)); time.sleep(300)"
    # the limit counts from the start, and the stand-in must have started its own program before it is ended
    r = rc.read_change(repo, "main", "topic", claude=reader(act), limit=8)
    assert r.answer == "" and "after 8 seconds" in r.error
    child = int(left.read_text())
    for _ in range(100):
        if subprocess.run(["ps", "-o", "stat=", "-p", str(child)], capture_output=True, text=True, check=False).stdout.strip()[:1] in ("", "Z"):
            break
        time.sleep(0.1)
    else:
        pytest.fail("the program the reader started still runs")


def test_no_claude_is_no_approval(repo, tmp_path):
    r = rc.read_change(repo, "main", "topic", claude=str(tmp_path / "nothing"))
    assert r.answer == "" and "did not start" in r.error


@pytest.mark.parametrize("base, head", [("main", "main"), ("main", "no-such-branch"), ("no-such-branch", "topic")])
def test_no_change_is_wrong_usage(repo, base, head, capsys):
    with pytest.raises(ValueError):
        rc.read_change(repo, base, head, claude="false")
    assert cli.main(["read-change", base, head, "--repo", str(repo)]) == 2
    assert "read-change:" in capsys.readouterr().err


@pytest.mark.parametrize("act, code", [(answers(GOOD), 0), (answers({**GOOD, "answer": "hold", "faults": [FAULT]}), 1), ("sys.exit(1)", 3)])
def test_the_command_says_it_with_its_exit(repo, reader, monkeypatch, capsys, act, code):
    program = reader(act)
    monkeypatch.setenv("PATH", os.path.dirname(program) + os.pathsep + os.environ["PATH"])
    assert cli.main(["read-change", "main", "topic", "--repo", str(repo), "--json"]) == code
    assert json.loads(capsys.readouterr().out)["answer"] == {0: "approve", 1: "hold", 3: ""}[code]
    assert cli.main(["read-change", "main", "topic", "--repo", str(repo)]) == code
    assert {0: "Approve. It adds", 1: "Hold. It adds", 3: "No answer, which is no approval"}[code] in capsys.readouterr().out
