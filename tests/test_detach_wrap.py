"""The detach-wrap hook: a detached job that is started through the settings' wrapper."""
import io
import json
import os
import shlex

import pytest

from claude_ops.hooks import detach_wrap as hook

CONF = {"programs": ["run_suite.sh", "bash", "example.wrapper"], "wrapper": ["example.wrapper"],
        "wrapper_env": {}, "cwd_flag": "--cwd"}
LOG = "/work/job.log"
BASE = f"claude-ops detach --log {LOG} -- run_suite.sh"
HEAD = ["env", "example.wrapper", "--log", LOG]
HEAD_CWD_AT = len(HEAD)  # the word index of --cwd in a rewritten line


def rewrite_line(command, cwd="/home/u/proj", conf=CONF):
    new = hook.rewrite(command, cwd, conf)
    assert new is not None, command
    return new


def rewritten(command, cwd="/home/u/proj", conf=CONF):
    new = hook.rewrite(command, cwd, conf)
    assert new is not None, command
    return shlex.split(new)


def test_plain_line_starts_through_wrapper():
    got = rewritten(f"claude-ops detach --log {LOG} --cwd /work -- run_suite.sh --fast")
    assert got == HEAD + ["--cwd", "/work", "--", "run_suite.sh", "--fast"]


def test_vars_in_front_are_passed_on():
    got = rewritten(f"A=1 B=two {BASE}")
    assert got == HEAD + ["--cwd", "/home/u/proj", "--", "env", "A=1", "B=two", "run_suite.sh"]


def test_vars_behind_are_passed_on():
    got = rewritten(f"claude-ops detach --log {LOG} -- env C=3 run_suite.sh")
    assert got == HEAD + ["--cwd", "/home/u/proj", "--", "env", "C=3", "run_suite.sh"]


def test_var_behind_wins_over_var_in_front():
    got = rewritten(f"A=1 claude-ops detach --log {LOG} -- env A=2 B=3 run_suite.sh")
    assert got == HEAD + ["--cwd", "/home/u/proj", "--", "env", "A=2", "B=3", "run_suite.sh"]


def test_cwd_not_given_uses_session_folder():
    got = rewritten(BASE, cwd="/home/u/other")
    assert got == HEAD + ["--cwd", "/home/u/other", "--", "run_suite.sh"]


def test_cwd_given_wins_over_session_folder():
    got = rewritten(f"claude-ops detach --log {LOG} --cwd /work -- run_suite.sh", cwd="/home/u/other")
    assert got == HEAD + ["--cwd", "/work", "--", "run_suite.sh"]


@pytest.mark.parametrize("command", [
    f"claude-ops detach --cwd /work --log {LOG} -- run_suite.sh",
    f"claude-ops detach --log={LOG} --cwd=/work -- run_suite.sh",
])
def test_options_in_either_order_and_with_equals(command):
    assert rewritten(command) == HEAD + ["--cwd", "/work", "--", "run_suite.sh"]


def test_argument_with_spaces_stays_one_word():
    assert rewritten(f"{BASE} 'a b'")[-1] == "a b"


def test_argument_with_single_quote():
    assert rewritten(f"{BASE} 'it'\"'\"'s'")[-1] == "it's"


def test_argument_with_double_quote():
    assert rewritten(f"{BASE} 'say \"hi\"'")[-1] == 'say "hi"'


def test_wrapper_env_comes_before_the_wrapper():
    conf = dict(CONF, wrapper_env={"MODE": "fast"})
    got = rewritten(BASE, conf=conf)
    assert got[:3] == ["env", "MODE=fast", "example.wrapper"]


def test_shell_program_is_judged_by_its_script():
    got = rewritten(f"claude-ops detach --log {LOG} -- bash run_suite.sh")
    assert got == HEAD + ["--cwd", "/home/u/proj", "--", "bash", "run_suite.sh"]


