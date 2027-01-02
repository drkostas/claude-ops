"""What has to stand before an act: what each check holds, and the near misses that must pass."""
import json
import subprocess

import pytest

from claude_ops.hooks import flows, steps_before

READ = {"only": {"action": "mail"}, "keys": ["thread_id", "to"], "reads": "read_mail|search_mail", "say": "Read the conversation first."}
MAIL = {"action": "mail", "thread_id": "thread-0001", "to": "ana@example.org"}


def transcript(path, *calls):
    """A transcript with one call and its answer for each (tool, input, answer, is_error)."""
    with open(path, "w") as f:
        for n, (tool, given, answer, *bad) in enumerate(calls):
            f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"t{n}", "name": tool, "input": given}]}}) + "\n")
            f.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{n}", "content": answer,
                                                                         "is_error": bool(bad and bad[0])}]}}) + "\n")
    return str(path)


def read_first(path, given=MAIL, **settings):
    return steps_before.read_first(flows.Call({"tool_name": "ask", "tool_input": given, "transcript_path": path}, {**READ, **settings}))


@pytest.mark.parametrize("calls", [
    [("read_mail", {"id": "thread-0001"}, "Hello")],
    [("search_mail", {"query": "from:Ana"}, [{"type": "text", "text": "thread thread-0001, 2 messages"}])],
    [("search_mail", {"query": "from:ANA@example.org"}, "nothing found")],
])
def test_a_conversation_that_was_read_passes(tmp_path, calls):
    assert read_first(transcript(tmp_path / "t", *calls)) == flows.Pass()


@pytest.mark.parametrize("calls", [
    [],
    [("read_mail", {"id": "thread-0002"}, "Hello from ben@example.org")],
    [("write_file", {"text": "thread-0001 ana@example.org"}, "ok")],
    [("read_mail", {"id": "9"}, "no access to thread-0001", True)],
])
def test_a_conversation_nobody_read_is_held(tmp_path, calls):
    assert read_first(transcript(tmp_path / "t", *calls)) == flows.Hold("Read the conversation first.")


T, A, B = "thread-0001", "ana@example.org", "ben@example.org"
BOTH = [f"{A}, {B}", f"{A}; Ben <{B}>", f"{A}, Ben {B}", [A, B]]


def searches(path, *reads):
    return transcript(path, *(("search_mail", {"query": r}, "nothing found") for r in reads))


@pytest.mark.parametrize("to, reads, passes", [
    *((to, [A], True) for to in (f"Ana <{A}>", f'"Doe, Ana" <{A}>', f"{A} <{A}>", "Ana <ANA@EXAMPLE.ORG>")),
    (f"Ana <{A}>", [B], False),
    (f'"{B}" <{A}>', [A], True),                            # the name is another address
    (f'"{B}" <{A}>', [B], False),
    *((to, [one], False) for to in BOTH for one in (A, B)),
    *((to, [A, B], True) for to in BOTH),
    *((to, [T], True) for to in BOTH),
    ("Ana Smith", ["Ana Smith"], True),
    ("Ana Smith", [A], False),
])
def test_each_address_of_a_field_must_have_been_read(tmp_path, to, reads, passes):
    answer = read_first(searches(tmp_path / "t", *reads), {**MAIL, "to": to})
    assert answer == (flows.Pass() if passes else flows.Hold("Read the conversation first."))


def test_a_thread_id_that_looks_like_an_address_is_read_as_one(tmp_path):
    given = {**MAIL, "thread_id": "<m1@mail.example.org>"}
    assert read_first(searches(tmp_path / "t", "<m1@mail.example.org>"), given) == flows.Pass()


