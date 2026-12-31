"""The clock-ahead hook: a time of day written a few minutes ahead of the clock is refused in the text a
configured tool or command carries, and a time still to come, a time on another day or in another zone,
code, quotes and everything outside the window go through."""
import datetime as dt
import io
import json

import pytest

from claude_ops import cli
from claude_ops.hooks import chain
from claude_ops.hooks import clock_ahead as ca

NOW = dt.datetime(2026, 3, 9, 13, 17, 30)
CONFIG = {"tools": {"mcp__notes__add": ["text", "subject"]},
          "commands": [{"program": "notes.sh", "flags": ["--text", "--evidence"]}],
          "messages": True,
          "zones": ["UTC", "GMT", "Z", "EET"],
          "allow": [r"\bvalid_for \d{1,2}:\d{2}(?::\d{2})?\b"]}


def cfg(**more):
    return ca.Config({**CONFIG, **more})


def hits(text, now=NOW, **more):
    return [w for w, _m in ca.ahead(text, now, cfg(**more))]


def mcp(text, key="text", tool="mcp__notes__add"):
    return {"tool_name": tool, "tool_input": {key: text, "when": "13:40"}, "cwd": "/"}


def bash(command, cwd="/"):
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


@pytest.mark.parametrize("text, found", [
    ("The queue was empty (read at 13:22).", ["13:22"]),
    ("There were 22 restarts in the day before 13:20.", ["13:20"]),
    ("At 13:19:40 the list had it.", ["13:19:40"]),
    ("worked 13:00 to 13:25 on it", ["13:25"]),
    ("on 9 Mar 13:30 it ran", ["13:30"]),
    ("2026-03-09T13:30 then", ["13:30"]),
    # ⭐ a date AFTER the time, and it is today, so the time is still judged
    ("13:30 on 9 Mar it ran", ["13:30"]),
    ("13:30 on 2026-03-09 it ran", ["13:30"]),
    ("13:30, 9 Mar 2026", ["13:30"]),
    # ⛔ and a date in the NEXT sentence cannot reach back and exempt this one
    ("it ran at 13:30. On 10 Mar the batch runs.", ["13:30"]),
    ("it ran at 13:30; 10 Mar is the next one", ["13:30"]),
    # the nearer date decides, and here it is the one before the time
    ("on 9 Mar 13:30 ran, and 10 Mar is next", ["13:30"]),
    # ⛔ THE LIMIT, NAMED ON PURPOSE. A date has to sit beside the time, with only a comma, "on" or "of"
    # between them, on either side. A date further along the same sentence does not exempt it, because the
    # patterns before a time are anchored the same way and widening both is a decision about what the guard
    # stops refusing, not a repair of a pattern that looked one way
    ("the 13:30 raise on 10 Mar was the last", ["13:30"]),
    ("it stopped at 13:20. Then at 13:31 it ran", ["13:20", "13:31"]),
    # a forward word far back names who or what, not a deadline
    ("the run (pid 34662) was ended by its pid at 13:25", ["13:25"]),
    ("I ran the checks on the five branches by hand at 13:25", ["13:25"]),
    ("I ran it by accident at 13:25", ["13:25"]),
    ("it is the setting by default at 13:25", ["13:25"]),
    ("the job is found by name at 13:25", ["13:25"]),
    ("the build was stopped by the user, who read the log at 13:25", ["13:25"]),
    # a sentence-wide word after the time marks nothing before it, so "by" far back still decides
    ("the run was ended by its pid at 13:25, and tomorrow it runs again", ["13:25"]),
    # a log line that starts with its time and a colon, the commonest way to start one
    ("UPDATE 13:22: queued", ["13:22"]),
    ("- 13:22: shipped", ["13:22"]),
    ("it stopped at 13:22:\nthe rest", ["13:22"]),
    ("the last line, 13:22:", ["13:22"]),
    # the clock's own weekday (9 March 2026 is a Monday) names today, and a weekday further off names nothing
    ("on Monday at 13:30 it ran", ["13:30"]),
    ("the queue reads Mon 13:30", ["13:30"]),
    ("13:30 on Monday it ran", ["13:30"]),
    ("Friday was quiet. At 13:30 it ran", ["13:30"]),
    ("it ran at 13:30. Friday is next", ["13:30"]),
    ("the cat sat 13:30 there", ["13:30"]),
    ("the line 13:21:30 was written", ["13:21:30"]),
    ("UPDATE 13:21:30: queued", ["13:21:30"]),
])
def test_a_time_a_few_minutes_ahead_is_found(text, found):
    assert hits(text) == found


