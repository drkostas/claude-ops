import json

import pytest

from claude_ops.hooks import rule_moments as rm

RULES = {"r1": "Run the checks first."}


def moment(name, conditions, rules=("r1",)):
    return {"name": name, **conditions, "rules": list(rules)}


def write(tmp_path, moments, rules=RULES, front=(), **more):
    # rules=None leaves the rules file out, to test a missing one.
    if rules is not None:
        (tmp_path / "rules.json").write_text(json.dumps(rules))
    (tmp_path / "all.md").write_text("# All rules\n")
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "rules": "rules.json", "whole": "all.md", "front": list(front), "moments": moments, **more,
    }))
    return str(path)


def load(tmp_path, moments, **kw):
    return rm.read(write(tmp_path, moments, **kw))


def bash(command, cwd):
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


def tool(name, cwd, **tool_input):
    return {"tool_name": name, "tool_input": tool_input, "cwd": str(cwd)}


def prompt(text, cwd):
    return {"hook_event_name": "UserPromptSubmit", "prompt": text, "cwd": str(cwd)}


def names(found):
    return [m["name"] for m in found]


@pytest.mark.parametrize("command", [
    "git push",
    "cd x && git push origin a",
    'bash -c "git push"',
])
def test_bare_finds_a_command_that_runs(tmp_path, command):
    rules = load(tmp_path, [moment("push", {"bare": r"\bgit push\b"})])
    assert names(rm.belongs(rules, bash(command, tmp_path))) == ["push"]


@pytest.mark.parametrize("command", [
    "git commit -m 'git push'",
    'echo "git push"',
    "cat <<'EOF'\ngit push\nEOF",
])
def test_bare_does_not_find_words_in_quotes_or_a_heredoc(tmp_path, command):
    rules = load(tmp_path, [moment("push", {"bare": r"\bgit push\b"})])
    assert rm.belongs(rules, bash(command, tmp_path)) == []


@pytest.mark.parametrize("command", [
    "git push",
    "cd x && git push origin a",
    'bash -c "git push"',
    "git commit -m 'git push'",
    'echo "git push"',
    "cat <<'EOF'\ngit push\nEOF",
])
def test_command_finds_the_words_in_quotes_too(tmp_path, command):
    rules = load(tmp_path, [moment("push", {"command": r"\bgit push\b"})])
    assert names(rm.belongs(rules, bash(command, tmp_path))) == ["push"]


@pytest.mark.parametrize("payload", [
    tool("Write", "", file_path="a.tsx"),
    tool("Edit", "", file_path="a.tsx"),
    bash("echo x > a.tsx", ""),
    bash("sed -i '' 's/a/b/' a.tsx", ""),
    bash("cp b a.tsx", ""),
    bash("F=a.tsx; echo x > $F", ""),
])
def test_files_finds_a_changed_file(tmp_path, payload):
    payload["cwd"] = str(tmp_path)
    rules = load(tmp_path, [moment("tsx", {"files": r"\.tsx$"})])
    assert names(rm.belongs(rules, payload)) == ["tsx"]


@pytest.mark.parametrize("payload", [
    bash("cat a.tsx", ""),
    bash("grep x a.tsx > out.txt", ""),
    tool("Read", "", file_path="a.tsx"),
])
def test_files_does_not_find_a_file_only_read(tmp_path, payload):
    payload["cwd"] = str(tmp_path)
    rules = load(tmp_path, [moment("tsx", {"files": r"\.tsx$"})])
    assert rm.belongs(rules, payload) == []


def test_tool_matches_the_whole_name(tmp_path):
    rules = load(tmp_path, [moment("write", {"tool": "Write"})])
    assert names(rm.belongs(rules, tool("Write", tmp_path, file_path="a.md"))) == ["write"]
    assert rm.belongs(rules, tool("NotebookWrite", tmp_path, file_path="a.md")) == []


def test_folder_counts_cwd_and_the_folder_after_cd(tmp_path):
    rules = load(tmp_path, [moment("app", {"folder": r"/app$"})])
    assert names(rm.belongs(rules, bash("ls", tmp_path / "app"))) == ["app"]
    assert names(rm.belongs(rules, bash("cd app && ls", tmp_path / "proj"))) == ["app"]
    assert rm.belongs(rules, bash("ls", tmp_path / "proj")) == []


