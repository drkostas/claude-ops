import json
from pathlib import Path

from claude_ops import apart, messages

from conftest import write_chat


def _u(ts, text, **kw):
    return {"type": "user", "timestamp": ts, "sessionId": "s1", "message": {"content": text}, **kw}


def _a(ts, text):
    return {"type": "assistant", "timestamp": ts, "sessionId": "s1",
            "message": {"content": [{"type": "text", "text": text}]}}


def _tool(ts, name, desc):
    return {"type": "assistant", "timestamp": ts, "sessionId": "s1",
            "message": {"content": [{"type": "tool_use", "name": name, "input": {"description": desc}}]}}


def _q(ts, text):
    return {"type": "queue-operation", "operation": "enqueue", "timestamp": ts, "sessionId": "s1",
            "content": text}


def _att(ts, text):
    return {"type": "attachment", "timestamp": ts, "sessionId": "s1",
            "attachment": {"type": "queued_command", "prompt": text, "commandMode": "prompt"}}


def _chat(tmp_path, records, title="build"):
    root = tmp_path / "projects"
    p = write_chat(root, "-work-app", "s1", [{"customTitle": title}, *records])
    return root, p


def test_classify_tells_the_person_from_programs_and_the_system():
    assert messages.classify("fix the login page") == ("person", "fix the login page")
    assert messages.classify("<task-notification>done</task-notification>")[0] == "system"
    assert messages.classify("Stop hook feedback: open work")[0] == "system"
    assert messages.classify("[watcher] the build is green")[0] == "program"
    assert messages.classify("[Image: original 100x100]")[0] == "system"
    assert messages.classify("<command-name>/model</command-name><command-args>opus</command-args>") \
        == ("command", "/model opus")
    # a paste a program made (its text opens with a tag) is the program's
    tagged = '<pasted_content id="1">\n[watcher] note: a thing\n</pasted_content id="1">'
    assert messages.classify(tagged)[0] == "program"
    # a closing tag that is missing still counts
    assert messages.classify('<pasted_content id="1">\n[watcher] a thing')[0] == "program"
    # the person's own paste, with or without words around it
    assert messages.classify('<pasted_content id="2">a log line</pasted_content id="2">')[0] == "pasted"
    assert messages.classify('why this? <pasted_content id="2">a log</pasted_content>')[0] == "pasted"


def test_person_messages_keep_only_what_was_typed(tmp_path):
    root, p = _chat(tmp_path, [
        _u("2026-01-01T10:00:00Z", "fix the login page", origin={"kind": "human"}, promptSource="typed"),
        _a("2026-01-01T10:01:00Z", "on it"),
        _u("2026-01-01T10:02:00Z", "<task-notification>x</task-notification>", origin={"kind": "task-notification"}),
        _u("2026-01-01T10:03:00Z", "From another session", origin={"kind": "peer"}),
        _u("2026-01-01T10:04:00Z", "a skill body", isMeta=True),
        _u("2026-01-01T10:05:00Z", "This session is being continued", isCompactSummary=True),
        _u("2026-01-01T10:06:00Z", "[watcher] build green", origin={"kind": "human"}),
        _u("2026-01-01T10:07:00Z", "check the PR", scheduledTaskId="t1", turnOrigin="scheduled"),
        _u("2026-01-01T10:08:00Z", [{"type": "tool_result", "content": "ok"}]),
        _u("2026-01-01T10:09:00Z", "noop", entrypoint="sdk-cli"),
        _u("2026-01-01T10:10:00Z", [{"type": "image", "source": {}}, {"type": "text", "text": "this one"}]),
        _u("2026-01-01T10:11:00Z", "<command-name>/clear</command-name>"),
    ])
    got = messages.person_messages([p])
    assert [e["text"] for e in got] == ["fix the login page", "this one [1 image(s)]"]
    # a message is named by the byte its line starts at: here the second line, right after the first
    second = len(p.read_bytes().split(b"\n")[0]) + 1
    assert got[0]["id"] == f"s1:@{second}" == messages.message_id(got[0]) and got[0]["how"] == "typed"
    assert got[0]["offset"] == second and got[0]["line"] == 2
    with_commands = messages.person_messages([p], commands=True)
    assert with_commands[-1]["text"] == "/clear" and with_commands[-1]["how"] == "command"