@pytest.mark.parametrize("text", [
    "At 13:18 the list had it.",                        # under a minute ahead
    "At 13:10 the list had it.",                        # behind the clock
    "The next try is after 13:49 or at a newer commit.",
    "between 13:20 and 13:30 it waits",
    "It waits until 13:25.",
    "If it is still red at 13:28, it stops.",
    "tomorrow the batch runs at 13:25",
    "the run was ended by its pid, and if it is still red at 13:25 it stops",
    "it waits at the earliest 13:25",
    "read it by 13:25",
    "read it by about 13:25",
    "from 13:20 to 13:30 it waits",
    "it is due 13:25",
    "A check is set for 13:30.",
    "at 13:22Z, 13:22 UTC, 13:22 EET, 13:22 -03 and 13:22+02:00",
    "2026-03-09T13:22:00+02:00 then",
    "modified: 2026-03-09T13:22:00.000Z",
    "UPDATE 9 Mar 13:22 (+02), it ran",
    "on 10 Mar 13:30 it runs",
    "Mar 8, 13:30 was the last",
    "2026-03-10T13:30 then",
    # ⭐ the same date, written AFTER the time, which the patterns used to look past
    "13:30 on 10 Mar it ran",
    "13:30 on 10 Mar 2026 it ran",
    "13:30, 10 Mar",
    "13:30 on 2026-03-10 it ran",
    "13:30, 2026-03-10",
    "13:30 on Mar 10 it ran",
    # the nearer date decides, and here the one before the time is another day
    "on 10 Mar 13:30 ran, and 9 Mar was the one before",
    # the name of another weekday is a date too
    "the queue reads Tue 13:30",
    "on Friday at 13:25 the batch runs",
    "Friday, 13:25 is the slot",
    "13:25 on Friday is the slot",
    "it ran Sun 13:25",
    'the log says "13:40 waiting for the lock"',
    "the line `13:40 waiting` reads",
    "    13:25 an indented log line",
    "```\n13:25 in a fenced block\n```",
    "it was written at 13:06, not 13:22",
    "rows carry valid_for 13:30:00 now",
    "a plan for 14:45, an hour on",                      # past the window
    "23:58 was the last line",
    "a version 1.13:20 or a path a/13:20 or 2:13:20",
    # a colon right after a time, with no space after it, is something else
    "17:58:99 and 1:23:4x and fe80::1:23:45",
    "13:22:99 is no time",
    "13:22:4x is no time",
    "13:22:x is no time",
    "an address fe80::13:22:45 or fe80:13:22::1",
    "after 13:22: it runs",
])
def test_what_is_left_alone(text):
    assert hits(text) == []


@pytest.mark.parametrize("text, found", [
    # the shapes of four real note headings and lines written ahead of the clock with a dot
    ("## State at 13.25 (9 Mar)", ["13.25"]),
    ("## Update 9 Mar 13.25", ["13.25"]),
    ("- **13.29 the fix is open** at its head", ["13.29"]),
    ("the run ended at 13.20.43 in success", ["13.20.43"]),
    ("UPDATE 13.22: queued", ["13.22"]),
    ("## 13.25 a heading", ["13.25"]),
    ("1. 13.25 the first step", ["13.25"]),
    ("2026-03-09 13.25 it ran", ["13.25"]),
    ("read at 13.25, then it stopped", ["13.25"]),
])
def test_a_dotted_time_where_a_time_is_expected_is_found(text, found):
    assert hits(text) == found


