"""The raise-gate hook: a turn with a failed call to a watched tool may not end until the report says what
was raised about it, and everything else (the session's own mistakes, ordinary shell errors, a pass with a
reason) goes through."""
import io
import json
import sys

import pytest

from claude_ops.hooks import raise_gate as rg

CFG = rg.Config({"heading": "Raised upstream",
                 "tool_prefixes": ["mcp__svc__"],
                 "programs": ["toolA"], "modules": ["tool_a"],
                 "bash_shapes": ["Traceback", "usage:", "Blocked:"],
                 "ignore": ["was not in your prompt", "Blocked: sleep"]})


def user(text="go"):
    return {"type": "user", "message": {"content": text}}


def call(i, name, **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}}


def result(i, text, error=True):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": i,
                                                      "is_error": error, "content": text}]}}


def says(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def turn(*middle, final="All done.\n\nRaised upstream: none, nothing failed."):
    return [user(), *middle, says(final)]


FAULT = [call("a", "mcp__svc__open", item="x"), result("a", "refused: no such item")]


def test_fault_without_a_line_holds():
    why = rg.check(turn(*FAULT, final="Done.\n\nNothing else."), CFG)
    assert why and "mcp__svc__open" in why and "refused: no such item" in why


def test_item_id_passes():
    assert rg.check(turn(*FAULT, final="Done.\n\n7. **Raised upstream** 5e186818 and b3bbefd5"), CFG) is None


def test_none_with_a_reason_passes_and_bare_none_holds():
    assert rg.check(turn(*FAULT, final="Raised upstream: none, my own typo"), CFG) is None
    assert rg.check(turn(*FAULT, final="Raised upstream: none"), CFG)
    assert rg.check(turn(*FAULT, final="Raised upstream: none."), CFG)


def test_word_that_is_not_an_id_holds():
    assert rg.check(turn(*FAULT, final="Raised upstream: decade, facade"), CFG)
    assert rg.check(turn(*FAULT, final="Raised upstream: abcdefab"), CFG)  # no digit


def test_no_fault_no_line_passes():
    assert rg.check(turn(call("a", "mcp__svc__open"), result("a", "ok", error=False), final="Done."), CFG) is None


def test_session_own_mistake_is_ignored():
    mid = [call("a", "mcp__svc__note"), result("a", "note has no argument item. This tool's input schema was not in your prompt")]
    assert rg.check(turn(*mid, final="Done."), CFG) is None


def test_unwatched_tool_and_ordinary_bash_do_not_count():
    mid = [call("a", "Edit"), result("a", "no match"), call("b", "Bash", command="pytest -q"), result("b", "usage: x")]
    assert rg.check(turn(*mid, final="Done."), CFG) is None


def test_watched_program_with_a_shape_counts_and_without_does_not():
    mid = [call("a", "Bash", command="cd /x && toolA frob"), result("a", "usage: toolA frob")]
    assert rg.check(turn(*mid, final="Done."), CFG)
    quiet = [call("a", "Bash", command="toolA frob"), result("a", "1 finding")]
    assert rg.check(turn(*quiet, final="Done."), CFG) is None


def test_module_form_and_wrappers():
    mid = [call("a", "Bash", command="VAR=1 python3 -P -m tool_a.sub --x"), result("a", "Traceback ...")]
    assert rg.check(turn(*mid, final="Done."), CFG)
    other = [call("a", "Bash", command="python3 -m other"), result("a", "Traceback ...")]
    assert rg.check(turn(*other, final="Done."), CFG) is None


def test_a_success_that_prints_a_traceback_is_not_seen():
    mid = [call("a", "Bash", command="toolA x"), result("a", "Traceback ...", error=False)]
    assert rg.check(turn(*mid, final="Done."), CFG) is None


def test_only_the_current_turn_counts():
    recs = [user("first"), *FAULT, says("ok"), user("second"), says("fine")]
    assert rg.check(recs, CFG) is None


def test_no_config_watches_nothing():
    assert rg.check(turn(*FAULT, final="x"), rg.Config({})) is None


def run(tmp_path, monkeypatch, records, cfg=None, active=False, config=True):
    t = tmp_path / "t.jsonl"
    t.write_text("\n".join(json.dumps(r) for r in records))
    c = tmp_path / "c.json"
    c.write_text(json.dumps(cfg or {"heading": "Raised upstream", "tool_prefixes": ["mcp__svc__"]}))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"transcript_path": str(t), "stop_hook_active": active})))
    return rg.main(["--config", str(c)] if config else ["--config", str(tmp_path / "none.json")])


