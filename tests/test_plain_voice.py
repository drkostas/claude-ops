"""The plain-voice hook: GitHub text with a paragraph broken across lines is joined before it is sent,
word for word in the command or the MCP call, or refused naming the saved text when that cannot be
done exactly; text that carries a phrase on the configured list is refused."""
import io
import json
import os
import shlex

import pytest

from claude_ops.hooks import plain_voice as pv

WRAPPED = "Title line\n\nThe first sentence is long enough that it was wrapped\nonto a second line here.\n"


@pytest.fixture(autouse=True)
def saved_here(tmp_path, monkeypatch):
    monkeypatch.setattr(pv, "SAVED", str(tmp_path / "saved"))


def bash(command, cwd):
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


JOINED = "Title line\n\nThe first sentence is long enough that it was wrapped onto a second line here.\n"


def joined(command, cwd, cfg=None):
    """(the changed command, the files it now sends) for a call the hook joins; it is refused by none."""
    why, new, note = pv.review(bash(command, cwd), cfg or pv.Config())
    assert why is None and new is not None and "joined before it was sent" in note, (command, why)
    assert not any(pv.markdown.is_wrapped(t) for _w, t in pv.texts_of(bash(new["command"], cwd)))
    return new["command"], [w for w in shlex.split(new["command"].split("\n")[0]) if pv.SAVED in w]


def test_a_wrapped_body_file_is_sent_joined_from_a_saved_file_and_the_callers_file_is_left_alone(tmp_path):
    body = tmp_path / "body.md"
    body.write_text(WRAPPED)
    command, files = joined(f"gh pr create --title T --body-file {body}", tmp_path)
    assert command.startswith("gh pr create --title T --body-file ") and str(body) not in command
    assert open(files[0]).read() == JOINED and body.read_text() == WRAPPED


def test_wrapped_text_in_every_way_gh_takes_a_body_is_joined_word_for_word(tmp_path):
    cases = {
        f"gh pr create --title 'A [draft] title?' --body {shlex.quote(WRAPPED)}":
            "gh pr create --title 'A [draft] title?' --body-file ",
        f"gh pr edit 4 -b {shlex.quote(WRAPPED)}": "gh pr edit 4 --body-file ",
        f"gh release create v1 --notes={shlex.quote(WRAPPED)}": "gh release create v1 --notes-file=",
        f"gh issue comment 3 --body-file - <<'EOF'\n{WRAPPED}EOF": "gh issue comment 3 --body-file ",
        f"gh api repos/someone/demo/issues/3/comments -f body={shlex.quote(WRAPPED)}":
            "gh api repos/someone/demo/issues/3/comments -F body=@",
    }
    for command, start in cases.items():
        new, files = joined(command, tmp_path)
        assert new.startswith(start), (command, new)
        saved = files[0].split("=@")[-1].split("=")[-1]
        assert open(saved).read() == JOINED, command


def test_code_lists_and_one_line_paragraphs_are_kept_as_they_are_when_the_rest_is_joined(tmp_path):
    text = ("Title\n\nA long paragraph that someone wrapped at seventy-two columns for\nno reason at all here.\n\n"
            "- an item\n- another item\n\n```\ncode line one\ncode line two\n```\n")
    _, files = joined(f"gh pr comment 1 --body {shlex.quote(text)}", tmp_path)
    assert open(files[0]).read() == ("Title\n\nA long paragraph that someone wrapped at seventy-two columns for "
                                     "no reason at all here.\n\n- an item\n- another item\n\n"
                                     "```\ncode line one\ncode line two\n```\n")


def test_a_joined_text_that_still_has_a_listed_phrase_is_refused(tmp_path):
    cfg = pv.Config([{"regex": r"\w: ", "why": "a colon in prose"}])
    text = "Done.\n\nThe check reads the long sentence that a person wrapped here and it says\nthis: a colon.\n"
    why, new, _ = pv.review(bash(f"gh pr comment 1 --body {shlex.quote(text)}", tmp_path), cfg)
    assert new is None and "a colon in prose" in why and "this: a colon." in why