def test_a_plain_record_that_shadows_a_command_is_that_command(tmp_path):
    # Some Claude Code versions store a slash command twice, a plain user record with its bare
    # text and then the <command-name> record, milliseconds apart. The plain one is the command,
    # not something the person typed.
    root, p = _chat(tmp_path, [
        _u("2026-01-01T10:00:00Z", "start", origin={"kind": "human"}),
        _u("2026-01-01T10:01:00.775Z", "/compact", promptId="p1"),
        {"type": "file-history-snapshot", "timestamp": "2026-01-01T10:01:00.780Z"},
        _u("2026-01-01T10:01:00.789Z",
           "<command-name>/compact</command-name>\n<command-message>compact</command-message>", promptId="p1"),
        # near misses: a path typed with no command after it, the same words typed later, and those words
        # sent as a prompt of their own one second before somebody runs the command
        _u("2026-01-01T10:05:00Z", "/tmp is full", origin={"kind": "human"}, promptId="p2"),
        _u("2026-01-01T11:00:00Z", "/compact", origin={"kind": "human"}, promptId="p3"),
        _u("2026-01-01T11:00:01Z", "<command-name>/compact</command-name>", promptId="p4"),
    ])
    got = messages.person_messages([p])
    assert [e["text"] for e in got] == ["start", "/tmp is full", "/compact"]
    assert got[-1]["at"] == messages._at("2026-01-01T11:00:00Z")
    with_commands = messages.person_messages([p], commands=True)
    assert [(e["text"], e["how"]) for e in with_commands] == [
        ("start", "typed"), ("/compact", "command"), ("/tmp is full", "typed"), ("/compact", "typed"),
        ("/compact", "command")]
    assert with_commands[1]["copies"] == [3]
    # the folded line still opens its conversation, at the command it belongs to
    here = [e for e in messages.around(p, 3) if e.get("here")]
    assert here and here[0]["line"] == 5
    # and so does the byte it starts at, which is how a message is named now
    assert with_commands[1]["copies_at"] == [_starts(p)[3]]
    here = [e for e in messages.around(p, messages.Byte(_starts(p)[3])) if e.get("here")]
    assert here and here[0]["line"] == 5 and here[0]["offset"] == _starts(p)[5]


def test_a_queued_message_is_found_once_whichever_shape_holds_it(tmp_path):
    root, p = _chat(tmp_path, [
        _u("2026-01-01T10:00:00Z", "start", origin={"kind": "human"}),
        # typed while Claude worked, never delivered as a user record
        _q("2026-01-01T10:01:00Z", "also keep backups"),
        # typed while Claude worked, absorbed into the turn as an attachment
        _q("2026-01-01T10:02:00Z", "and use the new name"),
        _att("2026-01-01T10:02:30Z", "and use the new name"),
        # typed while Claude worked, delivered later as a queued user record
        _q("2026-01-01T10:03:00Z", "then deploy"),
        _u("2026-01-01T10:09:00Z", "then deploy", origin={"kind": "human"}, promptSource="queued"),
        # a schedule's prompt is queued too, and its delivered record says whose it is
        _q("2026-01-01T10:10:00Z", "check the PR"),
        _u("2026-01-01T10:11:00Z", "check the PR", scheduledTaskId="t1", turnOrigin="scheduled"),
        # the same words typed again later are a new message
        _u("2026-01-01T18:00:00Z", "then deploy", origin={"kind": "human"}, promptSource="typed"),
    ])
    got = messages.person_messages([p])
    assert [(e["text"], e["how"]) for e in got] == [
        ("start", "typed"), ("also keep backups", "queued"), ("and use the new name", "queued"),
        ("then deploy", "queued"), ("then deploy", "typed")]
    assert got[2]["copies"] == [5] and got[2]["copies_at"] == [_starts(p)[5]]


def test_range_and_grep(tmp_path):
    root, p = _chat(tmp_path, [
        _u("2026-01-01T10:00:00Z", "first ask"),
        _u("2026-01-02T10:00:00Z", "second ask about backups"),
        _u("2026-01-03T10:00:00Z", "third ask"),
    ])
    since = messages.parse_when("2026-01-02T00:00:00+00:00")
    until = messages.parse_when("2026-01-03T00:00:00+00:00")
    assert [e["text"] for e in messages.person_messages([p], since=since, until=until)] == ["second ask about backups"]
    assert [e["text"] for e in messages.person_messages([p], grep="BACKUP")] == ["second ask about backups"]
    assert messages.parse_when("2d", now=1_000_000) == 1_000_000 - 2 * 86400


