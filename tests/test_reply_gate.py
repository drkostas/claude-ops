"""The reply-gate hook: a long final text is held until it is in the app and the chat keeps one line, moments that
were not written down hold too, each thing at most twice, and nothing is held when the app cannot be reached."""
import io
import json
import sys
import time

from claude_ops.hooks import ask_what_you_need as ask
from claude_ops.hooks import reply_gate as rg

CFG = rg.Config({"max_chars": 40, "max_lines": 1, "app_tools": ["mcp__svc__tell"], "how": "Use tell."})
LONG = "This is a report that has far more letters than the chat may keep."


def user(text="go", uuid="u1", entrypoint="cli"):
    return {"type": "user", "uuid": uuid, "timestamp": "2026-01-01T10:00:00Z", "entrypoint": entrypoint,
            "message": {"content": text}}


def says(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def tell(ok=True):
    return [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t", "name": "mcp__svc__tell",
                                                           "input": {}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "is_error": not ok,
                                                      "content": "x"}]}}]


def run(records, tmp_path, cfg=CFG, session="s1"):
    return rg.check({"session_id": session}, cfg, folder=tmp_path, records=records)


def test_short_line_passes(tmp_path):
    assert run([user(), says("Deployed the fix.")], tmp_path) is None


def test_link_counts_by_its_words(tmp_path):
    assert run([user(), says("See [the page](https://example.org/" + "a" * 200 + ")")], tmp_path) is None


def test_long_text_holds_and_says_it_is_not_in_the_app(tmp_path):
    why = run([user(), says(LONG)], tmp_path)
    assert why and "not in the app" in why and "Use tell." in why


def test_two_short_lines_hold(tmp_path):
    assert run([user(), says("Done.\nAlso done.")], tmp_path)


def test_after_a_tell_the_words_differ(tmp_path):
    why = run([user(), *tell(), says(LONG)], tmp_path)
    assert why and "You did put something" in why


def test_a_failed_tell_is_not_in_the_app(tmp_path):
    assert "not in the app" in run([user(), *tell(ok=False), says(LONG)], tmp_path)


def test_held_twice_then_let_go(tmp_path):
    turn = [user(), says(LONG)]
    assert run(turn, tmp_path) and run(turn, tmp_path)
    assert run(turn, tmp_path) is None
    assert run(turn, tmp_path) is None


def test_the_next_turn_is_held_again(tmp_path):
    for _ in range(3):
        run([user(), says(LONG)], tmp_path)
    assert run([user(uuid="u2"), says(LONG)], tmp_path)


def test_app_that_does_not_answer_holds_nothing(tmp_path):
    for command in (["false"], ["/no/such"]):
        assert run([user(), says(LONG)], tmp_path, rg.Config({"max_chars": 40, "moments": command})) is None
    assert run([user(), says(LONG)], tmp_path, rg.Config({"max_chars": 40, "moments": ["true"]}))


def test_commands_that_hang_share_one_limit_and_hold_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(rg, "BUDGET_S", 0.5)
    cfg = rg.Config({"max_chars": 40, "moments": ["sleep", "5"], "text_exempt": ["sleep", "5"]})
    began = time.monotonic()
    assert run([user(), says(LONG)], tmp_path, cfg) is None
    assert time.monotonic() - began < 3


def test_counts_from_counting_do_not_spend_the_holds(tmp_path):
    turn = [user(), says(LONG)]
    counting = rg.Config({"max_chars": 40, "count_only": True})
    for _ in range(3):
        assert run(turn, tmp_path, counting) is None
    assert run(turn, tmp_path)


def test_headless_session_is_never_held(tmp_path):
    assert run([user(entrypoint="sdk-cli"), says(LONG)], tmp_path) is None