def test_a_command_that_cannot_be_changed_exactly_is_refused_with_the_saved_text(tmp_path):
    for command in (f"cd {tmp_path} && gh pr comment 1 --body {shlex.quote(WRAPPED)}",
                    f"gh issue comment 3 --body-file - <<EOF\n{WRAPPED}EOF",
                    f"gh pr comment 1 --body {shlex.quote(WRAPPED)} | cat"):
        why, new, _ = pv.review(bash(command, tmp_path), pv.Config())
        assert new is None and "broken across lines" in why and "saved in " in why, command
        saved = why.split("saved in ")[1].split(";")[0]
        assert open(saved).read() == JOINED


def test_a_body_with_one_line_per_paragraph_and_a_commit_message_pass(tmp_path):
    flat = "Title line\n\nOne paragraph on one line.\n\n- an item\n- another\n\n```\ncode\nmore code\n```\n"
    assert pv.check(bash(f"gh pr create --title T --body {shlex.quote(flat)}", tmp_path), pv.Config()) is None
    assert pv.check(bash(f"git commit -m {shlex.quote(WRAPPED)}", tmp_path), pv.Config()) is None


def test_a_github_mcp_call_that_writes_is_joined_and_a_read_is_left_alone():
    write = {"tool_name": "mcp__github__add_issue_comment", "tool_input": {"owner": "a", "repo": "b", "body": WRAPPED}}
    read = {"tool_name": "mcp__github__get_file_contents", "tool_input": {"owner": "a", "repo": "b", "path": WRAPPED}}
    why, new, _ = pv.review(write, pv.Config())
    assert why is None and new == {"owner": "a", "repo": "b", "body": JOINED}
    assert pv.review(read, pv.Config()) == (None, None, "")


def test_a_listed_phrase_in_the_prose_is_refused_and_code_urls_and_allowed_text_are_not(tmp_path):
    cfg = pv.Config([{"regex": "—", "why": "an em-dash"}, {"regex": r"\w: ", "why": "a colon in prose"}],
                    [r"\b\d{1,2}:\d{2}\b"])
    say = lambda text: pv.check(bash(f"gh pr comment 1 --body {shlex.quote(text)}", tmp_path), cfg)  # noqa: E731
    assert "an em-dash" in say("One thing — another.")
    assert "a colon in prose" in say("Checked: the suite passed.")
    assert say("It ran at 13:58 and passed.") is None
    assert say("See `a: b` and https://example.org/x: y and [a](https://example.org/a:b).") is None
    assert say("```\nkey: value\n```") is None
    assert say("| a: b | c |") is None


def test_a_gh_api_json_input_is_judged_by_its_title_and_body_only(tmp_path):
    cfg = pv.Config([{"regex": r"\w: ", "why": "a colon in prose"}])
    say = lambda command: pv.check(bash(command, tmp_path), cfg)  # noqa: E731
    pr = {"title": "One plain title", "head": "a-branch", "base": "main", "body": "One paragraph.\n\nAnd a second."}
    f = tmp_path / "pr.json"
    f.write_text(json.dumps(pr))                  # json.dumps writes '"title": "One plain title"'
    assert '"title": ' in f.read_text()
    assert say(f"gh api repos/someone/demo/pulls --input {f}") is None
    f.write_text(json.dumps({**pr, "body": "The fix: it works."}))
    assert "a colon in prose" in say(f"gh api repos/someone/demo/pulls --input {f}")
    f.write_text(json.dumps({**pr, "title": "Note: a title"}))
    assert "a colon in prose" in say(f"gh api repos/someone/demo/pulls --input {f}")
    heredoc = "gh api repos/someone/demo/pulls --input - <<'EOF'\n{}\nEOF"
    assert say(heredoc.format(json.dumps(pr))) is None
    assert "a colon in prose" in say(heredoc.format(json.dumps({**pr, "body": "Why: this."})))
    notes = tmp_path / "notes.txt"
    notes.write_text("Checked: the suite passed.\n")
    assert "a colon in prose" in say(f"gh api repos/someone/demo/issues/3/comments --input {notes}")
    assert pv.shown(json.dumps(pr)) == [pr["title"], pr["body"]] and pv.shown("[1, 2]") == ["[1, 2]"]
    release = tmp_path / "release.json"
    release.write_text(json.dumps({"tag_name": "v1.0", "name": "Note: x", "body": "The first release."}))
    assert "a colon in prose" in say(f"gh api repos/someone/demo/releases --input {release}")
    release.write_text(json.dumps({"tag_name": "v1.0", "name": "Version one", "body": "The first release."}))
    assert say(f"gh api repos/someone/demo/releases --input {release}") is None
    assert "a colon in prose" in say("gh api -X PATCH repos/someone/demo --input - <<'EOF'\n"
                                     + json.dumps({"description": "Tools: many"}) + "\nEOF")