def test_select_by_title_folder_and_session():
    idx = [{"id": "aaa1", "title": "build", "cwd": "/work/app", "active_at": 100},
           {"id": "bbb2", "title": "docs-site", "cwd": "/work/app/docs", "active_at": 100},
           {"id": "ccc3", "title": None, "cwd": "/work/other", "active_at": 10}]
    assert [e["id"] for e in messages.select(idx, chats=["BUILD"])] == ["aaa1"]
    assert [e["id"] for e in messages.select(idx, chats=["docs-*"])] == ["bbb2"]
    assert [e["id"] for e in messages.select(idx, folders=["/work/app"])] == ["aaa1", "bbb2"]
    assert [e["id"] for e in messages.select(idx, session_ids=["ccc"])] == ["ccc3"]
    assert [e["id"] for e in messages.select(idx, since=50)] == ["aaa1", "bbb2"]


def test_around_shows_the_conversation_and_marks_the_message(tmp_path):
    root, p = _chat(tmp_path, [
        _u("2026-01-01T10:00:00Z", "fix the login page"),
        _a("2026-01-01T10:01:00Z", "looking"),
        _tool("2026-01-01T10:02:00Z", "Bash", "run the tests"),
        _q("2026-01-01T10:03:00Z", "and the signup page"),
        _att("2026-01-01T10:03:10Z", "and the signup page"),
        _a("2026-01-01T10:04:00Z", "both fixed"),
        _u("2026-01-01T10:05:00Z", "thanks"),
    ])
    rows = messages.around(p, 5, before=1, after=1)
    assert [(e["role"], e["text"], e["here"]) for e in rows] == [
        ("assistant", "looking", False), ("person", "and the signup page", True),
        ("assistant", "both fixed", False)]
    # the line of a folded copy finds the message too
    assert [e["here"] for e in messages.around(p, 6, before=0, after=0)] == [True]
    with_tools = messages.around(p, 5, before=1, after=0, tools=True)
    assert with_tools[0]["text"] == "Bash: run the tests"
    path, line = messages.locate("s1:5", root)
    assert path == p and line == 5
    # the same message by the id a search gives now: its session and the byte its line starts at
    asked = next(e for e in messages.person_messages([p]) if e["text"] == "and the signup page")
    assert asked["id"] == f"s1:@{_starts(p)[5]}"
    path, place = messages.locate(asked["id"], root)
    assert path == p and place == messages.Byte(_starts(p)[5])
    assert messages.around(p, place, before=1, after=1) == rows
    # the byte of a folded copy finds the message too, and a byte where no shown entry starts is marked
    assert [e["here"] for e in messages.around(p, messages.Byte(_starts(p)[6]), before=0, after=0)] == [True]
    lost = messages.around(p, messages.Byte(_starts(p)[5] + 1), before=1, after=1)
    assert [(e["role"], e["here"]) for e in lost] == [("person", False), ("here", True), ("assistant", False)]