def test_main_prints_feedback_and_exits_zero(tmp_path, monkeypatch, capsys):
    assert run(tmp_path, monkeypatch, turn(*FAULT, final="Done.")) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["hookEventName"] == "Stop"
    assert "Raised upstream" in out["hookSpecificOutput"]["additionalContext"]


def test_main_second_stop_missing_config_and_garbage_go_through(tmp_path, monkeypatch, capsys):
    assert run(tmp_path, monkeypatch, turn(*FAULT, final="Done."), active=True) == 0
    assert run(tmp_path, monkeypatch, turn(*FAULT, final="Done."), config=False) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert rg.main([]) == 0
    assert capsys.readouterr().out == ""


SENTENCES = rg.Config({"heading": "Raised upstream", "tool_prefixes": ["mcp__svc__"], "openings": ["I raised"]})


def test_a_sentence_that_opens_as_configured_counts_like_the_line():
    for final in ("Done.\n\nI raised 5e186818 about the refusal.", "Done.\n\n**I raised** b3bbefd5.",
                  "Done.\n\nI raised nothing, because the refusal was right.", "Done.\n\nI raised no item, the typo was mine.",
                  "I raised the limit to 30 seconds.\n\nI raised 5e186818 about the refusal.",
                  "Done.\n\nRaised upstream: none, my own typo"):
        assert rg.check(turn(*FAULT, final=final), SENTENCES) is None, final


def test_a_sentence_that_names_nothing_holds():
    for final in ("Done.", "Done.\n\nI raised nothing.", "Done.\n\nI raised the limit to 30 seconds.",
                  "Done. Later I raised 5e186818 about the refusal."):
        why = rg.check(turn(*FAULT, final=final), SENTENCES)
        assert why and "'I raised <item id> about it'" in why and "'I raised nothing, because <the reason>'" in why, final


def test_no_opening_is_read_unless_it_is_configured():
    why = rg.check(turn(*FAULT, final="Done.\n\nI raised 5e186818 about the refusal."), CFG)
    assert why and "I raised" not in why


def test_only_the_last_turn_of_the_file_counts_and_a_half_written_line_hides_nothing(tmp_path, monkeypatch, capsys):
    earlier = [user("first"), *FAULT, says("Done.")]

    def answer(records, tail=""):
        cfg, t = tmp_path / "c.json", tmp_path / "t.jsonl"
        cfg.write_text(json.dumps({"tool_prefixes": ["mcp__svc__"]}))
        t.write_text("".join(json.dumps(r) + "\n" for r in records) + tail)
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"transcript_path": str(t)})))
        assert rg.main(["--config", str(cfg)]) == 0
        return capsys.readouterr().out
    assert answer([*earlier, *turn(final="All done.")]) == ""
    assert "mcp__svc__open" in answer([*earlier, *turn(*FAULT, final="All done.")])
    assert "mcp__svc__open" in answer([*earlier, *turn(*FAULT, final="All done.")], tail='{"type": "assis')


def test_a_final_text_that_is_not_in_the_file_yet_is_read_from_the_event(tmp_path, monkeypatch, capsys):
    cfg, t = tmp_path / "c.json", tmp_path / "t.jsonl"
    cfg.write_text(json.dumps({"tool_prefixes": ["mcp__svc__"]}))
    t.write_text("".join(json.dumps(r) + "\n" for r in [user(), says("Raised upstream: none, an early note."), *FAULT]))

    def answer(said):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"transcript_path": str(t), "last_assistant_message": said})))
        assert rg.main(["--config", str(cfg)]) == 0
        return capsys.readouterr().out
    assert "mcp__svc__open" in answer("All done.")
    assert answer("All done.\n\nRaised upstream: 5e186818") == ""