@pytest.mark.parametrize("to, reads, passes", [
    (f"{B} <{A}>", [A], True),                              # a name without quotes
    (f"'{A}' <{A}>", [A], True),
    (f"<mailto:{A}>", [A], True),
    (f"Team: {A}, {B};", [A, B], True),
    (f"Ben <{B}> Ana <{A}>", [A], False),                   # no comma between them
    (f"{B} Ana <{A}>", [A], False),
    (f"{A}\n<{B}>", [B], False),                            # one address on each line
    (f"{A}/{B}", [A], False),
    (f"{B} <Ben>, {A}", [A], False),                        # no address in the brackets, so the one before them is no name
    (f'"{B}", "Ana" <{A}>', [A], False),
    (f'5" {B}, "Ana" <{A}>', [A], False),                   # a quote that nobody closed
    (f'"ben b"@example.org, {A}', [A], False),
    (["a@b", A], [A], False),                               # as short as an address can be
    ([f"Ana <{A}>", "Ben"], [A], True),
    (["Ana Smith", "Ben Smith"], ["Ben Smith"], True),
    ("@ana", ["@ana"], True),
])
def test_no_address_is_lost_and_no_name_is_taken_for_one(tmp_path, to, reads, passes):
    answer = read_first(searches(tmp_path / "t", *reads), {**MAIL, "to": to})
    assert answer == (flows.Pass() if passes else flows.Hold("Read the conversation first."))


def test_two_fields_that_were_each_read_in_part_are_held(tmp_path):
    given = {**MAIL, "thread_id": [A, "cy@example.org"], "to": [B, "di@example.org"]}
    assert read_first(searches(tmp_path / "t", A, B), given) == flows.Hold("Read the conversation first.")


def test_an_address_read_before_the_part_that_was_looked_at_is_not_known(tmp_path):
    path = transcript(tmp_path / "t", ("search_mail", {"query": A}, "nothing found"), ("other", {}, "x" * 5000),
                      ("search_mail", {"query": B}, "nothing found"))
    given = {**MAIL, "to": [A, B]}
    assert read_first(path, given, most_bytes=2000) is None
    assert read_first(path, given, most_bytes=2000, older="holds") == flows.Hold("Read the conversation first.")
    assert read_first(path, given) == flows.Pass()


def test_nothing_is_said_when_it_cannot_be_known(tmp_path):
    path = transcript(tmp_path / "t", ("read_mail", {"id": "thread-0001"}, "Hello"), ("other", {}, "x" * 5000))
    assert read_first(path, most_bytes=2000) is None           # the read stands before the part that was looked at
    assert read_first(path, most_bytes=2000, older="holds") == flows.Hold("Read the conversation first.")
    assert read_first(path, older="holds") == flows.Pass()
    assert read_first(str(tmp_path / "missing")) is None
    assert read_first(str(tmp_path / "missing"), older="holds") is None
    assert read_first(path, {**MAIL, "action": "unlock"}) is None
    assert read_first(path, {"action": "mail", "to": []}) is None


def asked(*questions):
    return steps_before.asked_well(flows.Call({"tool_name": "ask", "tool_input": {"questions": list(questions)}},
                                              {"empty": [r"(?i)\banything (?:else )?(?:that )?you (?:want|would like) to (?:add|change)\b"]}))


def test_a_recommended_choice_has_words_under_it():
    good = {"text": "Which one?", "choices": [{"title": "The blue one (Recommended)", "text": "It costs 3 euros."}, "The red one"]}
    assert asked(good) == flows.Pass()
    for bare in ("The blue one (Recommended)", {"title": "The blue one (Recommended)", "text": " "}):
        answer = asked({"text": "Which one?", "choices": [bare, "The red one"]})
        assert isinstance(answer, flows.Hold) and 'recommends "The blue one"' in answer.say


def test_a_second_question_that_decides_nothing_is_held():
    first = {"text": "Which one?", "choices": ["Blue", "Red"]}
    answer = asked(first, {"text": "Is there anything you would like to add or change?", "kind": "text"})
    assert isinstance(answer, flows.Hold) and "Question 2" in answer.say
    assert asked(first, {"text": "Which name shall it have?", "kind": "text"}) == flows.Pass()
    assert asked({"text": "Is there anything you want to change?", "kind": "text"}) == flows.Pass()   # the only question is a question


