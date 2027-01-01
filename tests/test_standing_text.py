"""A text of rules stays in front of a session, and comes back after a compaction."""
import datetime as dt
import io
import json
import time

import pytest

from claude_ops.hooks import standing_text as st

SESSION = "0d0e0f10-1111-4222-8333-444455556666"


def line(kind, ago=0.0, **more):
    at = dt.datetime.fromtimestamp(time.time() - ago, dt.timezone.utc).isoformat().replace("+00:00", "Z")
    return json.dumps({"type": kind, "timestamp": at, **more}, separators=(",", ":")) + "\n"


def added(text, ago=0.0, **more):
    return line("attachment", ago, attachment={"type": "hook_additional_context", "content": ["another hook", text]}, **more)


def boundary(ago=0.0):
    return line("system", ago, subtype="compact_boundary")


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_OPS_STANDING_TEXT", str(tmp_path / "state"))
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    rules, talk = tmp_path / "rules.md", tmp_path / "talk.jsonl"
    rules.write_text("# Rules\n\nNever push on a Friday.\n")

    def call(event="UserPromptSubmit", *args, **payload):
        body = {"hook_event_name": event, "session_id": SESSION, "transcript_path": str(talk), **payload}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(body)))
        assert st.main(["--file", str(rules), *args]) == 0
        out = capsys.readouterr().out
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else None
    call.rules, call.talk, call.faults = rules, talk, tmp_path / "state" / "faults.log"
    return call


def test_a_new_session_gets_the_text_and_then_not_again(run):
    got = run("SessionStart", source="startup")
    assert "Never push on a Friday." in got
    assert run(prompt="hello") is None                      # not written yet, and nothing was answered since
    run.talk.write_text(added(got) + line("assistant"))
    assert run(prompt="next") is None


def test_a_running_session_gets_it_at_its_next_prompt(run):
    run.talk.write_text(line("assistant", 60))
    assert "Never push" in run(prompt="hello")


def test_a_compaction_brings_it_back_at_once(run):
    got = run("SessionStart", source="startup")
    run.talk.write_text(added(got) + line("assistant"))
    assert run("SessionStart", source="compact") == got
    assert run("SessionStart", source="resume") is None


def test_what_arrived_before_a_compaction_counts_no_more(run):
    got = st.part(run.rules, run.rules.read_text(), 1, 1)
    run.talk.write_text(added(got, 90) + boundary(60) + line("assistant", 30))
    assert run(prompt="go on") == got
    run.talk.write_text(boundary(60) + added(got, 50) + line("assistant", 30))
    assert run(prompt="go on") is None


def test_a_text_that_did_not_arrive_is_given_again(run):
    got = run(prompt="one")
    assert got and run(prompt="two") is None
    run.talk.write_text(line("assistant", -5))              # it went on, and the transcript does not hold the text
    assert run(prompt="three") == got


@pytest.mark.parametrize("wrong", ["a user who quotes it", "a boundary in a quote", "a subagent", "an older version"])
def test_only_the_hooks_own_line_counts_as_arrived(run, wrong):
    got = st.part(run.rules, run.rules.read_text(), 1, 1)
    run.talk.write_text({
        "a user who quotes it": line("user", 60, message={"content": got + ' "hook_additional_context"'}),
        "a boundary in a quote": added(got, 70) + line("user", 60, message={"content": '"subtype":"compact_boundary"'}),
        "a subagent": added(got, 60, isSidechain=True),
        "an older version": added(got.replace("Friday", "Monday"), 60)}[wrong] + line("assistant", 30))
    assert (run(prompt="go on") is None) == (wrong == "a boundary in a quote")


def test_a_changed_file_reaches_the_session_at_its_next_prompt(run):
    got = run("SessionStart", source="startup")
    run.talk.write_text(added(got) + line("assistant"))
    run.rules.write_text("# Rules\n\nNever push on a Monday.\n")
    assert "Monday" in run(prompt="hello")