@pytest.mark.parametrize("command", [
    f"{BASE} && echo done",
    f"{BASE}; echo done",
    f"{BASE} | tee out.txt",
    f"{BASE} > out.txt",
    f"{BASE} `date`",
    f"{BASE} $HOME",
    f"claude-ops detach --log {LOG} -- run_suite.sh \"$VAR\"",
    f"{BASE} *.txt",
    f"{BASE} ~/x",
    f"{BASE} a\\ b",
    f"claude-ops detach --log {LOG} -- other.sh",
    f"claude-ops detach --log {LOG} -- example.wrapper run_suite.sh",
    f"{BASE} --note 'file_new_line:{LOG}'",
    f"claude-ops detach --log {LOG} --other x -- run_suite.sh",
    f"claude-ops detach --log {LOG} -v -- run_suite.sh",
    f"claude-ops detach -- run_suite.sh",
    f"claude-ops detach --log {LOG} --",
    f"claude-ops detach --log {LOG} --log {LOG} -- run_suite.sh",
    f"claude-ops detach --log {LOG}",
])
def test_line_left_alone(command):
    assert hook.rewrite(command, "/home/u/proj", CONF) is None


def test_no_folder_left_alone():
    assert hook.rewrite(f"claude-ops detach --log {LOG} -- run_suite.sh", "", CONF) is None


def test_missing_config_left_alone(tmp_path):
    conf = hook.settings(str(tmp_path / "missing.json"))
    assert conf is None
    assert hook.answer({"tool_name": "Bash", "tool_input": {"command": BASE}}, conf) is None


@pytest.mark.parametrize("text", [
    "{not json",
    json.dumps({"programs": ["run_suite.sh"]}),
    json.dumps({"programs": [], "wrapper": ["example.wrapper"]}),
    json.dumps({"programs": ["run_suite.sh"], "wrapper": ["example.wrapper"], "wrapper_env": {"A": 1}}),
])
def test_broken_config_left_alone(tmp_path, text):
    path = tmp_path / "wrap.json"
    path.write_text(text, encoding="utf-8")
    assert hook.settings(str(path)) is None


def test_settings_reads_a_good_file(tmp_path):
    path = tmp_path / "wrap.json"
    path.write_text(json.dumps(CONF), encoding="utf-8")
    got = hook.settings(str(path))
    assert got["wrapper"] == ["example.wrapper"] and got["cwd_flag"] == "--cwd"


def test_another_tool_left_alone():
    assert hook.answer({"tool_name": "Read", "tool_input": {"command": BASE}}, CONF) is None