@pytest.mark.parametrize("text", [
    "the pace is 1.04 a day",
    "runway 13.25 h",
    "- 13.25 h of runway left",
    "it held at 13.25 GB",
    "it was at 13.25% and at 13.25 %",
    "Python 13.20 and version 13.20",
    "a version v13.20 and a release 13.20.1",
    "at 13.25.1 it was",
    "It waits until 13.25.",
    "the rate rose 13.25 points",
    "it is 13.25 in the morning",             # a dotted number in running text is not read
    "## Update 10 Mar 13.25",                 # another day
    "at 13.22 UTC it ran",
    "the log says `at 13.25 queued`",
    "a plan at 14.45, an hour on",            # past the window
])
def test_a_dotted_number_that_is_not_a_time_is_left_alone(text):
    assert hits(text) == []


def test_the_window_is_the_configuration():
    assert hits("read at 13:40") == []                      # 22.5 minutes ahead, past the default 15
    assert hits("read at 13:40", max_minutes=30) == ["13:40"]
    assert hits("read at 13:19", min_minutes=5) == []
    assert hits("a plan for 14:45", max_minutes=90) == ["14:45"]


def test_just_after_midnight_the_evening_is_behind():
    late = dt.datetime(2026, 3, 9, 0, 5)
    assert hits("the last line was at 23:58", now=late) == []
    assert hits("the first line was at 00:09", now=late) == ["00:09"]


def test_forward_words_and_zones_come_from_the_configuration():
    assert hits("a check at 13:25", forward_words=["a check at"]) == []
    assert hits("read it until 13:25", forward_words=["after"]) == ["13:25"]
    assert hits("13:25 EET", zones=["UTC"]) == ["13:25"]
    assert hits("if it is still red at 13:25", sentence_words=[]) == ["13:25"]
    assert hits("a plan, soon at 13:25", sentence_words=["soon"]) == []


def test_the_texts_of_a_tool_call():
    c = cfg()
    assert ca.texts(mcp("read at 13:22"), c) == ["read at 13:22"]
    assert ca.texts(mcp("x", tool="mcp__other__add"), c) == []
    assert ca.texts({"tool_name": "mcp__notes__add", "tool_input": {"text": True}}, c) == []
    assert ca.texts({"tool_name": "mcp__notes__add", "tool_input": {"subject": [{"q": "at 13:22", "n": 2}]}},
                    c) == ["at 13:22"]
    assert ca.texts(bash("~/bin/notes.sh add --text 'read at 13:22' --evidence=done --other 13:24"), c) == [
        "read at 13:22", "done"]
    assert ca.texts(bash("echo --text 13:22"), c) == []


def test_check_refuses_with_the_time_and_the_clock():
    c = cfg()
    why = ca.check(mcp("The queue was empty (read at 13:22)."), c, now=NOW)
    assert why.startswith("13:22 is 4 minutes ahead of the clock, which reads 13:17.")
    assert "\n" not in why
    assert ca.check(mcp("read at 13:22", key="when"), c, now=NOW) is None      # `when` is never read
    assert ca.check(mcp("read at 13:22", key="subject"), c, now=NOW) is not None
    assert ca.check(bash("notes.sh add --text 'at 13:21 and 13:22'"), c, now=NOW) == (
        "13:21 (4 minutes) and 13:22 (4 minutes) are ahead of the clock, which reads 13:17. Read the clock and "
        "write the time it gives, or put a word such as after or until before a time still to come.")
    both = mcp("read at 13:22, and at 13:22 again")
    both["tool_input"]["subject"] = "red at 13:21"
    why = ca.check(both, c, now=NOW)                                            # every text of one call, each time once
    assert "13:21 (" in why and why.count("13:22 (") == 1
    assert ca.check(mcp("read at 13:22"), cfg(remedy="Or write {now}."), now=NOW).endswith("still to come. Or write {now}.")
    assert ca.check(mcp("read at 13:22"), ca.Config(), now=NOW) is None        # no configuration, no check