def test_two_conditions_must_both_hold(tmp_path):
    rules = load(tmp_path, [moment("both", {"bare": r"\bgit push\b", "files": r"\.tsx$"})])
    assert rm.belongs(rules, bash("git push", tmp_path)) == []
    assert rm.belongs(rules, bash("echo x > a.tsx", tmp_path)) == []
    assert names(rm.belongs(rules, bash("git push && echo x > a.tsx", tmp_path))) == ["both"]


def test_a_list_of_patterns_needs_only_one(tmp_path):
    rules = load(tmp_path, [moment("tags", {"bare": [r"\bgit push\b", r"\bgit tag\b"]})])
    assert names(rm.belongs(rules, bash("git tag v1", tmp_path))) == ["tags"]


def test_prompt_matches_a_prompt_and_no_tool_call(tmp_path):
    rules = load(tmp_path, [moment("deploy", {"prompt": r"\bdeploy\b"})])
    assert names(rm.belongs(rules, prompt("please deploy now", tmp_path))) == ["deploy"]
    assert rm.belongs(rules, bash("echo deploy", tmp_path)) == []


def test_a_moment_without_prompt_matches_no_prompt(tmp_path):
    rules = load(tmp_path, [moment("cmd", {"command": r"deploy"})])
    assert rm.belongs(rules, prompt("deploy", tmp_path)) == []


def test_a_moment_without_a_condition_matches_nothing(tmp_path):
    rules = load(tmp_path, [moment("bare-name", {})])
    assert rm.belongs(rules, bash("git push", tmp_path)) == []
    assert rm.belongs(rules, prompt("git push", tmp_path)) == []


def test_text_is_a_plain_text(tmp_path):
    rules = load(tmp_path, [moment("m", {"bare": "x"})], rules={"r1": "Run the checks first."})
    assert rm.text(rules, "r1") == "Run the checks first."


def test_text_is_a_path_relative_to_the_rules_file(tmp_path):
    (tmp_path / "texts").mkdir()
    (tmp_path / "texts" / "r2.md").write_text("From a file.\n")
    rules = load(tmp_path, [moment("m", {"bare": "x"})], rules={"r2": "texts/r2.md"})
    assert rm.text(rules, "r2") == "From a file.\n"


def test_text_is_a_file_object(tmp_path):
    (tmp_path / "texts").mkdir()
    (tmp_path / "texts" / "r3.md").write_text("From a file.\n")
    rules = load(tmp_path, [moment("m", {"bare": "x"})], rules={"r3": {"file": "texts/r3.md"}})
    assert rm.text(rules, "r3") == "From a file.\n"


def test_text_keeps_crlf_line_endings(tmp_path):
    # Written as bytes so that no newline translation hides a change.
    (tmp_path / "crlf.md").write_bytes(b"line one\r\nline two\r\n")
    rules = load(tmp_path, [moment("m", {"bare": "x"})], rules={"r4": {"file": "crlf.md"}})
    assert rm.text(rules, "r4") == "line one\r\nline two\r\n"


def test_text_of_a_missing_file_is_unreadable(tmp_path):
    rules = load(tmp_path, [moment("m", {"bare": "x"})], rules={"r5": {"file": "missing.md"}})
    with pytest.raises(rm.Unreadable):
        rm.text(rules, "r5")


def test_missing_settings_is_unreadable(tmp_path):
    path = tmp_path / "settings.json"
    with pytest.raises(rm.Unreadable) as err:
        rm.read(str(path))
    assert str(err.value.path) == str(path)


@pytest.mark.parametrize("body", ["{not json", "[]"])
def test_broken_settings_is_unreadable(tmp_path, body):
    path = tmp_path / "settings.json"
    path.write_text(body)
    with pytest.raises(rm.Unreadable) as err:
        rm.read(str(path))
    assert str(err.value.path) == str(path)


def test_missing_rules_file_is_unreadable_and_fills_whole(tmp_path):
    path = write(tmp_path, [moment("m", {"bare": "x"})], rules=None)
    with pytest.raises(rm.Unreadable) as err:
        rm.read(path)
    assert str(err.value.path) == str(tmp_path / "rules.json")
    assert err.value.whole