def test_cli_lists_and_shows_context(tmp_path, monkeypatch, capsys):
    root, p = _chat(tmp_path, [
        _u("2026-01-01T10:00:00Z", "fix the login page"),
        _a("2026-01-01T10:01:00Z", "done"),
    ])
    monkeypatch.setattr(messages.sessions, "build_index",
                        lambda: [{"id": "s1", "path": str(p), "title": "build", "cwd": "/work/app",
                                  "active_at": 2e9}])
    monkeypatch.setattr(messages, "ROOT", root)
    assert messages.main(["--since", "2025-12-01", "--chat", "build", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [(e["text"], e["title"]) for e in rows] == [("fix the login page", "build")]
    monkeypatch.setattr(messages, "locate", lambda mid: (p, 2))
    assert messages.main(["--around", "s1:2", "--after", "1"]) == 0
    out = capsys.readouterr().out
    assert ">>" in out and "fix the login page" in out and "done" in out


def test_last_said_is_the_newest_assistant_text(tmp_path):
    p = tmp_path / "t.jsonl"
    rows = [_u("2026-01-05T10:00:00Z", "fix the build"), _a("2026-01-05T10:01:00Z", "Fixed; tests pass."),
            _tool("2026-01-05T10:02:00Z", "Bash", "run it"), _a("2026-01-05T10:03:00Z", "Two items are open."),
            _u("2026-01-05T10:04:00Z", "work on it")]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    got = messages.last_said(p)
    assert got["text"] == "Two items are open." and got["line"] == 4
    from datetime import datetime
    before = datetime.fromisoformat("2026-01-05T10:02:30+00:00").timestamp()
    assert messages.last_said(p, before=before)["text"] == "Fixed; tests pass."
    assert messages.last_said(tmp_path / "missing.jsonl") is None


def test_last_said_reads_back_in_chunks(tmp_path):
    p = tmp_path / "t.jsonl"
    filler = [_tool(f"2026-01-05T11:{i % 60:02d}:00Z", "Read", "x" * 200) for i in range(400)]
    p.write_text("\n".join(json.dumps(r) for r in [_a("2026-01-05T10:00:00Z", "The answer.")] + filler) + "\n")
    got = messages.last_said(p, chunk=4096)
    assert got["text"] == "The answer." and got["line"] == 1
    assert messages.last_said(p, chunk=4096, limit=4096) is None


def _box(ts, call_id, question):
    return {"type": "assistant", "timestamp": ts, "sessionId": "s1",
            "message": {"content": [{"type": "text", "text": "One question before I send it."},
                                    {"type": "tool_use", "id": call_id, "name": "AskUserQuestion",
                                     "input": {"questions": [{"question": question}]}}]}}


def _result(ts, call_id, text, error=False):
    return {"type": "user", "timestamp": ts, "sessionId": "s1",
            "message": {"content": [{"type": "tool_result", "tool_use_id": call_id, "content": text,
                                     **({"is_error": True} if error else {})}]}}


def test_said_since_person_is_the_text_after_the_last_message():
    rows = [_a("2026-01-05T09:00:00Z", "An older answer."),
            _u("2026-01-05T10:00:00Z", "write the release note"),
            _a("2026-01-05T10:01:00Z", "Here is the draft:\n\nVersion 2 adds dark mode."),
            _tool("2026-01-05T10:02:00Z", "Bash", "build it"),
            _result("2026-01-05T10:02:30Z", "t1", "built"),
            _u("2026-01-05T10:03:00Z", "[watcher] the build is green"),
            _q("2026-01-05T10:03:10Z", "also mention the fix"),
            {**_a("2026-01-05T10:03:20Z", "a side chain's words"), "isSidechain": True},
            _box("2026-01-05T10:04:00Z", "b1", "Send the draft above?")]
    # a program's message, a queued message and a side chain do not end what was said
    assert messages.said_since_person(rows) == [
        "Here is the draft:\n\nVersion 2 adds dark mode.", "One question before I send it."]


def test_said_since_person_starts_after_an_answered_box_but_not_a_declined_one():
    asked = [_u("2026-01-05T10:00:00Z", "tidy the notes"), _box("2026-01-05T10:01:00Z", "b1", "Which folder?")]
    answered = asked + [_result("2026-01-05T10:02:00Z", "b1", 'The user answered: "Which folder?"="docs"'),
                        _a("2026-01-05T10:03:00Z", "Moved them to docs.")]
    assert messages.said_since_person(answered) == ["Moved them to docs."]
    declined = asked + [_result("2026-01-05T10:02:00Z", "b1", "The user doesn't want to proceed", error=True),
                        _a("2026-01-05T10:03:00Z", "I will wait.")]
    assert messages.said_since_person(declined) == ["One question before I send it.", "I will wait."]
    assert messages.said_since_person([_a("2026-01-05T10:00:00Z", "Started by a schedule.")]) == [
        "Started by a schedule."]
    assert messages.said_since_person([]) == []


def _iso(h: float) -> str:
    """An ISO time `h` hours after 2026-01-01 00:00 UTC."""
    import datetime as _dt
    t = _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc) + _dt.timedelta(hours=h)
    return t.isoformat().replace("+00:00", "Z")


#: what must be the same in a read of a range and a read from the first line: the words, the time, how
#: they came, where they stand and where their folded copies stand, and so the id
_SAME = ("id", "text", "at", "offset", "how", "copies_at", "role", "session")


def _full(p, since):
    """What a read from the first line finds at or after `since`: the answer a range read must equal."""
    rows = [e for e in messages.timeline(p, only_person=True)
            if not e.get("command") and e["at"] is not None and e["at"] >= since]
    return [{k: e.get(k) for k in _SAME if k != "id"} | {"id": messages.message_id(e)} for e in rows]


def _ranged(p, since):
    return [{k: e.get(k) for k in _SAME} for e in messages.person_messages([p], since=since)]


def _starts(p):
    """The byte each line of a transcript starts at, by its line number (counted from 1)."""
    out, at = {}, 0
    for n, raw in enumerate(p.read_bytes().splitlines(keepends=True), 1):
        out[n], at = at, at + len(raw)
    return out


class _Counted:
    """Every read of the files under one folder, as (where it began, how many bytes it gave)."""

    def __init__(self, monkeypatch):
        import io
        self.reads = reads = []

        class Raw(io.FileIO):
            def readinto(self, b):
                at = self.tell()
                n = super().readinto(b)
                reads.append((at, n or 0))
                return n

            def readall(self):
                at = self.tell()
                data = super().readall()
                reads.append((at, len(data)))
                return data

        def opened(path, mode="r", *a, **kw):
            if mode != "rb":
                return real(path, mode, *a, **kw)
            return io.BufferedReader(Raw(str(path), "rb"), buffer_size=4096)

        real = Path.open
        monkeypatch.setattr(Path, "open", opened)

    def total(self):
        return sum(n for _, n in self.reads)

    def below(self, byte):
        """The bytes read from before `byte`."""
        return sum(max(0, min(at + n, byte) - at) for at, n in self.reads)


def test_a_range_is_read_from_where_it_starts_with_the_same_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(messages, "SEEK_GAP", 256)
    pad = "x" * 300
    records = []
    for h in range(0, 72):
        records += [_u(_iso(h), f"ask {h}", origin={"kind": "human"}), _a(_iso(h + 0.1), f"done {h} {pad}"),
                    _u(_iso(h + 0.2), [{"type": "tool_result", "content": pad}])]
        if h % 5 == 0:
            records += [_q(_iso(h + 0.3), f"queued {h}"), _att(_iso(h + 0.4), f"queued {h}")]
    root, p = _chat(tmp_path, records)
    for hours in (30, 60, 70, 71.5):   # 42, 12, 2 and half an hour before the last line
        since = messages.parse_when(_iso(hours))
        start = messages.start_of(p, since)
        assert start > 0, "a range that starts late in the transcript is not read from its first line"
        assert _ranged(p, since) == _full(p, since), hours
        first = messages.timeline(p, only_person=True, since=since)[0]
        assert first["offset"] >= start and first["line"] is None, \
            "a read of a range starts at its start, and gives no line number it would have to count"
    # a range that starts before the transcript does reads all of it
    assert messages.start_of(p, messages.parse_when(_iso(-10))) == 0


def test_a_range_costs_a_read_of_the_range_and_nothing_before_it(tmp_path, monkeypatch):
    """A transcript of a chat that ran for weeks holds gigabytes, and a search for the last hours used to
    read all of it, most of it only to count the lines before the range so a message could be named by
    its line. A message is named by its byte, so the part before the range is never read. Here the range
    is the last hour of 50, and the read may take a tenth of the file where it took more than all of it."""
    monkeypatch.setattr(messages, "SEEK_GAP", 4096)
    monkeypatch.setattr(messages, "QUEUE_WINDOW", 600)       # the look back for queued copies: ten minutes
    pad = "x" * 2000
    records = []
    for m in range(0, 50 * 60, 2):                            # one question every two minutes for 50 hours
        records += [_u(_iso(m / 60), f"ask {m}", origin={"kind": "human"}), _a(_iso((m + 1) / 60), f"done {pad}")]
    root, p = _chat(tmp_path, records)
    size = p.stat().st_size
    since = messages.parse_when(_iso(49))
    want = _full(p, since)
    assert len(want) == 30 and size > 3_000_000
    start = messages.start_of(p, since)
    assert 0.9 * size < start < size, "the range is the end of the transcript"
    counted = _Counted(monkeypatch)
    got = _ranged(p, since)
    monkeypatch.undo()
    assert got == want, "the same messages, with the same ids, as a read from the first line"
    assert counted.total() < size / 10, \
        f"a read of the last hour reads {counted.total()} of {size} bytes"
    # what it does read before the start is the search for the start, which halves the file
    assert counted.below(start) < size / 20, f"{counted.below(start)} bytes read from before the start"
    # near miss: a read from the first line of the same file does read it all, so the count is a real one
    counted = _Counted(monkeypatch)
    messages.timeline(p, only_person=True)
    monkeypatch.undo()
    assert counted.total() >= size


def test_a_text_queued_again_and_again_across_the_start_folds_as_in_a_full_read(tmp_path, monkeypatch):
    monkeypatch.setattr(messages, "SEEK_GAP", 64)
    words = "continue " + "z" * 1000
    records = []
    # the same words queued every 2 hours, each copy 3 minutes after its enqueue: each is within
    # QUEUE_WINDOW of the one before, so which line of each pair a read keeps depends on the first
    # pair. The range below starts QUEUE_WINDOW after a moment just after one of the copies.
    for h in range(0, 40, 2):
        records += [_q(_iso(h), words), _att(_iso(h + 0.05), words), _a(_iso(h + 0.5), "ok")]
    root, p = _chat(tmp_path, records)
    since = messages.parse_when(_iso(30.1))
    with p.open("rb") as fh:
        first_guess = messages.offset_of(fh, since - messages.QUEUE_WINDOW)
    assert messages.start_of(p, since) < first_guess, \
        "the start moves back past the window while the same text keeps waiting for a copy"
    got = _ranged(p, since)
    assert got == _full(p, since)
    assert [e["how"] for e in got] == ["queued"] * 4 and all(e["copies_at"] for e in got)


def test_a_deadline_reads_the_newest_transcripts_and_names_the_rest(tmp_path):
    root = tmp_path / "projects"
    paths = {}
    for sid, h in (("old", 1), ("mid", 5), ("new", 9)):
        paths[sid] = write_chat(root, "-work", sid, [_u(_iso(h), f"ask in {sid}", origin={"kind": "human"})])
    idx = [{"id": sid, "path": str(p), "active_at": messages.parse_when(_iso(h + 1)), "title": sid}
           for (sid, p), h in zip(paths.items(), (1, 5, 9))]
    ticks = iter([0, 10, 20, 30, 40])
    unread = []
    got = messages.person_messages(idx, deadline_s=15, clock=lambda: next(ticks), unread=unread)
    assert [e["text"] for e in got] == ["ask in new"]
    assert sorted(Path(u["path"]).stem for u in unread) == ["mid", "old"]
    assert unread[0]["unread"] == "not reached, the 15 s allowed for the whole read ran out"
    assert messages.complete_after(unread) == messages.parse_when(_iso(6)), \
        "every message after the newest unread transcript's last write is in the answer"
    assert messages.complete_after([]) is None
    # with no deadline every transcript is read and nothing is unread
    unread = []
    assert len(messages.person_messages(idx, unread=unread)) == 3 and unread == []


def _long_chat(root, sid="big", asks=6, filler=9):
    """One transcript of `asks` questions, each followed by `filler` assistant lines, so a read of
    it crosses several of the deadline's checks."""
    records = []
    for i in range(asks):
        records.append(_u(_iso(i), f"ask {i}", origin={"kind": "human"}))
        records += [_a(_iso(i + 0.1), f"working {i}.{k}") for k in range(filler)]
    return write_chat(root, "-work", sid, records)


def test_a_deadline_stops_the_read_inside_one_transcript(tmp_path, monkeypatch):
    """One transcript can be larger than the whole time allowed (gigabytes, for a chat that ran for
    weeks). A deadline checked only between transcripts let such a read run to the transcript's end,
    so a caller that gave up at its own limit got no answer at all."""
    monkeypatch.setattr(messages, "DEADLINE_CHECK_LINES", 5)
    p = _long_chat(tmp_path / "projects")
    idx = [{"id": "big", "path": str(p), "active_at": messages.parse_when(_iso(7)), "title": "big"}]
    ticks = iter(range(0, 1000, 10))   # each look at the clock is 10 s later
    unread = []
    got = messages.person_messages(idx, deadline_s=25, clock=lambda: next(ticks), unread=unread)
    asks = [e["text"] for e in got]
    assert asks and asks == [f"ask {i}" for i in range(len(asks))] and len(asks) < 6, \
        "the questions before the cut are kept, in order, and the rest are not read"
    (cut,) = unread
    assert cut["unread"].startswith("read to byte ") and cut["unread"].endswith(
        "the 25 s allowed for the whole read ran out")
    assert messages.complete_after(unread) == messages.parse_when(_iso(7)), \
        "a transcript cut part-way is whole only after its last write"


def test_a_transcript_read_inside_its_deadline_is_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(messages, "DEADLINE_CHECK_LINES", 5)
    p = _long_chat(tmp_path / "projects")
    idx = [{"id": "big", "path": str(p), "active_at": messages.parse_when(_iso(7)), "title": "big"}]
    unread = []
    got = messages.person_messages(idx, deadline_s=1000, clock=lambda: 0.0, unread=unread)
    assert [e["text"] for e in got] == [f"ask {i}" for i in range(6)] and unread == []


def test_timeline_stops_at_its_deadline_and_says_where(tmp_path, monkeypatch):
    monkeypatch.setattr(messages, "DEADLINE_CHECK_LINES", 5)
    p = _long_chat(tmp_path / "projects", asks=3)
    cut = []
    got = messages.timeline(p, stop_at=0.0, clock=lambda: 1.0, cut=cut)
    assert cut == [_starts(p)[5]] and [e["line"] for e in got] == [1, 2, 3, 4], \
        "the read says the byte it stopped at, the start of the first line it did not read"
    cut = []
    assert len(messages.timeline(p, stop_at=2.0, clock=lambda: 1.0, cut=cut)) == 30 and cut == []


def test_a_read_with_no_deadline_never_looks_at_the_clock(tmp_path, monkeypatch):
    """Every caller that passes no deadline must read exactly as before, so the clock is never called.
    The guard is the order of a condition in timeline (`stop_at is not None` first), which a tidy-up
    could reverse with no other test noticing, so a clock that raises holds it."""
    monkeypatch.setattr(messages, "DEADLINE_CHECK_LINES", 5)
    p = _long_chat(tmp_path / "projects")

    def clock():
        raise AssertionError("a read with no deadline looked at the clock")

    assert len(messages.timeline(p, clock=clock)) == 60
    idx = [{"id": "big", "path": str(p), "active_at": messages.parse_when(_iso(7)), "title": "big"}]
    assert [e["text"] for e in messages.person_messages(idx, clock=clock)] == [f"ask {i}" for i in range(6)]


def _tool_results(ts, text):
    """The three ways a tool's output is written as a "user" record."""
    call = {"tool_use_id": "toolu_1"}
    for block in ({**call, "type": "tool_result", "content": text},
                  {"type": "tool_result", "content": text, "is_error": False, **call},
                  {"type": "tool_result", **call, "content": [{"type": "text", "text": text}]}):
        yield {"parentUuid": "p", "isSidechain": False, "type": "user", "timestamp": ts, "sessionId": "s1",
               "message": {"role": "user", "content": [block]}, "toolUseResult": {"stdout": text}}


def _compact(root, records, sid="s1"):
    """A transcript written the way Claude Code writes one, with no space after a colon or a comma."""
    p = root / "-work-app" / f"{sid}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records))
    return p


def test_a_tools_output_is_never_parsed_for_the_persons_words(tmp_path, monkeypatch):
    quote = 'why does it say "message":{"role":"user","content":[{"type":"tool_result" here?'
    records = [
        {**_u("2026-01-01T10:00:00Z", "fix the login page"), "cwd": "/work/app"},
        *_tool_results("2026-01-01T10:01:00Z", "fix the login page"),
        _u("2026-01-01T10:02:00Z", quote),                       # the person's words quote such a record
        _q("2026-01-01T10:03:00Z", "and the footer"),
        *_tool_results("2026-01-01T10:03:30Z", "a queue-operation in a tool's output"),
        _att("2026-01-01T10:04:00Z", "and the footer"),
        _u("2026-01-01T10:05:00Z", [{"type": "text", "text": "with a picture"},
                                    {"type": "image", "source": {}}]),
    ]
    p = _compact(tmp_path / "projects", records)
    parsed, loads = [], json.loads
    monkeypatch.setattr(messages.json, "loads", lambda s, *a, **kw: parsed.append(s) or loads(s, *a, **kw))
    got = messages.person_messages([p])
    monkeypatch.undo()
    assert [e["text"] for e in got] == ["fix the login page", quote, "and the footer",
                                        "with a picture [1 image(s)]"]
    assert [e["line"] for e in got] == [1, 5, 6, 11] and [e["offset"] for e in got] == [
        _starts(p)[n] for n in (1, 5, 6, 11)]
    # the three outputs with none of a queue's words are not parsed. The three that hold them are read and left out
    assert len(parsed) == len(records) - 3
    # the whole conversation still holds every one of them
    assert sum(e["role"] == "result" for e in messages.timeline(p)) == 6


def test_search_reads_folders_and_titles_only_where_it_must(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    app = _compact(root, [{**_u("2026-01-01T10:00:00Z", "a word"), "cwd": "/work/app"},
                          {"customTitle": "build"}], "a")
    silent = _compact(root, [{**_a("2026-01-01T10:00:00Z", "a word"), "cwd": "/work/app"},
                             {"customTitle": "silent"}], "b")
    docs = _compact(root, [{**_u("2026-01-01T11:00:00Z", "a word there"), "cwd": "/work/docs"}], "c")
    metas = [{"path": str(p), "active_at": float(i)} for i, p in enumerate((app, silent, docs), 1)]
    read, real = [], messages.sessions.read_meta
    monkeypatch.setattr(messages.sessions, "read_meta", lambda p, *a: read.append(p.stem) or real(p, *a))

    got = messages.search(metas)
    assert [(e["text"], e["title"]) for e in got["messages"]] == [("a word", "build"), ("a word there", None)]
    assert read == ["c", "a"] and got["unread"] == []        # never the one with none of the person's words

    read.clear()
    named = [{**m, "title": "given"} for m in metas]
    assert {e["title"] for e in messages.search(named)["messages"]} == {"given"} and read == []

    got = messages.search(metas, folders=["/work/app"], grep="word")
    assert [(e["text"], e["title"], e["cwd"]) for e in got["messages"]] == [("a word", "build", "/work/app")]
    assert read == ["c", "b", "a"]                              # each file once, newest first


def test_search_counts_every_read_against_its_deadline(tmp_path, monkeypatch):
    root, now = tmp_path / "projects", [0.0]
    metas = [{"path": str(_compact(root, [{**_u(f"2026-01-01T1{i}:00:00Z", f"word {n}"), "cwd": "/work/app"},
                                           {"customTitle": n}], n)), "active_at": float(i)}
             for i, n in enumerate("abc", 1)]
    real = messages.sessions.read_meta

    def slow(p, *a):
        now[0] += 1
        return real(p, *a)

    monkeypatch.setattr(messages.sessions, "read_meta", slow)
    got = messages.search(metas, folders=["/work/app"], deadline_s=2, clock=lambda: now[0])
    left = [Path(u["path"]).stem for u in got["unread"]]
    # two folders were read in the time, so the third is unread, and so are the two whose words were not reached
    assert sorted(left) == ["a", "b", "c"] and got["messages"] == []
    assert messages.complete_after(got["unread"]) == 3.0
    assert all("the 2 s allowed for the whole read ran out" in u["unread"] for u in got["unread"])

    now[0] = 0.0
    got = messages.search(metas, deadline_s=2, clock=lambda: now[0])
    # every message is there, and a title that was not reached is None
    assert [(e["text"], e["title"]) for e in got["messages"]] == [("word a", None), ("word b", "b"), ("word c", "c")]
    assert got["unread"] == []


def test_search_gives_the_same_answer_in_a_process_of_its_own(tmp_path):
    p = _compact(tmp_path / "projects", [{**_u("2026-01-01T10:00:00Z", "a wörd"), "cwd": "/work/app"},
                                         {"customTitle": "build"}])
    asked = {"transcripts": [{"path": str(p), "active_at": 1.0}], "folders": ["/work/app"], "grep": "w.rd",
             "deadline_s": 60}
    here = messages.search(**asked)
    assert here["messages"] and apart.call("claude_ops.messages:search", asked) == here