def test_a_commit_message_and_a_pull_request_body(tmp_path):
    msg = tmp_path / "msg.txt"
    msg.write_text("Fix the reader\n\nThe queue was empty at 13:22.\n")
    c = cfg()
    assert ca.check(bash(f"git -C {tmp_path} commit -F {msg}", tmp_path), c, now=NOW) is not None
    assert ca.check(bash("gh pr create --title t --body 'empty at 13:22'", tmp_path), c, now=NOW) is not None
    assert ca.check(bash("gh pr create --title t --body 'empty at 13:22'", tmp_path), cfg(messages=False),
                    now=NOW) is None


def test_a_time_read_from_a_file_says_to_change_the_file_in_a_call_of_its_own(tmp_path):
    (tmp_path / "body.md").write_text("The queue was empty at 13:22.\n")
    (tmp_path / "msg.txt").write_text("Fix the reader\n\nThe queue was empty at 13:22.\n")
    c = cfg()
    why = ca.check(bash("gh pr create --title t --body-file body.md", tmp_path), c, now=NOW)
    assert why.startswith("13:22 is 4 minutes ahead of the clock, which reads 13:17.")
    assert why.endswith("before a time still to come. That text was read from body.md as it is now, before "
                        "the command runs. Change body.md in a call of its own, then send the command again.")
    assert "\n" not in why
    # the same line edits the file and then sends it, and the check still reads the file as it is now
    why = ca.check(bash("sed -i '' 's/13:22/13:10/' body.md && gh pr create --title t --body-file body.md",
                        tmp_path), c, now=NOW)
    assert why.endswith("This command also writes body.md, but the check reads body.md as it is now, before "
                        "the command runs. Write body.md in a call of its own, then send the command again.")
    assert ca.check(bash(f"git -C {tmp_path} commit -F msg.txt", tmp_path), c, now=NOW).endswith(
        "Change msg.txt in a call of its own, then send the command again.")
    # a text in the command itself, or one an earlier command on the line writes, names no file
    plain = ("Read the clock and write the time it gives, or put a word such as after or until "
             "before a time still to come.")
    assert ca.check(bash("gh pr create --title t --body 'empty at 13:22'", tmp_path), c, now=NOW).endswith(plain)
    assert ca.check(bash("printf 'empty at 13:22' > new.md && gh pr create --title t --body-file new.md",
                         tmp_path), c, now=NOW).endswith(plain)
    assert ca.texts(bash("gh pr create --title t --body-file body.md", tmp_path), c) == [
        "t", "The queue was empty at 13:22.\n"]


def test_what_a_write_adds_to_a_watched_file(tmp_path):
    notes = tmp_path / "memory"
    notes.mkdir()
    note = notes / "state.md"
    note.write_text("# State\n\nThe run ended at 13:22 on the day before.\n")
    c = cfg(files=[f"{notes}/*.md"])
    old_line = "The run ended at 13:22 on the day before."
    write = {"tool_name": "Write", "tool_input": {"file_path": str(note),
                                                  "content": f"# State\n\n{old_line}\n"}}
    assert ca.check(write, c, now=NOW) is None                    # a line the note holds is not judged again
    write["tool_input"]["content"] += "The queue was empty at 13:22.\n"
    assert ca.texts(write, c) == ["The queue was empty at 13:22."]
    assert ca.check(write, c, now=NOW).startswith("13:22 is 4 minutes ahead")
    edit = {"tool_name": "Edit", "tool_input": {"file_path": str(note), "old_string": old_line,
                                                "new_string": f"{old_line}\nRead at 13:21."}}
    assert ca.check(edit, c, now=NOW) is not None
    multi = {"tool_name": "MultiEdit", "tool_input": {"file_path": str(note), "edits": [
        {"old_string": "# State", "new_string": "# State, read at 13:12"},
        {"old_string": old_line, "new_string": "It waits until 13:25."}]}}
    assert ca.check(multi, c, now=NOW) is None
    multi["tool_input"]["edits"].append({"old_string": "x", "new_string": "seen at 13:24"})
    assert ca.check(multi, c, now=NOW) is not None
    elsewhere = {"tool_name": "Write", "tool_input": {"file_path": str(tmp_path / "other.md"),
                                                      "content": "seen at 13:22"}}
    assert ca.check(elsewhere, c, now=NOW) is None                # not a watched file
    assert ca.check(edit, cfg(), now=NOW) is None                 # no `files`, no file is read
    assert not ca.Config({"files": ["~/notes/*"]}).empty