def test_good_settings_with_a_front_rule_have_no_faults(tmp_path):
    rules = load(
        tmp_path,
        [moment("push", {"bare": r"\bgit push\b"})],
        rules={"r1": "Run the checks first.", "intro": "Start here."},
        front=["intro"],
    )
    assert rm.faults(rules) == []


def test_a_rule_without_a_moment_is_a_fault(tmp_path):
    rules = load(
        tmp_path,
        [moment("push", {"bare": r"\bgit push\b"})],
        rules={"r1": "Run the checks first.", "orphan": "Nobody uses me."},
    )
    assert any("orphan" in f for f in rm.faults(rules))


def test_a_moment_without_a_rule_is_a_fault(tmp_path):
    rules = load(tmp_path, [moment("lonely", {"bare": "x"}, rules=[])])
    assert any("lonely" in f for f in rm.faults(rules))


def test_a_pattern_that_does_not_compile_is_a_fault(tmp_path):
    rules = load(tmp_path, [moment("broken", {"bare": "("})])
    assert any("broken" in f for f in rm.faults(rules))


def test_an_unknown_id_is_a_fault(tmp_path):
    rules = load(tmp_path, [moment("ghosted", {"bare": "x"}, rules=["ghost"])])
    assert any("ghost" in f for f in rm.faults(rules))


def test_a_misspelled_condition_is_a_fault(tmp_path):
    rules = load(tmp_path, [moment("typo", {"comand": "x"})])
    assert any("typo" in f for f in rm.faults(rules))

def test_input_finds_what_the_call_gives_its_tool(tmp_path):
    rules = load(tmp_path, [moment("waits", {"tool": "notes__send", "input": r"(?m)^when: \S"})])
    assert names(rm.belongs(rules, tool("notes__send", tmp_path, when="tomorrow", text="x"))) == ["waits"]
    # an empty option, the same word inside of a text, and the same input for another tool are no matches
    assert not rm.belongs(rules, tool("notes__send", tmp_path, when="", text="x"))
    assert not rm.belongs(rules, tool("notes__send", tmp_path, text="say when: later"))
    assert not rm.belongs(rules, tool("notes__read", tmp_path, when="tomorrow"))


def test_input_reads_values_that_are_not_text(tmp_path):
    rules = load(tmp_path, [moment("background", {"input": r"(?m)^run_in_background: true$"})])
    call = bash("make all", tmp_path)
    assert not rm.belongs(rules, call)
    call["tool_input"]["run_in_background"] = True
    assert names(rm.belongs(rules, call)) == ["background"]


@pytest.mark.parametrize("unless", [{"command": "--dry-run"}, [{"tool": "Read"}, {"command": "--dry-run"}]])
def test_a_moment_does_not_match_when_its_unless_holds(tmp_path, unless):
    rules = load(tmp_path, [moment("push", {"bare": r"\bgit push\b", "unless": unless})])
    assert names(rm.belongs(rules, bash("git push", tmp_path))) == ["push"]
    assert rm.belongs(rules, bash("git push --dry-run", tmp_path)) == []


def test_check_reads_the_conditions_of_unless(tmp_path):
    rules = load(tmp_path, [moment("push", {"bare": "x", "unless": [{"comand": "y"}, {}, {"command": "("}]})])
    said = " | ".join(rm.faults(rules))
    assert "'comand'" in said and "no condition" in said and "does not compile" in said


@pytest.mark.parametrize("command, matches", [
    ("git push --dry-run", False),
    ("cd x && git push --dry-run", False),
    ("git push --dry-run && git push", True),
    ("git push # not --dry-run", True),
])
def test_unless_takes_out_only_the_command_it_holds_for(tmp_path, command, matches):
    rules = load(tmp_path, [moment("push", {"bare": r"\bgit push\b", "unless": {"command": "--dry-run"}})])
    assert bool(rm.belongs(rules, bash(command, tmp_path))) is matches


def test_an_unless_with_an_unknown_key_takes_nothing_out(tmp_path):
    rules = load(tmp_path, [moment("push", {"bare": r"\bgit push\b", "unless": {"command": "-n", "comand": "x"}})])
    assert names(rm.belongs(rules, bash("git push -n", tmp_path))) == ["push"]