@pytest.mark.parametrize("given", [None, "no json", [], ["text"], [{"choices": [None, 3]}], [{"choices": "a"}]])
def test_a_strange_form_breaks_nothing(given):
    answer = steps_before.asked_well(flows.Call({"tool_name": "ask", "tool_input": {"questions": given}}, {}))
    assert answer is None or answer == flows.Pass()


@pytest.fixture
def repo(tmp_path):
    def git(*a):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=a", "-c", "user.email=a@example.org", *a], check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    git("remote", "add", "origin", "https://example.org/garden/shed.git")
    (tmp_path / "old.py").write_text("a = 1\n")
    git("add", "old.py")
    git("commit", "-qm", "one")
    git("branch", "base")
    return tmp_path, git


def layer(folder, body, repositories="garden/", more=""):
    command = f"gh pr create --title New --body '{body}'{more}"
    return steps_before.layer_named(flows.Call({"tool_name": "Bash", "cwd": str(folder), "tool_input": {"command": command}}, {
        "repositories": repositories, "base": "base", "files": ["*.py"], "but": ["tests/*"], "names": r"(?i)general code", "say": "Say where general code went."}))


def test_a_new_file_of_code_needs_its_layer(repo):
    folder, git = repo
    (folder / "old.py").write_text("a = 2\n")
    (folder / "tests").mkdir()
    (folder / "tests" / "test_old.py").write_text("")
    git("add", ".")
    git("commit", "-qm", "two")
    assert layer(folder, "A change") is None                 # a changed file and a new test add no code to place
    (folder / "clock.py").write_text("")
    git("add", ".")
    git("commit", "-qm", "three")
    answer = layer(folder, "A change")
    assert isinstance(answer, flows.Hold) and "adds clock.py." in answer.say
    assert layer(folder, "General code: none, it only reads our list") == flows.Pass()
    assert layer(folder, "A change", repositories="other/") is None
    assert layer(folder, "A change", more=" --repo garden/house") is None     # opened for another repository from this folder
    assert isinstance(layer(folder, "A change", more=" -R garden/shed"), flows.Hold)


def test_a_no_of_git_holds_no_pull_request(repo):
    folder, git = repo
    (folder / "clock.py").write_text("")
    git("add", ".")
    git("commit", "-qm", "two")
    assert isinstance(layer(folder, "A change"), flows.Hold)
    assert layer(folder / "missing", "A change") is None
    git("branch", "-m", "base", "gone")
    assert layer(folder, "A change") is None                 # the base does not exist
    git("branch", "-m", "gone", "base")
    assert isinstance(layer(folder, "A change", repositories=""), flows.Hold)
    git("remote", "remove", "origin")
    assert layer(folder, "A change", repositories="") is None    # no origin, although an empty pattern matches every text


def test_other_commands_are_not_looked_at(repo):
    folder, _ = repo
    for command in ("gh pr view 3", "echo gh pr create", "git status"):
        assert steps_before.layer_named(flows.Call({"tool_name": "Bash", "cwd": str(folder), "tool_input": {"command": command}}, {"files": ["*"]})) is None


@pytest.mark.parametrize("command, held", [
    ("gh repo create garden/shed --private", True),
    ("cd /tmp && GH_TOKEN=x /usr/bin/gh repo create garden/shed", True),
    ("gh repo view garden/shed", False),
    ("echo 'gh repo create garden/shed'", False),
    ("grep -rn 'gh repo create' docs", False),
    ("cat > /tmp/a.sh <<'E'\ngh repo create garden/shed\nE", False),
])
def test_only_a_program_that_starts_is_held(command, held):
    answer = steps_before.runs(flows.Call({"tool_name": "Bash", "cwd": "/", "tool_input": {"command": command}},
                                          {"programs": [["gh", "repo", "create"]], "say": "Ask first."}))
    assert answer == (flows.Hold("Ask first.") if held else None)
