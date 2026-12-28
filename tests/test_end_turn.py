"""The hook that ends a turn with a tool call. It may do so only when every check of a normal end ran and passed."""
import io
import json
import sys

import pytest

from claude_ops import watch
from claude_ops.hooks import end_turn
from claude_ops.transcript import stopped_by_hook

CALL = "toolu_01"
USER = {"type": "user", "message": {"role": "user", "content": "close it"}}
TEXT = {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "The page is live."}]}}
USE = {"type": "assistant", "message": {"id": "m1", "stop_reason": "tool_use", "content": [
    {"type": "tool_use", "id": CALL, "name": "close", "input": {}}]}}
RESULT = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": CALL, "content": "ok"}]}}
STOPPED = {"type": "attachment", "attachment": {"type": "hook_stopped_continuation", "hookEvent": "PostToolBatch"}}


def ended(count):
    return {"type": "system", "subtype": "stop_hook_summary", "hookCount": count}


class Session:
    def __init__(self, folder):
        self.folder, self.transcript = folder, folder / "s.jsonl"
        self.settings, self.checks = folder / "settings.json", []
        self.write(ended(0), USER, TEXT, USE, RESULT)

    def write(self, *records):
        self.transcript.write_text("".join(json.dumps(r) + "\n" for r in records))

    def check(self, body, **entry):
        """A Stop hook that notes what it was given and then runs `body`."""
        n = len(self.checks)
        script = self.folder / f"check{n}.py"
        script.write_text("import json, sys, time\nevent = json.load(sys.stdin)\n"
                          f"open({str(self.folder / f'given{n}.json')!r}, 'w').write(json.dumps(event))\n{body}\n")
        self.checks.append({"type": "command", "command": f"{sys.executable} {script}", **entry})
        self.write(ended(len(self.checks)), USER, TEXT, USE, RESULT)

    def given(self, n=0):
        f = self.folder / f"given{n}.json"
        return json.loads(f.read_text()) if f.exists() else None

    def close(self, monkeypatch, capsys, *args, calls=None, answer="ok"):
        self.settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": self.checks}]}}))
        event = {"hook_event_name": "PostToolBatch", "transcript_path": str(self.transcript), "session_id": "s", "tool_calls":
                 calls or [{"tool_name": "close", "tool_input": {"end": True}, "tool_use_id": CALL, "tool_response": answer}]}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
        monkeypatch.setattr(end_turn, "WRITTEN_S", 0.2)
        assert end_turn.main(["--tool", "close", "--settings", str(self.settings), *args]) == 0
        out = capsys.readouterr().out
        return json.loads(out) if out else None


@pytest.fixture
def session(tmp_path):
    return Session(tmp_path)


def goes_on(answer, *words):
    assert answer and "continue" not in answer, answer
    said = answer["hookSpecificOutput"]["additionalContext"]
    assert all(w in said for w in words), said
    return True


def test_the_turn_ends_when_every_check_passes_and_each_was_given_the_last_text(session, monkeypatch, capsys):
    session.check("")
    session.check("")
    assert session.close(monkeypatch, capsys)["continue"] is False
    for n in (0, 1):
        given = session.given(n)
        assert given["hook_event_name"] == "Stop" and given["last_assistant_message"] == "The page is live."
        assert given["stop_hook_active"] is False and "tool_calls" not in given


@pytest.mark.parametrize("body", [
    "print(json.dumps({'hookSpecificOutput': {'additionalContext': 'ask first'}}))",
    "print(json.dumps({'decision': 'block', 'reason': 'ask first'}))",
    "sys.stderr.write('ask first'); sys.exit(2)"])
def test_a_check_that_holds_keeps_the_turn_and_its_words_reach_the_session(session, monkeypatch, capsys, body):
    session.check("")
    session.check(body)
    assert goes_on(session.close(monkeypatch, capsys), end_turn.HELD, "ask first")