def test_the_patterns_come_from_the_file(tmp_path, monkeypatch):
    f = tmp_path / "plain.json"
    f.write_text(json.dumps({"patterns": [{"regex": "—", "why": "an em-dash"}], "allow": ["x"]}))
    cfg = pv.load(["--config", str(f)])
    assert [p.pattern for p, _ in cfg.patterns] == ["—"] and [a.pattern for a in cfg.allow] == ["x"]
    monkeypatch.setenv("CLAUDE_OPS_PLAIN_VOICE_CONFIG", str(tmp_path / "missing.json"))
    assert pv.load([]).patterns == []


def test_main_joins_refuses_with_exit_2_and_fails_open(tmp_path, monkeypatch, capsys):
    payload = bash(f"gh pr create --title T --body {shlex.quote(WRAPPED)}", tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert pv.main(["--config", os.devnull]) == 0
    spec = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert spec["updatedInput"]["command"].startswith("gh pr create --title T --body-file ")
    assert "permissionDecision" not in spec and "joined before it was sent" in spec["additionalContext"]
    cfg = tmp_path / "plain.json"
    cfg.write_text(json.dumps({"patterns": [{"regex": "—", "why": "an em-dash"}]}))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("gh pr comment 1 --body 'One — two.'", tmp_path))))
    assert pv.main(["--config", str(cfg)]) == 2 and "an em-dash" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert pv.main([]) == 0


def test_a_file_is_checked_with_file_and_an_unreadable_one_is_refused(tmp_path, capsys):
    cfg = tmp_path / "plain.json"
    cfg.write_text(json.dumps({"patterns": [{"regex": "—", "why": "an em-dash"}]}))
    good, bad = tmp_path / "good.md", tmp_path / "bad.md"
    good.write_text("Title\n\nOne paragraph on one line.\n")
    bad.write_text("Title\n\nOne thing — another.\n")
    assert pv.main(["--config", str(cfg), "--file", str(good)]) == 0
    assert pv.main(["--config", str(cfg), "--file", str(bad)]) == 2 and "an em-dash" in capsys.readouterr().err
    assert pv.main(["--file", str(tmp_path / "missing.md")]) == 2 and "could not be read" in capsys.readouterr().err
    assert pv.check_text(WRAPPED, pv.Config(), "the body").startswith("the body has a paragraph broken")


def test_one_refusal_names_every_line_that_holds_a_phrase(tmp_path):
    cfg = pv.Config([{"regex": r"\w: ", "why": "a colon in prose"}, {"regex": "—", "why": "an em-dash"}])
    text = "The fix: it works.\n\nA good line.\n\nThe cause: a typo.\n\nOne — two.\n"
    want = ("has a colon in prose, in 'The fix: it works.' and 'The cause: a typo.', and an em-dash, in 'One — two.'. "
            "Rewrite each of these sentences and send it again")
    assert pv.check_text(text, cfg) == "the text " + want
    # the title and the body of one call are both named
    why = pv.check(bash("gh pr create --title 'Repair: it' --body 'The fix: it works.'", tmp_path), cfg)
    assert "'Repair: it'" in why and "'The fix: it works.'" in why and why.count("send it again") == 1


def test_a_phrase_in_a_file_the_command_names_says_the_file_is_read_before_the_command_runs(tmp_path):
    cfg = pv.Config([{"regex": r"\w: ", "why": "a colon in prose"}])
    (tmp_path / "body.md").write_text("The fix: it works.\n")
    say = lambda command: pv.check(bash(command, tmp_path), cfg)  # noqa: E731
    for command in ("gh pr create --title T --body-file body.md", "gh release create v1 --notes-file=body.md",
                    "gh api repos/someone/demo/issues/3/comments -F body=@body.md"):
        why = say(command)
        assert "a colon in prose" in why and "'The fix: it works.'" in why, command
        assert ("Rewrite that sentence. That text was read from body.md as it is now, before the command runs. "
                "Change body.md in a call of its own, then send the command again") in why, command
    # the edit and the send in one call: the hook reads the file before the edit, and says so
    for edit in ("sed -i '' 's/fix: it/fix, it/' body.md", "python3 fix.py > body.md"):
        why = say(f"{edit} && gh pr create --title T --body-file body.md")
        assert "This command also writes body.md, but the check reads body.md as it is now" in why, edit
    # text in the command, or a file the line writes whole before the call, is not read from a file
    assert say("gh pr create --title T --body 'The fix: it works.'").endswith("Rewrite that sentence and send it again")
    why = say("cat > body.md <<'EOF'\nThe fix: still.\nEOF\ngh pr create --title T --body-file body.md")
    assert "'The fix: still.'" in why and "read from" not in why