# --- asked of the record: the act counts, and no line does ------------------------------------------------

def asking(tmp_path, *texts, code=0, raw=None):
    """A config whose command writes down its arguments and answers with these texts."""
    script = tmp_path / "recorded.py"
    out = raw if raw is not None else "".join(json.dumps(t) + "\n" for t in texts)
    script.write_text(f"import sys\nopen({str(tmp_path / 'args')!r}, 'w').write(' '.join(sys.argv[1:]))\n"
                      f"sys.stdout.write({out!r})\nsys.exit({code})\n")
    return rg.Config({"heading": "Raised upstream", "tool_prefixes": ["mcp__svc__"], "programs": ["toolA"],
                      "bash_shapes": ["usage:"], "raised_command": [sys.executable, str(script)]})


def timed(*middle, final="Done."):
    records = turn(*middle, final=final)
    records[0]["timestamp"] = "2026-03-09T13:00:00Z"
    return records


def test_a_recorded_report_of_the_fault_passes_without_a_line(tmp_path):
    cfg = asking(tmp_path, "Something else.", "The tool open failed on an item that exists.")
    assert rg.check(timed(*FAULT), cfg, "s-1") is None
    assert (tmp_path / "args").read_text() == "s-1 2026-03-09T13:00:00Z"


def test_a_fault_nobody_recorded_is_held_whatever_the_message_claims(tmp_path):
    for final in ("Done.", "Raised upstream: 5e186818", "Raised upstream: none, my own typo"):
        why = rg.check(timed(*FAULT, final=final), asking(tmp_path), "s-1")
        assert why and "`open`" in why and "refused: no such item" in why, final


def test_near_misses_of_a_report_are_held(tmp_path):
    for text in ("The build failed on two pages.",                     # a fault, of something else
                 "I will open the page after lunch.",                  # the word, and no fault
                 "The reopen button failed.", "`open-door` failed.",   # the word only inside another
                 "The page did not open, it failed.",                  # an everyday word, not written as a tool
                 "I tried `open`. It took a while. The build failed."):    # the fault two sentences on
        assert rg.check(timed(*FAULT), asking(tmp_path, text), "s-1"), text


def test_each_failed_tool_needs_its_report(tmp_path):
    both = [*FAULT, call("b", "Bash", command="toolA frob"), result("b", "usage: toolA frob")]
    why = rg.check(timed(*both), asking(tmp_path, "`open` refused a good id"), "s-1")
    assert "`toolA`" in why and "`open`" not in why
    assert rg.check(timed(*both), asking(tmp_path, "`open` refused a good id, and the tool toolA has a wrong usage text"), "s-1") is None


def test_with_no_answer_the_line_is_asked_for_as_before(tmp_path):
    good, bad = "Raised upstream: 5e186818", "Done."
    for cfg in (asking(tmp_path, "open failed", code=1), asking(tmp_path, raw="not json\n"),
                asking(tmp_path, raw='{"a": 1}\n'),
                rg.Config({"heading": "Raised upstream", "tool_prefixes": ["mcp__svc__"], "raised_command": ["/no/such"]})):
        assert rg.check(timed(*FAULT, final=good), cfg, "s-1") is None
        assert "line" in rg.check(timed(*FAULT, final=bad), cfg, "s-1")
    # no session, or a turn whose beginning has no time: the command is not asked
    assert "line" in rg.check(timed(*FAULT), asking(tmp_path, "open failed"), "")
    assert "line" in rg.check(turn(*FAULT, final="Done."), asking(tmp_path, "open failed"), "s-1")


def test_a_slow_command_gives_no_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(rg, "COMMAND_TIMEOUT_S", 0.2)
    slow = rg.Config({"tool_prefixes": ["mcp__svc__"], "raised_command": [sys.executable, "-c", "import time; time.sleep(20)"]})
    assert rg.recorded(slow, "s-1", "2026-03-09T13:00:00Z") is None


def test_a_turn_without_a_fault_never_asks(tmp_path):
    assert rg.check(timed(call("a", "mcp__svc__open"), result("a", "ok", error=False)), asking(tmp_path), "s-1") is None
    assert not (tmp_path / "args").exists()