@pytest.mark.parametrize("body,entry", [
    ("sys.exit(1)", {}), ("print('fine')", {}), ("print(json.dumps({'systemMessage': 'a line for the user'}))", {}),
    ("time.sleep(30)", {"timeout": 1})])
def test_a_check_that_breaks_never_ends_the_turn(session, monkeypatch, capsys, body, entry):
    session.check(body, **entry)
    assert goes_on(session.close(monkeypatch, capsys), "End it as usual")


def test_the_words_of_one_check_are_kept_when_another_breaks(session, monkeypatch, capsys):
    session.check("print(json.dumps({'decision': 'block', 'reason': 'here is your next piece'}))")
    session.check("sys.exit(1)")
    assert goes_on(session.close(monkeypatch, capsys), "here is your next piece")


@pytest.mark.parametrize("entry", [{"type": "prompt", "prompt": "is it done"}, {"async": True}, {"if": "Bash(ls)"}])
def test_a_check_only_claude_code_can_run_keeps_the_turn_and_no_other_runs_twice(session, monkeypatch, capsys, entry):
    session.check("")
    session.checks.append({"type": "command", "command": "true", **entry})
    session.write(ended(2), USER, TEXT, USE, RESULT)
    assert goes_on(session.close(monkeypatch, capsys), "only Claude Code can run")
    assert session.given() is None


@pytest.mark.parametrize("ran", [0, 2, None])
def test_a_check_this_hook_does_not_know_of_keeps_the_turn(session, monkeypatch, capsys, ran):
    session.check("")
    session.write(*([] if ran is None else [ended(ran)]), USER, TEXT, USE, RESULT)
    assert goes_on(session.close(monkeypatch, capsys), "1 checks are known here")


def test_the_newest_normal_end_counts_and_not_an_older_one(session, monkeypatch, capsys):
    session.check("")
    session.write(ended(3), USER, ended(1), USER, TEXT, USE, RESULT)
    assert session.close(monkeypatch, capsys)["continue"] is False


def test_no_text_or_a_second_call_keeps_the_turn(session, monkeypatch, capsys):
    session.write(ended(0), USER, USE, RESULT)
    assert goes_on(session.close(monkeypatch, capsys), "no text")
    session.write(ended(0), USER, TEXT, USE, RESULT)
    one = {"tool_name": "close", "tool_use_id": CALL, "tool_input": {}, "tool_response": "ok"}
    assert goes_on(session.close(monkeypatch, capsys, calls=[one, {**one, "tool_name": "Read"}]), "another call")


def test_a_step_of_several_calls_ends_the_turn_only_when_each_may_stand_there_and_was_accepted(session, monkeypatch, capsys):
    two = {"type": "assistant", "message": {"id": "m1", "content": [{"type": "tool_use", "id": "toolu_02", "name": "note"}]}}
    session.write(ended(0), USER, TEXT, USE, two, RESULT)
    one = {"tool_name": "close", "tool_use_id": CALL, "tool_input": {"end": True}, "tool_response": '{"ok": true}'}
    note = {"tool_name": "note", "tool_use_id": "toolu_02", "tool_input": {}, "tool_response": [{"type": "text", "text": '{"ok": true}'}]}
    args = ("--when", "end", "--accepted", r'ok\\*": ?true', "--beside", "note|remind", "--read", "hint")

    def close(*calls):
        return session.close(monkeypatch, capsys, *args, calls=list(calls))

    assert close(one, note)["continue"] is False and close(note, one)["continue"] is False
    assert goes_on(close(one, {**note, "tool_name": "notes"}), "another call stands")
    assert goes_on(close(one, {**note, "tool_response": '{"ok": false}'}), "not accepted")
    assert goes_on(close(one, {**note, "tool_response": '{"ok": true, "hint": "read me"}'}), "to read first")
    assert goes_on(close({**one, "tool_response": '{"ok": true, "hint": "read me"}'}, note), "to read first")
    # the message made two calls and the event names one
    assert goes_on(close(one), "another call as well")