def test_file_mode_refuses_when_no_phrase_list_can_be_read(tmp_path, monkeypatch, capsys):
    good = tmp_path / "good.md"
    good.write_text("Title\n\nOne paragraph on one line.\n")
    missing = tmp_path / "missing.json"
    monkeypatch.setenv("CLAUDE_OPS_PLAIN_VOICE_CONFIG", str(missing))
    assert pv.main(["--file", str(good)]) == 2
    err = capsys.readouterr().err
    assert "no phrase list could be read" in err and str(missing) in err
    broken = tmp_path / "broken.json"
    for text in ("not json", "[1, 2]"):
        broken.write_text(text)
        assert pv.main(["--config", str(broken), "--file", str(good)]) == 2 and str(broken) in capsys.readouterr().err
    # the hook itself still lets a call through without a list
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("gh pr comment 1 --body 'One: two.'", tmp_path))))
    assert pv.main([]) == 0


def test_a_body_of_one_line_paragraphs_after_a_short_line_is_sent_as_written(tmp_path):
    # Joining here would merge a correct line into the paragraph after it and send that to GitHub.
    dated = "2026-01-02 (a note on the second step, after the first one and before the third)."
    long_line = "The pass builds one message " + "and leaves the rest unbuilt " * 20 + "until they are sent."
    body = tmp_path / "body.md"
    body.write_text(f"**Entry 12. A pass builds only what it sends.**\n{dated}\n{long_line}\n{long_line}\n")
    why, new, note = pv.review(bash(f"gh pr create --title T --body-file {body}", tmp_path), pv.Config())
    assert why is None and new is None and note == ""


COLON = {"regex": r"[A-Za-z)\"']: ", "why": "a colon in prose"}


def quoting(**extra):
    return pv.Config([{**COLON, "quoted_ok": 80}], **extra)


@pytest.mark.parametrize("text", [
    'The build stopped with "OutOfMemoryError: Metaspace" again.',
    'The button reads "Source: example" on that page.',
    'It printed “result: 2 green, 1 red” and ended.',
    'Both "error: one" and "warning: two" came from the compiler.',
])
def test_a_colon_in_a_short_quotation_is_copied_text(text):
    assert pv.phrase_hits(text, quoting()) == []
    assert pv.phrase_hits(text, pv.Config([COLON])) != []


@pytest.mark.parametrize("text", [
    'The problem was mine: the engine never had it.',
    'He wrote "The problem was mine: the engine never had it."',
    'It said "' + "a long copied line " * 5 + 'and then: more" at the end.',
    'The cause "is known" but the fix: not yet, so "wait".',
    'A 5" pipe and one note: it is a 6" one.',
    'The label "Name": it is wrong.',
    'One "error: x" line, and our own point: it matters.',
])
def test_a_colon_in_our_own_prose_is_still_refused(text):
    assert pv.phrase_hits(text, quoting()) != []


def test_a_pattern_without_quoted_ok_reads_inside_quotations():
    cfg = pv.Config([{**COLON, "quoted_ok": 80}, {"regex": "—", "why": "an em-dash"}])
    assert pv.phrase_hits('It printed "a — b" once.', cfg) != []


def test_what_is_let_through_is_logged_only_when_the_call_goes_on(tmp_path, monkeypatch, capsys):
    log = tmp_path / "quoted.jsonl"
    conf = tmp_path / "plain.json"
    conf.write_text(json.dumps({"patterns": [{**COLON, "quoted_ok": 80}], "quoted_log": str(log)}))

    def run(body):
        call = bash(f"gh pr create --title T --body {shlex.quote(body)}", tmp_path)
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call)))
        return pv.main(["--config", str(conf)])

    assert run('It said "error: x" once.\n\nMy own point: refused.') == 2
    assert not log.exists()
    assert run('It said "error: x" once.') == 0
    assert [json.loads(line)["span"] for line in log.read_text().splitlines()] == ['"error: x"']