def test_what_a_bash_line_writes_into_a_watched_file(tmp_path):
    notes = tmp_path / "memory"
    notes.mkdir()
    c = cfg(files=[f"{notes}/*"])
    here = f"cat >> {notes}/state.md <<'EOF'\nThe queue was empty at 13:22.\nEOF"
    assert ca.check(bash(here, tmp_path), c, now=NOW) is not None
    assert ca.check(bash(f"echo 'read at 13:22' >> {notes}/state.md", tmp_path), c, now=NOW) is not None
    assert ca.check(bash(f"cd {notes} && printf 'read at 13:22' > state.md", tmp_path), c, now=NOW) is not None
    assert ca.check(bash(f"echo 'read at 13:22' >> {tmp_path}/other.md", tmp_path), c, now=NOW) is None
    assert ca.check(bash(f"echo 'after 13:22 it runs' >> {notes}/state.md", tmp_path), c, now=NOW) is None
    # an edit in place writes its replacement
    (notes / "state.md").write_text("update 13:10\n")
    assert ca.check(bash(f"sed -i '' 's/update 13:10/update 13:22/' {notes}/state.md", tmp_path), c, now=NOW)
    assert ca.check(bash(f"cd {notes} && sed -i.bak -e 's/x/y/' -e 's/13:10/13:22/' state.md", tmp_path), c,
                    now=NOW)
    assert ca.check(bash(f"perl -0pi -e 's/update 13:10/update 13:22/' {notes}/state.md", tmp_path), c, now=NOW)
    assert ca.check(bash(f"perl -i -pe 's{{13:10}}{{13:22}}g' {notes}/*.md", tmp_path), c, now=NOW)
    assert ca.check(bash(f"sed -i '' 's/13:10/after 13:22/' {notes}/state.md", tmp_path), c, now=NOW) is None
    assert ca.check(bash(f"sed -i '' 's/13:22/13:10/' {notes}/state.md", tmp_path), c, now=NOW) is None
    assert ca.check(bash(f"sed -i '' 's/13:10/13:22/' {tmp_path}/other.md", tmp_path), c, now=NOW) is None
    assert ca.check(bash(f"sed 's/13:10/13:22/' {notes}/state.md", tmp_path), c, now=NOW) is None
    assert ca.check(bash(f"perl -pi -e 's/13:10/sprintf(\"13:%02d\", 22)/e' {notes}/state.md", tmp_path), c,
                    now=NOW) is None