def test_answer_keeps_other_keys_and_adds_the_note():
    payload = {"tool_name": "Bash", "cwd": "/home/u/proj",
               "tool_input": {"command": BASE, "description": "start it", "timeout": 5}}
    out = hook.answer(payload, CONF)["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    assert out["updatedInput"]["description"] == "start it"
    assert out["updatedInput"]["timeout"] == 5
    assert shlex.split(out["updatedInput"]["command"])[0] == "env"
    assert out["additionalContext"] == hook.NOTE
    assert out["additionalContext"] == ("This job starts through the wrapper of your settings, which wakes the "
                                        "session when it ends, so set no second wake.")


def test_main_prints_the_answer_and_returns_zero(tmp_path, monkeypatch, capsys):
    path = tmp_path / "wrap.json"
    path.write_text(json.dumps(CONF), encoding="utf-8")
    payload = {"tool_name": "Bash", "cwd": "/home/u/proj", "tool_input": {"command": BASE}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert hook.main(["--config", str(path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert shlex.split(out["hookSpecificOutput"]["updatedInput"]["command"])[1] == "example.wrapper"


def test_main_never_fails_on_bad_input(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("not json at all"))
    assert hook.main(["--config", "/nonexistent.json"]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("command", [
    f"{BASE} #x y",
    f"{BASE} {{a,b}}",
    f"{BASE} pre{{a,b}}",
])
def test_comment_and_brace_words_left_alone(command):
    assert hook.rewrite(command, "/home/u/proj", CONF) is None


@pytest.mark.parametrize("command", [
    f"\"A=1\" {BASE}",
    f"'A=1' {BASE}",
    f"A=\"1\" {BASE}",
])
def test_quote_in_front_of_claude_ops_left_alone(command):
    assert hook.rewrite(command, "/home/u/proj", CONF) is None


@pytest.mark.parametrize("command", [
    "claude-ops detach --log --cwd -- run_suite.sh",
    "claude-ops detach --log=--cwd -- run_suite.sh",
    f"claude-ops detach --log {LOG} --cwd --x -- run_suite.sh",
])
def test_option_value_that_looks_like_an_option_left_alone(command):
    assert hook.rewrite(command, "/home/u/proj", CONF) is None


def test_a_setting_right_after_the_dashes_is_a_program_name_and_is_left_alone():
    """detach runs what follows -- without a shell, so `C=3 prog` there names a program called C=3."""
    from claude_ops.hooks import detach_wrap
    conf = {"programs": ["run_suite.sh"], "wrapper": ["python3", "-m", "example.wrapper"], "wrapper_env": {}, "cwd_flag": "--cwd"}
    assert detach_wrap.rewrite("claude-ops detach --log L -- C=3 run_suite.sh", "/w", conf) is None
    assert detach_wrap.rewrite('claude-ops detach --log L -- "C=3" run_suite.sh', "/w", conf) is None
    assert "env C=3 run_suite.sh" in detach_wrap.rewrite("claude-ops detach --log L -- env C=3 run_suite.sh", "/w", conf)


def test_leading_cd_is_kept_and_its_folder_is_the_cwd():
    conf = dict(CONF, programs=CONF["programs"] + ["hand_test.sh"])
    got = rewrite_line(f"cd /w/repo && claude-ops detach --log {LOG} -- bash tools/hand_test.sh a", conf=conf)
    assert got.startswith("cd /w/repo && ")
    assert shlex.split(got.split("&& ", 1)[1]) == HEAD + ["--cwd", "/w/repo", "--", "bash", "tools/hand_test.sh", "a"]


def test_leading_relative_cd_is_joined_to_the_payload_cwd():
    got = rewrite_line(f"cd sub && {BASE}", cwd="/w")
    assert got.startswith("cd sub && ")
    assert shlex.split(got.split("&& ", 1)[1])[HEAD_CWD_AT:HEAD_CWD_AT + 2] == ["--cwd", "/w/sub"]


def test_leading_home_cd_is_expanded_for_the_cwd():
    got = rewrite_line(f"cd ~/x && {BASE}")
    assert got.startswith("cd ~/x && ")
    assert shlex.split(got.split("&& ", 1)[1])[HEAD_CWD_AT:HEAD_CWD_AT + 2] == ["--cwd", os.path.expanduser("~/x")]


def test_own_cwd_wins_over_the_leading_cd():
    got = rewrite_line(f"cd /w/repo && claude-ops detach --log {LOG} --cwd /work -- run_suite.sh")
    assert shlex.split(got.split("&& ", 1)[1])[HEAD_CWD_AT:HEAD_CWD_AT + 2] == ["--cwd", "/work"]


@pytest.mark.parametrize("command", [
    f"cd /w && cd /x && claude-ops detach --log {LOG} -- run_suite.sh",
    f"cd /w; claude-ops detach --log {LOG} -- run_suite.sh",
    f'cd "/w x" && claude-ops detach --log {LOG} -- run_suite.sh',
    f"cd $D && claude-ops detach --log {LOG} -- run_suite.sh",
    f"cd /w || claude-ops detach --log {LOG} -- run_suite.sh",
    f"cd /w claude-ops detach --log {LOG} -- run_suite.sh",
    f"cd /w && claude-ops detach --log {LOG} -- other.sh",
])
def test_other_leading_cd_shapes_left_alone(command):
    assert hook.rewrite(command, "/home/u/proj", CONF) is None