def test_the_event_gives_the_session(tmp_path, monkeypatch, capsys):
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in timed(*FAULT)))
    monkeypatch.setattr(rg, "load", lambda p=None: asking(tmp_path))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"transcript_path": str(path), "session_id": "s-7"})))
    assert rg.main([]) == 0
    assert "nothing you recorded" in capsys.readouterr().out and (tmp_path / "args").read_text().startswith("s-7 ")


def test_an_everyday_word_is_no_name_of_a_tool():
    said = "The release of #4871 failed in its gate, so I look again later. When it is done I send a note."
    for name in ("done", "note", "later", "release"):
        assert not rg.reports(said, name, CFG), name
        for real in (f"`{name}` refused a good id.", f"mcp__svc__{name} failed twice.", f"The tool {name} timed out.",
                     f"I called `{name}(item)` once. It broke on a good id."):
            assert rg.reports(real, name, CFG), real
    assert not rg.reports("The margin of the page is wrong.", "margin", CFG)
    assert rg.reports("ship_queue timed out.", "ship_queue", CFG) and rg.reports("claude-ops failed.", "claude-ops", CFG)
    assert rg.reports("mcp__svc__ship_queue timed out.", "ship_queue", CFG)
    assert not rg.reports("my_ship_queue2 failed.", "ship_queue", CFG)
    # the number of a pull request says nothing about a call, and a command written with its arguments does
    assert not rg.reports("It told me that claude-ops #563 merged, which is wrong.", "claude-ops", CFG)
    assert rg.reports("`margin link README.md` failed twice.", "margin", CFG)


# --- how often the failed tool was called -----------------------------------------------------------------

def many(ok, failed, name="mcp__svc__open", tag="", text="refused", **inp):
    """`ok` calls that worked and `failed` calls that did not, of one tool."""
    out = []
    for n in range(ok + failed):
        key, bad = f"{tag}{name}{n}", n >= ok
        out += [call(key, name, **inp), result(key, text if bad else "ok", error=bad)]
    return out


def both_texts(tmp_path, middle):
    """The text that asks for a line and the one that asks the record, for the same turn."""
    return (rg.check(timed(*middle), CFG),
            rg.check(timed(*middle), asking(tmp_path), "s-1"))


@pytest.mark.parametrize("ok, failed, line", [(0, 1, "open: 1 call, 1 failed since the last user record"),
                                              (19, 1, "open: 20 calls, 1 failed since the last user record"),
                                              (0, 20, "open: 20 calls, 20 failed since the last user record")])
def test_a_held_turn_says_how_often_the_tool_was_called(tmp_path, ok, failed, line):
    for why in both_texts(tmp_path, many(ok, failed)):
        assert f"\n{line}\n" in why, why


def test_two_failed_tools_and_two_servers_stay_apart(tmp_path):
    mid = [*many(2, 1), *many(0, 1, "Bash", command="toolA frob", text="usage: toolA")]
    for why in both_texts(tmp_path, mid):
        assert ("\nopen: 3 calls, 1 failed since the last user record\n"
                "toolA: 1 call, 1 failed since the last user record\n") in why, why
    for why in both_texts(tmp_path, [*many(2, 1), *many(0, 1, "mcp__svc__two__open")]):
        assert ("\nopen: 3 calls, 1 failed since the last user record\n"
                "open: 1 call, 1 failed since the last user record\n") in why, why


def test_the_record_text_counts_only_the_tools_still_unreported(tmp_path):
    mid = [*many(2, 1), *many(0, 1, "Bash", command="toolA frob", text="usage: toolA")]
    why = rg.check(timed(*mid), asking(tmp_path, "`open` refused a good id"), "s-1")
    assert "toolA: 1 call, 1 failed since the last user record" in why and "open:" not in why