def test_what_a_program_given_inline_code_may_write_into_a_watched_file(tmp_path):
    notes = tmp_path / "memory"
    notes.mkdir()
    (notes / "state.md").write_text("The run ended at 13:10.\n")
    c = cfg(files=[f"{notes}/*"])
    note = f"{notes}/state.md"
    py = f"python3 - <<'PY'\nopen('{note}', 'a').write('The queue was empty at 13:22.\\n')\nPY"
    assert ca.check(bash(py, tmp_path), c, now=NOW).startswith("13:22 is 4 minutes ahead")
    fstring = f"python3 - <<'PY'\nn = 3\nopen('{note}', 'a').write(f'read at 13:22, {{n}} left')\nPY"
    assert ca.check(bash(fstring, tmp_path), c, now=NOW) is not None
    inline = f"python3 -c \"open('{note}', 'a').write('seen at 13:22')\""
    assert ca.check(bash(inline, tmp_path), c, now=NOW) is not None
    node = f"node -e \"require('fs').appendFileSync('{note}', 'seen at 13:22')\""
    assert ca.check(bash(node, tmp_path), c, now=NOW) is not None
    # near misses: a file that is not watched, a time still to come, a line the note already holds,
    # code that names no file, and a program that is not given its code inline
    other = f"python3 - <<'PY'\nopen('{tmp_path}/other.md', 'a').write('seen at 13:22')\nPY"
    assert ca.check(bash(other, tmp_path), c, now=NOW) is None
    ahead = f"python3 - <<'PY'\nopen('{note}', 'a').write('it runs again after 13:22')\nPY"
    assert ca.check(bash(ahead, tmp_path), c, now=NOW) is None
    held = f"python3 - <<'PY'\nopen('{note}', 'w').write('The run ended at 13:10.')\nPY"
    assert ca.check(bash(held, tmp_path), c, now=NOW) is None
    nameless = "python3 - <<'PY'\nprint('seen at 13:22')\nPY"
    assert ca.check(bash(nameless, tmp_path), c, now=NOW) is None
    script = f"python3 tool.py {note} 'seen at 13:22'"
    assert ca.check(bash(script, tmp_path), c, now=NOW) is None


def test_a_note_line_that_starts_with_its_time_and_a_colon(tmp_path):
    notes = tmp_path / "memory"
    notes.mkdir()
    note = notes / "state.md"
    note.write_text("# State\n\nUPDATE 13:10: started.\n")
    c = cfg(files=[f"{notes}/*.md"])
    for line in ("UPDATE 13:22: queued", "- 13:22: shipped"):
        write = {"tool_name": "Write", "tool_input": {"file_path": str(note),
                                                      "content": f"# State\n\nUPDATE 13:10: started.\n{line}\n"}}
        assert ca.check(write, c, now=NOW).startswith("13:22 is 4 minutes ahead"), line
        edit = {"tool_name": "Edit", "tool_input": {"file_path": str(note), "old_string": "UPDATE 13:10: started.",
                                                    "new_string": f"UPDATE 13:10: started.\n{line}"}}
        assert ca.check(edit, c, now=NOW) is not None, line
        here = f"cat >> {note} <<'EOF'\n{line}\nEOF"
        assert ca.check(bash(here, tmp_path), c, now=NOW) is not None, line
    after = f"cat >> {note} <<'EOF'\nafter 13:22: it runs again\nEOF"
    assert ca.check(bash(after, tmp_path), c, now=NOW) is None


def _ahead_now(minutes):
    """A time of day `minutes` ahead of the real clock, or a skip when that crosses midnight."""
    now = dt.datetime.now()
    t = now + dt.timedelta(minutes=minutes)
    if t.date() != now.date():
        pytest.skip("the clock is too close to midnight")
    return t.strftime("%H:%M")


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "clock-ahead.json"
    path.write_text(json.dumps(CONFIG))
    return path


def test_main_reads_the_config_and_says_blocked(config, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(mcp(f"read at {_ahead_now(5)}"))))
    assert ca.main(["--config", str(config)]) == 2
    assert capsys.readouterr().err.startswith("Blocked: ")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(mcp(f"after {_ahead_now(5)}"))))
    assert ca.main(["--config", str(config)]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert ca.main(["--config", str(config)]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(mcp(f"read at {_ahead_now(5)}"))))
    assert ca.main(["--config", str(config.parent / "missing.json")]) == 0
    monkeypatch.setenv(ca.CONFIG_ENV, str(config))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(mcp(f"read at {_ahead_now(5)}"))))
    assert ca.main([]) == 2


