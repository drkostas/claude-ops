"""chain-step takes one step out of a hook chain and puts it back, and the chain itself obeys."""
import io
import json
import os
import stat

import pytest

from claude_ops import chain_step, cli
from claude_ops.hooks import chain

REFUSE = '''
import json, sys
def main(argv=None):
    json.load(sys.stdin)
    print("Blocked: {name} says no.", file=sys.stderr)
    return 2
'''


@pytest.fixture
def conf(tmp_path, monkeypatch):
    """A chain of two checks that refuse everything, a program, and a key the command does not know."""
    for name in ("first_no", "second_no"):
        (tmp_path / f"{name}.py").write_text(REFUSE.format(name=name))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("CLAUDE_OPS_HOOK_CHAIN_STATE", str(tmp_path / "state"))
    f = tmp_path / "chain.json"
    f.write_text(json.dumps({"limit_s": 20, "note": "é", "steps": [
        {"module": "first_no", "tools": "Bash", "args": ["--config", "x"]},
        {"module": "second_no", "tools": "Bash"},
        {"command": ["/opt/tools/rewrite.sh"], "tools": "Read"}]}))
    f.chmod(0o600)
    return f


def judged(conf, monkeypatch, capsys):
    """(exit, words) of the real chain over one call."""
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "ls"}, "hook_event_name": "PreToolUse"})))
    capsys.readouterr()
    rc = chain.main(["--config", str(conf)])
    return rc, capsys.readouterr().err.strip()


def test_a_step_that_is_out_does_not_judge_and_comes_back_in_its_place(conf, monkeypatch, capsys):
    before = json.loads(conf.read_text())
    assert judged(conf, monkeypatch, capsys) == (2, "Blocked: first_no says no.")
    assert cli.main(["chain-step", "off", "first_no", "--why", "it is  wrong", "--config", str(conf)]) == 0
    said = capsys.readouterr().out
    assert said.startswith("off  first_no, since 20") and said.endswith(": it is wrong\n")
    assert judged(conf, monkeypatch, capsys) == (2, "Blocked: second_no says no.")
    assert cli.main(["chain-step", "off", "second_no", "--why", "wrong too", "--config", str(conf)]) == 0
    assert judged(conf, monkeypatch, capsys) == (0, "")
    # back in the other order, and the file holds what it held
    assert cli.main(["chain-step", "on", "first_no", "--config", str(conf)]) == 0
    assert cli.main(["chain-step", "on", "second_no", "--config", str(conf)]) == 0
    assert json.loads(conf.read_text()) == before
    assert judged(conf, monkeypatch, capsys) == (2, "Blocked: first_no says no.")
    assert stat.S_IMODE(conf.stat().st_mode) == 0o600
    assert not [p for p in os.listdir(conf.parent) if p.startswith("chain.json.")]


def test_list_says_which_step_is_out_since_when_and_why(conf, capsys):
    chain_step.main(["off", "rewrite.sh", "--why", "it is slow", "--config", str(conf)])
    capsys.readouterr()
    assert chain_step.main(["list", "--config", str(conf)]) == 0
    first, second, third = capsys.readouterr().out.splitlines()
    assert (first, second) == ("on   first_no", "on   second_no")
    since = json.loads(conf.read_text())["steps"][2]["off"]["since"]
    assert third == f"off  rewrite.sh, since {since}: it is slow"


def test_a_step_already_as_asked_leaves_the_file_alone(conf, capsys):
    text = conf.read_text()
    assert chain_step.main(["on", "first_no", "--config", str(conf)]) == 0
    assert "nothing changed" in capsys.readouterr().out and conf.read_text() == text
    chain_step.main(["off", "first_no", "--why", "the first reason", "--config", str(conf)])
    text = conf.read_text()
    assert chain_step.main(["off", "first_no", "--why", "another", "--config", str(conf)]) == 0
    assert conf.read_text() == text


@pytest.mark.parametrize("args,words", [
    (["off", "third_no", "--why", "x"], "No step is called third_no. The steps are first_no, second_no, rewrite.sh."),
    (["on", "no"], "No step is called no.")])
def test_a_name_that_fits_no_step_changes_nothing(conf, capsys, args, words):
    text = conf.read_text()
    assert chain_step.main([*args, "--config", str(conf)]) == 2
    assert words in capsys.readouterr().err and conf.read_text() == text


def test_a_name_that_fits_two_steps_changes_nothing(tmp_path, capsys):
    f = tmp_path / "c.json"
    f.write_text(json.dumps({"steps": [{"module": "a.guard"}, {"module": "b.guard"}]}))
    text = f.read_text()
    assert chain_step.main(["off", "guard", "--why", "x", "--config", str(f)]) == 2
    assert "2 steps are called guard" in capsys.readouterr().err and f.read_text() == text
    assert chain_step.main(["off", "b.guard", "--why", "x", "--config", str(f)]) == 0
    assert ["off" in s for s in json.loads(f.read_text())["steps"]] == [False, True]


@pytest.mark.parametrize("args", [["off", "first_no"], ["off", "first_no", "--why", "  "], ["off", "--why", "x"],
                                  ["on", "first_no", "--why", "x"], ["list", "first_no"], []])
def test_a_wrong_command_line_changes_nothing(conf, args):
    text = conf.read_text()
    with pytest.raises(SystemExit) as e:
        chain_step.main([*args, "--config", str(conf)])
    assert e.value.code == 2 and conf.read_text() == text


@pytest.mark.parametrize("text", ["{", "[]", '{"steps": 3}', None])
def test_a_file_that_cannot_be_read_is_refused_and_left(tmp_path, capsys, text):
    f = tmp_path / "c.json"
    if text is not None:
        f.write_text(text)
    assert chain_step.main(["off", "x", "--why", "y", "--config", str(f)]) == 2
    assert str(f) in capsys.readouterr().err
    assert f.exists() == (text is not None) and (text is None or f.read_text() == text)


def test_a_change_made_by_somebody_else_meanwhile_is_kept(conf, monkeypatch, capsys):
    real = os.stat
    other = json.dumps({"steps": []})

    def stat_then_change(p, *a, **k):
        got = real(p, *a, **k)
        if str(p) == os.path.realpath(conf):
            conf.write_text(other)
        return got
    monkeypatch.setattr(chain_step.os, "stat", stat_then_change)
    rc = chain_step.main(["off", "first_no", "--why", "x", "--config", str(conf)])
    monkeypatch.undo()
    assert rc == 2 and conf.read_text() == other
    assert "at the same moment" in capsys.readouterr().err
    assert not [p for p in os.listdir(conf.parent) if p.startswith("chain.json.")]


def test_a_link_to_the_file_stays_a_link(conf, tmp_path):
    link = tmp_path / "link.json"
    link.symlink_to(conf)
    assert chain_step.main(["off", "first_no", "--why", "x", "--config", str(link)]) == 0
    assert link.is_symlink() and json.loads(conf.read_text())["steps"][0]["off"]["why"] == "x"


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write everywhere")
def test_a_folder_nobody_may_write_to_is_said(conf, capsys):
    text = conf.read_text()
    conf.parent.chmod(0o500)
    try:
        rc = chain_step.main(["off", "first_no", "--why", "x", "--config", str(conf)])
    finally:
        conf.parent.chmod(0o700)
    assert rc == 2 and "could not be written" in capsys.readouterr().err and conf.read_text() == text


def test_other_words_in_the_file_stay_readable(conf):
    assert chain_step.main(["off", "first_no", "--why", "zu früh", "--config", str(conf)]) == 0
    assert "zu früh" in conf.read_text() and '"note": "é"' in conf.read_text()