def test_a_call_that_is_not_written_yet_is_waited_for_and_then_given_up(session, monkeypatch, capsys):
    session.write(ended(0), USER)
    assert goes_on(session.close(monkeypatch, capsys), "not in the transcript")


def test_a_call_that_did_not_ask_or_was_refused_says_nothing(session, monkeypatch, capsys):
    assert session.close(monkeypatch, capsys, "--when", "other") is None
    assert session.close(monkeypatch, capsys, "--accepted", "^ok$", answer="refused") is None
    assert session.close(monkeypatch, capsys, calls=[{"tool_name": "closed", "tool_use_id": CALL}]) is None
    assert session.close(monkeypatch, capsys, "--when", "end", "--accepted", "^ok$")["continue"] is False


def test_a_second_try_in_one_turn_tells_the_checks_that_the_turn_was_held(session, monkeypatch, capsys):
    session.check("")
    held = {"type": "attachment", "attachment": {"type": "hook_additional_context", "hookEvent": "PostToolBatch",
                                                 "content": [end_turn.HELD + "\n\nask first"]}}
    session.write(ended(1), USER, held, TEXT, USE, RESULT)
    session.close(monkeypatch, capsys)
    assert session.given()["stop_hook_active"] is True
    # near miss: other words a hook added to the turn are no hold
    session.write(ended(1), USER, {"type": "attachment", "attachment": {**held["attachment"], "content": ["news"]}}, TEXT, USE, RESULT)
    session.close(monkeypatch, capsys)
    assert session.given()["stop_hook_active"] is False


def test_the_checks_come_from_the_settings_the_project_and_the_plugins_that_are_on(tmp_path, monkeypatch):
    def put(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
    hooks = lambda c: {"Stop": [{"hooks": [{"type": "command", "command": c}]}]}  # noqa: E731
    home, project = tmp_path / "home", tmp_path / "project"
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.setattr(end_turn, "MANAGED", tmp_path / "none.json")
    put(home / "settings.json", {"hooks": hooks("one"), "enabledPlugins": {"a@x": True, "b@x": True, "c@x": False}})
    put(project / ".claude" / "settings.json", {"hooks": hooks("one")})
    put(project / ".claude" / "settings.local.json", {"hooks": hooks("two"), "enabledPlugins": {"b@x": False}})
    put(home / "plugins" / "installed_plugins.json",
        {"plugins": {f"{n}@x": [{"installPath": str(tmp_path / n)}] for n in "abc"}})
    for n in "abc":
        put(tmp_path / n / "hooks" / "hooks.json", {"hooks": hooks(f"plugin {n}")})
    found = end_turn.stop_hooks(end_turn.settings_files(str(project), home), None, home)
    assert [h["command"] for h, _ in found] == ["one", "two", "plugin a"]
    assert found[2][1] == {"CLAUDE_PLUGIN_ROOT": str(tmp_path / "a")}
    (home / "settings.json").write_text("{")
    with pytest.raises(end_turn.Unknown):
        end_turn.stop_hooks(end_turn.settings_files(str(project), home), None, home)


def test_a_turn_a_hook_ended_is_over_and_one_that_goes_on_is_not(session):
    session.write(USER, TEXT, USE, RESULT)
    assert watch.turn_state(session.transcript) == "tool result"
    session.write(USER, TEXT, USE, RESULT, STOPPED)
    assert watch.turn_state(session.transcript) == "ended"
    # with two calls at once the note can stand between their results
    session.write(USER, TEXT, USE, STOPPED, RESULT)
    assert watch.turn_state(session.transcript) == "ended"
    # near miss: the note of an earlier turn, and a message of the user after it
    session.write(USER, TEXT, USE, RESULT, STOPPED, USER, TEXT, USE, RESULT)
    assert watch.turn_state(session.transcript) == "tool result"
    session.write(USER, TEXT, USE, RESULT, STOPPED, USER)
    assert watch.turn_state(session.transcript) == "message"
    assert not stopped_by_hook([USER, TEXT, USE, RESULT])