def test_a_text_built_in_a_variable_is_read_like_one_typed_after_the_flag(tmp_path):
    c = cfg()
    typed = ca.check(bash('notes.sh add --text "read at 13:22"'), c, NOW)
    assert typed
    for line in ('T="read at 13:22"; notes.sh add --text "$T"', 'T="read at 13:22" && notes.sh add --text="${T}"',
                 'A="13:22"\nT="read at $A"\nnotes.sh add --text "Now $T."'):
        assert ca.check(bash(line), c, NOW) == typed, line
    (tmp_path / "n.txt").write_text("read at 13:22")
    assert ca.check(bash('notes.sh add --text "$(cat n.txt)"', tmp_path), c, NOW) == typed
    assert ca.check(bash('T="$(cat n.txt)"; notes.sh add --text "$T"', tmp_path), c, NOW) == typed
    assert ca.check(bash("printf 'read at 13:22' > w.txt; notes.sh add --text \"$(cat w.txt)\"", tmp_path), c, NOW) == typed
    # the near misses: another variable holds the time, or the time is one a reader may write
    assert ca.check(bash('X="read at 13:22"; T="read at 13:01"; notes.sh add --text "$T"'), c, NOW) is None
    assert ca.check(bash('T="after 13:22"; notes.sh add --text "$T"'), c, NOW) is None


@pytest.mark.parametrize("line, parts", [
    ('notes.sh add --text "$(tail -1 log)"', ["$(tail -1 log)"]),
    ('notes.sh add --text "$NOT_SET_ANYWHERE_1 done"', ["$NOT_SET_ANYWHERE_1"]),
    ('T=$(tail -1 log); notes.sh add --text "$T and $T"', ["$T"]),
    ('T="x $(wc -l < log)"; notes.sh add --text "$T"', ["$(wc -l < log)"]),
    # nothing is left unread in these
    ('notes.sh add --text "read at $(date +%H:%M)"', []),
    ("notes.sh add --text 'the `tail` of $5'", []),
    ('notes.sh add --text "$HOME"', []),
    ('echo "$(tail -1 log)"; notes.sh add --text plain', []),
])
def test_a_part_that_cannot_be_read_is_named_and_goes_through(line, parts, config, monkeypatch, capsys):
    assert ca.unread(bash(line), cfg()) == parts
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash(line))))
    assert ca.main(["--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert bool(out) == bool(parts)
    if parts:
        note = json.loads(out)["hookSpecificOutput"]
        assert parts[0] in note["additionalContext"] and "permissionDecision" not in note


def test_the_cli_and_the_chain_offer_the_hook(config, monkeypatch):
    assert any(h.get("matcher") == "Bash|Write|Edit|MultiEdit|mcp__.*" and h["hooks"][0]["command"] == "claude-ops hook clock-ahead"
               for h in cli.HOOKS["PreToolUse"])
    monkeypatch.setenv(ca.CONFIG_ENV, str(config))
    call = json.dumps(mcp(f"read at {_ahead_now(5)}"))
    monkeypatch.setattr("sys.stdin", io.StringIO(call))
    assert cli.main(["hook", "clock-ahead"]) == 2
    rc, out, err = chain.run_module("claude_ops.hooks.clock_ahead", ["--config", str(config)], call)
    assert rc == 2 and err.startswith("Blocked:") and out == ""
    rc, out, err = chain.run_module("claude_ops.hooks.clock_ahead", ["--config", str(config)],
                                    json.dumps(mcp("nothing timed")))
    assert rc == 0 and err == ""


@pytest.mark.parametrize("after, answer", [
    (" on 2026-03-09 it ran", True),
    (" on 2026-03-10 it ran", False),
    (", 2026-03-10", False),
    (" on 9 Mar", True),
    (" on 10 Mar", False),
    (" on 10 Mar 2026", False),
    (" on Mar 10", False),
    (" then it stopped", None),
    (" to 13:30 it waits", None),
    (". On 10 Mar the batch runs", None),
    (" on 2026-02-30 it ran", False),
])
def test_a_date_after_a_time_is_read_the_same_way_as_one_before_it(after, answer):
    """The three date patterns end in `$`, so they only ever saw a date immediately before a time. A
    sentence that writes the date after it ("00:05 on 17 Nov") read as a bare time. Nothing decided that,
    and `dated_after` reads the same shapes turned round, answering the same three values."""
    assert ca.dated_after(after, NOW.date()) is answer