def test_a_person_who_writes_with_the_session_is_left_alone(run):
    args = ("--quiet", "3600", "--sent", r"^\s*\[bot\]")
    run.talk.write_text(line("assistant", 3000))
    assert run("UserPromptSubmit", *args, prompt="and now this [bot]") is None
    assert run("UserPromptSubmit", *args, prompt="[bot] new work")
    run.talk.write_text(line("assistant", 4000))
    assert run("UserPromptSubmit", *args, prompt="good morning") is None      # given a moment ago
    for mark in run.faults.parent.glob(f"{SESSION}.*"):
        mark.unlink()
    assert run("UserPromptSubmit", *args, prompt="good morning")


def test_a_copy_that_holds_the_text_is_enough(run, tmp_path):
    kept = tmp_path / "kept"
    (kept / "loaded").mkdir(parents=True)
    copy = kept / "copy.md"
    copy.write_text("Contents of rules.md:\n\n" + run.rules.read_text())
    (kept / "loaded" / SESSION).write_text(str(copy))
    assert run("SessionStart", "--kept", str(kept), source="compact") is None
    copy.write_text("Contents of other.md:\n\nNothing.")
    assert run("SessionStart", "--kept", str(kept), source="compact")


def test_nothing_for_a_subagent_or_a_session_without_a_person(run, monkeypatch):
    assert run("SessionStart", source="startup", agent_id="a1") is None
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")
    assert run("SessionStart", source="startup") is None


def test_a_long_text_goes_in_parts_and_loses_no_letter(run):
    whole = "\n".join(f"- rule {i} 😀 " + "x" * (i * 7 % 300) for i in range(150))
    got = st.pieces(whole)
    assert len(got) > 2 and "\n".join(got) == whole
    run.rules.write_text(whole)
    said = [run("SessionStart", "--part", str(n), "--of", str(len(got)), source="compact") for n in range(1, len(got) + 2)]
    assert said[-1] is None and all(st._long(s) <= st.MOST for s in said[:-1])
    assert all(piece in s and "not the whole text" not in s for piece, s in zip(got, said))


def test_a_text_that_outgrew_its_parts_says_so(run, capsys):
    run.rules.write_text("\n".join("x" * 99 for _ in range(300)))
    assert "not the whole text" in run("SessionStart", "--part", "2", "--of", "2", source="compact")
    assert "not the whole text" not in run("SessionStart", "--part", "1", "--of", "2", source="compact")
    assert st.main(["--file", str(run.rules), "--of", "2", "--check"]) == 1
    assert st.main(["--file", str(run.rules), "--of", "4", "--check"]) == 0


@pytest.mark.parametrize("broken", ["no file", "empty", "one long line"])
def test_a_fault_is_written_down_and_stops_nothing(run, broken):
    run.rules.unlink() if broken == "no file" else run.rules.write_text("" if broken == "empty" else "x" * 20_000)
    assert run("SessionStart", source="compact") is None
    assert run.faults.read_text().count("\n") == 1


def test_arrived_reads_the_transcript_alone(run, capsys):
    got = run("SessionStart", source="startup")
    run.talk.write_text(line("assistant"))
    assert st.main(["--file", str(run.rules), "--arrived", str(run.talk)]) == 1
    run.talk.write_text(added(got) + '{"half a line')
    assert st.main(["--file", str(run.rules), "--arrived", str(run.talk)]) == 0
    assert "part 1 of 1: arrived" in capsys.readouterr().out


@pytest.mark.parametrize("wrong", [["--newer-flag"], ["--quiet", "1h"], ["--part", "one"], ["--sent", "("]])
def test_a_wrong_word_in_the_settings_never_blocks_a_prompt(run, wrong):
    """Claude Code reads the exit code 2 of a prompt hook as "erase this prompt", and argparse ends with 2."""
    run.talk.write_text(line("assistant", 60))
    assert run("UserPromptSubmit", *wrong, prompt="hello") is None
    assert run.faults.read_text().count("\n") == 1


def test_a_person_still_sees_what_is_wrong_with_the_line(run):
    with pytest.raises(SystemExit):
        st.main(["--file", str(run.rules), "--check", "--quiet", "1h"])