def test_no_place_to_count_holds_nothing(tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("x")
    assert run([user(), says(LONG)], blocked) is None


def _moments(tmp_path, *lines):
    script = tmp_path / "m.py"
    script.write_text("import sys\nprint(" + repr("\n".join(lines)) + ")\n")
    return [sys.executable, str(script)]


def test_moments_hold_twice_and_tell_who_gave_up(tmp_path):
    log = tmp_path / "gave.txt"
    sink = tmp_path / "g.py"
    sink.write_text(f"import sys\nopen({str(log)!r}, 'a').write(sys.argv[2] + '\\n')\n")
    cfg = rg.Config({"moments": _moments(tmp_path, json.dumps({"key": "begin:1", "text": "Write a note."}), "junk"),
                     "gave_up": [sys.executable, str(sink)]})
    turn = [user(), says("ok")]
    assert run(turn, tmp_path, cfg) == "Write a note."
    assert run(turn, tmp_path, cfg) == "Write a note."
    assert run(turn, tmp_path, cfg) is None and run(turn, tmp_path, cfg) is None
    assert log.read_text().split() == ["begin:1"]


def test_exempt_session_is_not_held_for_its_text_but_still_for_moments(tmp_path):
    for command in (["true"], ["false"], ["/no/such"]):
        assert run([user(), says(LONG)], tmp_path, rg.Config({"max_chars": 40, "text_exempt": command})) is None
    cfg = rg.Config({"max_chars": 40, "text_exempt": ["true"],
                     "moments": _moments(tmp_path, json.dumps({"key": "a:1", "text": "Write."}))})
    assert run([user(), says(LONG)], tmp_path, cfg) == "Write."
    assert run([user(), says(LONG)], tmp_path, rg.Config({"max_chars": 40, "text_exempt": ["sh", "-c", "exit 3"]}))


def test_each_hold_is_counted(tmp_path):
    for _ in range(3):
        run([user(), says(LONG)], tmp_path)
    lines = [json.loads(line) for line in (tmp_path / "holds.jsonl").read_text().splitlines()]
    assert [(h["key"], h["hold"]) for h in lines] == [("text", 1), ("text", 2)]


def test_count_only_writes_the_line_and_holds_nothing(tmp_path):
    cfg = rg.Config({"max_chars": 40, "count_only": True})
    assert run([user(), says(LONG)], tmp_path, cfg) is None
    line = json.loads((tmp_path / "holds.jsonl").read_text())
    assert line["counted"] is True and line["key"] == "text"


def test_one_turn_is_held_at_most_twice_in_all(tmp_path):
    cfg = rg.Config({"moments": _moments(tmp_path, json.dumps({"key": "a:1", "text": "A."}))})
    turn = [user(), says("ok")]
    assert run(turn, tmp_path, cfg) and run(turn, tmp_path, cfg)
    cfg = rg.Config({"moments": _moments(tmp_path, json.dumps({"key": "b:1", "text": "B."}))})
    assert run(turn, tmp_path, cfg) is None
    assert run([user(uuid="u2"), says("ok")], tmp_path, cfg) == "B."


def test_a_counted_moment_holds_nothing_and_a_held_one_beside_it_does(tmp_path):
    cfg = rg.Config({"moments": _moments(tmp_path, json.dumps({"key": "a:1", "text": "A.", "count": True}),
                                         json.dumps({"key": "b:1", "text": "B."}))})
    assert run([user(), says("ok")], tmp_path, cfg) == "B."
    lines = [json.loads(line) for line in (tmp_path / "holds.jsonl").read_text().splitlines()]
    assert [(h["key"], h.get("counted", False)) for h in lines] == [("a", True), ("b", False)]


def test_a_rider_holds_nothing_alone_and_joins_a_list_that_holds(tmp_path):
    ride = json.dumps({"key": "r:1", "text": "R.", "ride": True})
    assert run([user(), says("ok")], tmp_path, rg.Config({"moments": _moments(tmp_path, ride)})) is None
    cfg = rg.Config({"moments": _moments(tmp_path, ride, json.dumps({"key": "a:1", "text": "A."}))})
    assert run([user(uuid="u2"), says("ok")], tmp_path, cfg) == "A.\n\nR."


def test_without_a_config_nothing_changes(tmp_path):
    assert rg.load(str(tmp_path / "none.json")) is None


def test_the_ask_hook_also_runs_it_on_a_second_stop(tmp_path, monkeypatch, capsys):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps(user()) + "\n")
    config = tmp_path / "c.json"
    config.write_text(json.dumps({"max_chars": 40}))
    monkeypatch.setenv(rg.CONFIG_ENV, str(config))
    monkeypatch.setenv("CLAUDE_OPS_REPLY_STATE", str(tmp_path / "state"))
    event = {"session_id": "s1", "transcript_path": str(transcript), "last_assistant_message": LONG,
             "stop_hook_active": True}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    assert ask.main() == 0
    assert "reply-gate" in json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]


def test_many_open_brackets_do_not_slow_the_length():
    began = time.monotonic()
    rg.length("[" * 100_000 + "[a](" * 20_000)
    assert time.monotonic() - began < 1


def test_an_address_with_brackets_still_counts_by_its_words():
    assert rg.length("[Foo](https://example.org/wiki/Foo_(bar)) done") == (8, 1)


def test_a_command_that_ran_out_of_time_is_written_down_with_what_it_had_said(tmp_path, monkeypatch):
    monkeypatch.setattr(rg, "BUDGET_S", 1.0)
    script = tmp_path / "slow.py"
    script.write_text("import time\nprint(" + repr(json.dumps({"key": "a:1", "text": "A."})) + ", flush=True)\ntime.sleep(9)\n")
    assert run([user(), says("ok")], tmp_path, rg.Config({"moments": [sys.executable, str(script)]})) is None
    lines = [json.loads(line) for line in (tmp_path / "holds.jsonl").read_text().splitlines()]
    assert [(h["key"], h.get("partial", False)) for h in lines] == [("no_answer", False), ("a", True)]


def test_the_log_says_which_flow_a_line_is_of(tmp_path):
    cfg = rg.Config({"moments": _moments(tmp_path, json.dumps({"flow": "J1", "key": "/a/b:1", "text": "x", "count": True}))})
    run([user(), says("ok")], tmp_path, cfg)
    assert json.loads((tmp_path / "holds.jsonl").read_text())["flow"] == "J1"


def test_a_moment_marked_hold_holds_while_the_rest_is_only_counted(tmp_path):
    lines = json.dumps({"key": "a:1", "text": "Only counted."}) + "\n" + json.dumps({"key": "b:1", "text": "Held.", "hold": True})
    cfg = rg.Config({"moments": _moments(tmp_path, lines), "count_only": True})
    assert run([user(), says("ok")], tmp_path, cfg) == "Held."