def test_an_ignored_failure_and_one_without_a_shape_are_calls_and_no_faults():
    ignored = [call("i", "mcp__svc__open"), result("i", "schema was not in your prompt")]
    why = rg.check(turn(*ignored, *many(0, 1), final="Done."), CFG)
    assert "\nopen: 2 calls, 1 failed since the last user record\n" in why
    mid = [*many(0, 1, "Bash", command="toolA frob", text="1 finding"),
           *many(0, 1, "Bash", tag="u", command="toolA frob", text="usage: toolA")]
    assert "\ntoolA: 2 calls, 1 failed since the last user record\n" in rg.check(turn(*mid, final="Done."), CFG)


def test_a_piped_failure_is_a_call_that_did_not_fail():
    piped = [call("p", "Bash", command="toolA frob | tail -1"), result("p", "usage: toolA frob", error=False)]
    mid = [*piped, *many(0, 1, "Bash", command="toolA frob", text="usage: toolA")]
    assert "\ntoolA: 2 calls, 1 failed since the last user record\n" in rg.check(turn(*mid, final="Done."), CFG)


def test_only_calls_of_this_turn_with_a_result_count_and_each_once():
    once = many(0, 1)
    mid = [*once, once[1], call("interrupted", "mcp__svc__open")]
    records = [user("first"), *many(5, 0, tag="old"), *turn(*mid, final="Done.")]
    assert "\nopen: 1 call, 1 failed since the last user record\n" in rg.check(records, CFG)


def test_the_same_turns_are_held_as_before():
    unreadable = [call("h", "Bash", command="toolA 'x"), result("h", "ok", error=False)]
    held = (FAULT, [*unreadable, *FAULT],  # a command that cannot be parsed must not let a fault go
            [*many(3, 0), *FAULT], many(0, 1, "Bash", command="toolA x", text="usage: x"))
    passed = (many(3, 0), many(0, 1, "Bash", command="toolA x", text="1 finding"),
              many(0, 1, text="Blocked: sleep"), many(0, 1, "Edit"), [call("x", "mcp__svc__open")])
    for mid in held:
        assert rg.check(turn(*mid, final="Done."), CFG), mid
    for mid in passed:
        assert rg.check(turn(*mid, final="Done."), CFG) is None, mid


def test_the_count_begins_at_a_user_record_written_in_the_middle_of_a_turn(tmp_path):
    meta = {**user("a reminder"), "isMeta": True, "timestamp": "2026-03-09T13:05:00Z"}
    for why in both_texts(tmp_path, [*many(4, 0, tag="before"), meta, *many(1, 1)]):
        assert "\nopen: 2 calls, 1 failed since the last user record\n" in why, why


def test_a_turn_that_passes_parses_only_its_failed_calls(tmp_path, monkeypatch):
    parsed, real = [], rg.commandline.simple_commands
    monkeypatch.setattr(rg.commandline, "simple_commands", lambda c: parsed.append(c) or real(c))
    mid = many(5, 1, "Bash", command="toolA frob", text="usage: toolA")
    assert rg.check(timed(*mid, final="Raised upstream: 5e186818"), CFG) is None
    assert rg.check(timed(*mid), asking(tmp_path, "The tool toolA failed."), "s-1") is None
    assert parsed == ["toolA frob"] * 2


@pytest.mark.parametrize("command, line", [("toolA 'x", None),        # a quote without an end
                                           ("toolA breaks", None),    # the parser itself fails on it
                                           ("toolA grep __heredoc_9__", "toolA: 2 calls, 1 failed since")])
def test_a_command_that_cannot_be_parsed_takes_only_its_own_number(monkeypatch, command, line):
    real = rg.commandline.simple_commands
    monkeypatch.setattr(rg.commandline, "simple_commands", lambda c: 1 / 0 if "breaks" in c else real(c))
    mid = [call("h", "Bash", command=command), result("h", "ok", error=False), *many(2, 1),
           *many(0, 1, "Bash", command="python3 -m tool_a x", text="usage: x"),
           *many(0, 1, "Bash", tag="u", command="toolA frob", text="usage: toolA")]
    why = rg.check(turn(*mid, final="Done."), CFG)
    assert "\nopen: 3 calls, 1 failed since" in why and "\ntool_a: 1 call, 1 failed since" in why, why
    assert f"\n{line}" in why if line else "toolA:" not in why, why
