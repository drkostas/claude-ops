"""Whether a session was shown a whole guide since the last compaction. The conversation files here are invented."""
import json
import os
import threading
import time
from datetime import datetime, timezone

import pytest

from claude_ops.hooks import guide_shown

LINES = ["# Charts", "Use one axis.", "Name the unit.", "ok", "Start the scale at zero."]
GUIDE = "\n".join(LINES[:2]) + "\n\n" + "\n".join(LINES[2:]) + "\n"
ACT = "act-1"
DEFAULT_LIMIT = guide_shown.LIMIT


@pytest.fixture(autouse=True)
def unhurried(monkeypatch):
    """A busy machine must not turn an answer into slow. A test about the time sets its own limit."""
    monkeypatch.setattr(guide_shown, "LIMIT", 30.0)


def stamp(ago=0.0):
    return datetime.fromtimestamp(time.time() - ago, timezone.utc).isoformat().replace("+00:00", "Z")


def numbered(text, sep="\t"):
    return "\n".join(f"{n:>6}{sep}{line}" for n, line in enumerate(text.split("\n"), 1))


class Talk:
    """A conversation file, built line by line. Each line hangs on the one before unless `parent` says otherwise."""

    def __init__(self, folder, name="talk.jsonl", sidechain=False):
        self.path = folder / name
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.rows = []
        self.sidechain = sidechain
        self.last = None
        self.n = 0

    def add(self, parent="", ago=0.0, **rec):
        self.n += 1
        uuid = f"u{self.n}"
        self.rows.append({"uuid": uuid, "parentUuid": self.last if parent == "" else parent,
                          "isSidechain": self.sidechain, "timestamp": stamp(ago), **rec})
        self.last = uuid
        return uuid

    def use(self, call, message, name="Bash", ago=0.0, parent="", **given):
        return self.add(parent=parent, ago=ago, type="assistant", message={
            "id": message, "role": "assistant", "content": [{"type": "tool_use", "id": call, "name": name, "input": given}]})

    def result(self, call, text, error=False, ago=0.0, parent="", **top):
        block = {"type": "tool_result", "tool_use_id": call, "content": text}
        if error:
            block["is_error"] = True
        return self.add(parent=parent, ago=ago, type="user", message={"role": "user", "content": [block]}, **top)

    def read(self, call, message, text, **more):
        self.use(call, message, name="Read", file_path="/path/to/charts.md")
        return self.result(call, text, **more)

    def compacted(self):
        return self.add(parent=None, type="system", subtype="compact_boundary")

    def attach(self, **attachment):
        return self.add(type="attachment", attachment=attachment)

    def act(self, call=ACT, message="m-act", **more):
        """The call the hook is asked about, as the file holds it before the tool runs."""
        return self.use(call, message, command="make chart", **more)

    def save(self, extra=""):
        self.path.write_text("".join(json.dumps(r) + "\n" for r in self.rows) + extra)
        return self.path


@pytest.fixture
def guide(tmp_path):
    p = tmp_path / "charts.md"
    p.write_text(GUIDE)
    return p


def payload(path, call=ACT, **more):
    return {"session_id": "s-1", "transcript_path": str(path), "tool_use_id": call, "tool_name": "Bash",
            "tool_input": {"command": "make chart"}, "cwd": "/path/to", **more}


def look(guide, talk, **more):
    return guide_shown.look(payload(talk.save(), **more), {"charts": guide})


def state(guide, talk, **more):
    return look(guide, talk, **more).guides["charts"].state


# ---- not shown, or not whole ----

def test_never_read(tmp_path, guide):
    t = Talk(tmp_path)
    t.add(type="user", message={"role": "user", "content": "draw it"})
    t.act()
    got = look(guide, t).guides["charts"]
    assert (got.state, got.shown, got.needed) == ("none", 0, len(LINES))


def test_searched_with_grep(tmp_path, guide):
    t = Talk(tmp_path)
    t.use("c1", "m1", command="grep axis charts.md")
    t.result("c1", "Use one axis.")
    t.act()
    got = look(guide, t).guides["charts"]
    assert (got.state, got.shown) == ("part", 1)


def test_only_the_first_page(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m1", numbered("\n".join(GUIDE.split("\n")[:3])))
    t.act()
    assert state(guide, t) == "part"


def test_one_short_line_missing_is_not_whole(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m1", numbered(GUIDE.replace("\nok\n", "\n")))
    t.act()
    assert state(guide, t) == "part"


def test_cut_by_the_limit_with_the_whole_text_only_in_the_top_result(tmp_path, guide):
    t = Talk(tmp_path)
    t.use("c1", "m1", command="cat charts.md")
    t.result("c1", "Output too large. Preview:\n# Charts", toolUseResult={"stdout": GUIDE})
    t.act()
    assert state(guide, t) == "part"


def test_read_before_a_compaction(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m1", numbered(GUIDE))
    t.compacted()
    t.act()
    assert state(guide, t) == "none"


def test_changed_on_disk_since_it_was_read(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m1", numbered(GUIDE))
    t.act()
    guide.write_text(GUIDE + "Label both ends.\n")
    assert state(guide, t) == "part"


def test_read_by_a_helper_only(tmp_path, guide):
    helper = Talk(tmp_path / "s-1", "subagents/agent-a1.jsonl", sidechain=True)
    helper.read("c1", "m1", numbered(GUIDE))
    helper.save()
    t = Talk(tmp_path)
    t.add(type="user", message={"role": "user", "content": "go"})
    t.act()
    assert state(guide, t) == "none"


def test_a_helper_is_judged_by_its_own_file(tmp_path, guide):
    t = Talk(tmp_path)
    t.add(type="user", message={"role": "user", "content": "go"})
    t.save()
    helper = Talk(tmp_path / "s-1", "subagents/agent-a1.jsonl", sidechain=True)
    helper.read("c1", "m1", numbered(GUIDE))
    helper.act()
    helper.save()
    got = guide_shown.look(payload(t.path, agent_id="a1"), {"charts": guide})
    assert got.guides["charts"].state == "whole"


def test_read_in_the_same_message_as_the_act(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m-act", numbered(GUIDE))
    t.act(message="m-act")
    assert state(guide, t) == "none"


def test_read_on_a_branch_that_was_left(tmp_path, guide):
    t = Talk(tmp_path)
    start = t.add(type="user", message={"role": "user", "content": "go"})
    t.read("c1", "m1", numbered(GUIDE))
    t.add(parent=start, type="user", message={"role": "user", "content": "do it another way"})
    t.act()
    assert state(guide, t) == "none"


@pytest.mark.parametrize("result", ["a line only", ""])
def test_an_edit_that_failed_shows_nothing(tmp_path, guide, result):
    t = Talk(tmp_path)
    t.use("c1", "m1", name="Write", file_path=str(guide), content=GUIDE)
    t.result("c1", result, error=True)
    t.act()
    assert state(guide, t) == "none"


# ---- shown whole ----

@pytest.mark.parametrize("text", [GUIDE, numbered(GUIDE), numbered(GUIDE, "→"), numbered(GUIDE, ":"),
                                  GUIDE.replace(" ", "   "), [{"type": "text", "text": GUIDE}]],
                         ids=["plain", "tab", "arrow", "colon", "blanks", "blocks"])
def test_read_whole_in_one_page(tmp_path, guide, text):
    t = Talk(tmp_path)
    t.read("c1", "m1", text)
    t.act()
    assert state(guide, t) == "whole"


def test_read_in_several_pages(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m1", numbered("\n".join(GUIDE.split("\n")[:3])))
    t.read("c2", "m2", "\n".join(GUIDE.split("\n")[3:]))
    t.act()
    assert state(guide, t) == "whole"


def test_brought_by_a_refusal(tmp_path, guide):
    t = Talk(tmp_path)
    t.use("c1", "m1", command="make chart")
    t.result("c1", f"PreToolUse:Bash hook error: Blocked: read this first.\n{GUIDE}", error=True)
    t.act()
    assert state(guide, t) == "whole"


def test_the_results_of_two_calls_of_one_message_both_count(tmp_path, guide):
    head, tail = "\n".join(GUIDE.split("\n")[:3]), "\n".join(GUIDE.split("\n")[3:])
    t = Talk(tmp_path)
    first = t.use("c1", "m1", name="Read")
    second = t.use("c2", "m1", name="Read")
    t.result("c1", head, parent=first)      # hangs beside the walk from the end, and was shown all the same
    t.result("c2", tail, parent=second)
    t.act()
    assert state(guide, t) == "whole"


@pytest.mark.parametrize("attachment", [
    {"type": "invoked_skills", "skills": [{"name": "charts", "content": GUIDE}]},
    {"type": "file", "filename": "/path/to/charts.md",
     "content": {"type": "text", "file": {"filePath": "/path/to/charts.md", "content": GUIDE}}},
    {"type": "nested_memory", "path": "/path/to/CLAUDE.md", "content": {"type": "Project", "content": GUIDE}},
    {"type": "hook_additional_context", "hookEvent": "PostToolUse", "content": [GUIDE]},
], ids=["skill", "file", "memory", "hook"])
def test_put_in_front_by_an_attachment(tmp_path, guide, attachment):
    t = Talk(tmp_path)
    t.compacted()
    t.attach(**attachment)
    t.act()
    assert state(guide, t) == "whole"


def test_an_opened_skill(tmp_path, guide):
    t = Talk(tmp_path)
    t.add(type="user", isMeta=True, message={"role": "user", "content": [
        {"type": "text", "text": "Base directory for this skill: /path/to\n\n" + GUIDE}]})
    t.act()
    assert state(guide, t) == "whole"


def test_written_by_the_session_itself(tmp_path, guide):
    t = Talk(tmp_path)
    t.use("c1", "m1", name="Write", file_path=str(guide), content=GUIDE)
    t.result("c1", "File created")
    t.act()
    assert state(guide, t) == "whole"


def test_an_edit_adds_the_new_lines(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m1", GUIDE)
    guide.write_text(GUIDE + "Label both ends.\n")
    t.use("c2", "m2", name="Edit", file_path=str(guide), old_string="x", new_string="Label both ends.")
    t.result("c2", "The file was updated")
    t.act()
    assert state(guide, t) == "whole"


def test_a_write_of_another_file_does_not_count(tmp_path, guide):
    t = Talk(tmp_path)
    t.use("c1", "m1", name="Write", file_path=str(tmp_path / "other.md"), content=GUIDE)
    t.result("c1", "File created")
    t.act()
    assert state(guide, t) == "none"


# ---- the file itself ----

def test_a_half_written_last_line_is_left_alone(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m1", GUIDE)
    t.act()
    path = t.save(extra='{"type": "user", "mess')
    assert guide_shown.look(payload(path), {"charts": guide}).guides["charts"].state == "whole"


def test_a_broken_line_in_the_middle_is_unknown(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m1", GUIDE)
    rows = [json.dumps(r) for r in t.rows]
    t.path.write_text(rows[0] + "\nnot json\n" + rows[1] + "\n")
    got = guide_shown.look(payload(t.path), {"charts": guide}).guides["charts"]
    assert got.state == "unknown" and got.reason


def test_a_file_that_grows_while_it_is_read(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m1", GUIDE)
    t.act()
    path = t.save()
    stop = threading.Event()

    def grow():
        with open(path, "a") as f:
            while not stop.is_set():
                f.write(json.dumps({"type": "queue-operation", "operation": "enqueue", "content": "x" * 5000}) + "\n")
                f.flush()
                time.sleep(0.001)

    writer = threading.Thread(target=grow)
    writer.start()
    try:
        states = {guide_shown.look(payload(path), {"charts": guide}).guides["charts"].state for _ in range(30)}
    finally:
        stop.set()
        writer.join()
    assert states == {"whole"}


def test_a_line_of_20_megabytes(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m1", GUIDE)
    t.use("c2", "m2", command="cat big")
    t.result("c2", "y" * 20_000_000)
    t.act()
    assert state(guide, t) == "whole"


def slow_talk(folder):
    """A file with so many lines that reading it back takes longer than the limit a test sets."""
    t = Talk(folder)
    t.read("c1", "m1", GUIDE)
    for _ in range(20_000):
        t.add(type="user", message={"role": "user", "content": "go on " * 20})
    t.act()
    return t


def test_a_look_that_takes_too_long_is_unknown(tmp_path, guide, monkeypatch):
    assert DEFAULT_LIMIT == 0.3
    monkeypatch.setattr(guide_shown, "LIMIT", 0.002)
    got = look(guide, slow_talk(tmp_path)).guides["charts"]
    assert (got.state, got.reason) == ("unknown", "slow")


def test_no_transcript(tmp_path, guide):
    got = guide_shown.look(payload(tmp_path / "none.jsonl"), {"charts": guide}).guides["charts"]
    assert got.state == "unknown" and got.reason
    assert guide_shown.look(payload(""), {"charts": guide}).guides["charts"].state == "unknown"


def test_a_pipe_as_transcript(tmp_path, guide):
    os.mkfifo(tmp_path / "pipe")
    assert guide_shown.look(payload(tmp_path / "pipe"), {"charts": guide}).guides["charts"].state == "unknown"


def test_a_guide_that_cannot_be_read_is_unknown(tmp_path):
    t = Talk(tmp_path)
    t.act()
    got = guide_shown.look(payload(t.save()), {"charts": tmp_path / "gone.md"}).guides["charts"]
    assert got.state == "unknown" and got.reason


# ---- the last act of the same kind ----

def same(name, tool_input, cwd):
    return tool_input.get("command") == "make chart"


def last(guide, talk):
    return guide_shown.look(payload(talk.save()), {"charts": guide}, same=same).last


def earlier(t, ago, error=False, text="done"):
    t.use("c0", "m0", command="make chart", ago=ago)
    t.result("c0", text, error=error, ago=ago)


@pytest.mark.parametrize("minutes, found", [(14, True), (16, False)])
def test_the_last_act_of_the_same_kind_within_15_minutes(tmp_path, guide, minutes, found):
    t = Talk(tmp_path)
    earlier(t, minutes * 60)
    t.act()
    assert (last(guide, t) is not None) is found


def test_the_last_act_is_found_behind_a_compaction(tmp_path, guide):
    t = Talk(tmp_path)
    earlier(t, 300)
    t.compacted()
    t.act()
    assert abs(last(guide, t) - (time.time() - 300)) < 30


def test_a_refused_act_does_not_begin_a_row(tmp_path, guide):
    t = Talk(tmp_path)
    earlier(t, 60, error=True, text="PreToolUse:Bash hook error: Blocked: not yet.")
    t.act()
    assert last(guide, t) is None


def test_an_act_that_ran_and_failed_does_begin_a_row(tmp_path, guide):
    t = Talk(tmp_path)
    earlier(t, 60, error=True, text="Exit code 1")
    t.act()
    assert last(guide, t) is not None


def test_the_act_itself_and_its_own_message_are_not_earlier(tmp_path, guide):
    t = Talk(tmp_path)
    t.use("c0", "m-act", command="make chart")
    t.result("c0", "done")
    t.act(message="m-act")
    assert last(guide, t) is None


def test_the_reading_ends_once_every_guide_is_whole(tmp_path, guide, monkeypatch):
    monkeypatch.setattr(guide_shown, "LIMIT", 0.1)
    t = Talk(tmp_path)
    for _ in range(60_000):                  # far more than can be read within the limit, all of it older than a row
        t.add(ago=3600, type="user", message={"role": "user", "content": "go on " * 20})
    t.read("c1", "m1", GUIDE)
    t.act()
    got = guide_shown.look(payload(t.save()), {"charts": guide}, same=same)
    assert (got.guides["charts"].state, got.last) == ("whole", None)


def test_a_compaction_on_a_branch_that_was_left_does_not_end_the_reading(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m1", GUIDE)
    kept = t.last
    t.compacted()
    t.add(parent=kept, type="user", message={"role": "user", "content": "back to before that"})
    t.act()
    assert state(guide, t) == "whole"


def test_a_call_that_is_not_in_the_file_yet(tmp_path, guide):
    t = Talk(tmp_path)
    t.read("c1", "m1", GUIDE)
    assert state(guide, t) == "unknown"      # the newest message may be the one that holds the act
    t.add(type="assistant", message={"id": "m2", "role": "assistant", "content": [{"type": "text", "text": "now"}]})
    assert state(guide, t) == "whole"


def test_a_branch_that_leads_to_a_line_the_file_lacks_is_unknown(tmp_path, guide):
    t = Talk(tmp_path)
    t.add(parent="gone", type="user", message={"role": "user", "content": "go"})
    t.act()
    assert state(guide, t) == "unknown"


@pytest.mark.parametrize("own_message, expected", [(True, "none"), (False, "whole")])
def test_a_skill_opened_inside_the_message_of_the_act_was_not_read_before_it(tmp_path, guide, own_message, expected):
    t = Talk(tmp_path)
    message = "m-act" if own_message else "m1"
    t.use("c1", message, name="Skill", skill="charts")
    t.add(type="user", isMeta=True, message={"role": "user", "content": "Base directory for this skill: /path/to\n" + GUIDE})
    t.act()
    assert state(guide, t) == expected


def test_a_file_that_shrinks_while_it_is_read_is_unknown(tmp_path, guide, monkeypatch):
    t = slow_talk(tmp_path)
    path = t.save()
    real, calls = os.pread, []

    def shrinking(fd, size, offset):
        got = real(fd, size, offset)
        if not calls:
            os.truncate(path, 10)
        calls.append(offset)
        return got

    monkeypatch.setattr(guide_shown.os, "pread", shrinking)
    got = guide_shown.look(payload(path), {"charts": guide}).guides["charts"]
    assert calls, "the file is read in blocks, so that a shorter file is an error and not a crash"
    assert got.state == "unknown"


def test_a_slow_search_for_the_last_act_keeps_what_was_found(tmp_path, guide, monkeypatch):
    monkeypatch.setattr(guide_shown, "LIMIT", 0.1)
    t = Talk(tmp_path)
    for _ in range(60_000):                  # young lines, so the search for an earlier act goes on into them
        t.add(type="user", message={"role": "user", "content": "go on " * 20})
    t.read("c1", "m1", GUIDE)
    t.act()
    got = guide_shown.look(payload(t.save()), {"charts": guide}, same=same)
    assert got.guides["charts"].state == "whole"


def test_one_long_result_does_not_run_far_past_the_limit(tmp_path, guide, monkeypatch):
    monkeypatch.setattr(guide_shown, "LIMIT", 0.05)
    t = Talk(tmp_path)
    t.use("c1", "m1", command="cat big")
    t.result("c1", "ab\n" * 7_000_000)
    t.act()
    path = t.save()
    began = time.process_time()
    got = guide_shown.look(payload(path), {"charts": guide}).guides["charts"]
    assert (got.state, got.reason) == ("unknown", "slow")
    assert time.process_time() - began < 0.8


@pytest.mark.parametrize("text", [
    "<tool_use_error>Cancelled: parallel tool call errored</tool_use_error>",
    "<tool_use_error>InputValidationError: a parameter is missing</tool_use_error>",
])
def test_a_call_that_never_ran_does_not_begin_a_row(tmp_path, guide, text):
    t = Talk(tmp_path)
    earlier(t, 60, error=True, text=text)
    t.act()
    assert last(guide, t) is None


def test_a_guide_with_a_byte_order_mark_can_be_whole(tmp_path, guide):
    guide.write_text(GUIDE, encoding="utf-8-sig")
    t = Talk(tmp_path)
    t.read("c1", "m1", GUIDE)
    t.act()
    assert state(guide, t) == "whole"


# ---- the header of a skill ----

HEADER = "---\nname: charts\ndescription: How to draw a chart\n---\n"


@pytest.fixture
def skill(tmp_path):
    p = tmp_path / "charts" / "SKILL.md"
    p.parent.mkdir()
    p.write_text(GUIDE)
    return p
BASE = "Base directory for this skill: /path/to\n\n"


def opened_skill(folder, text):
    t = Talk(folder)
    t.add(type="user", isMeta=True, message={"role": "user", "content": [{"type": "text", "text": BASE + text}]})
    t.act()
    return t


def test_an_opened_skill_is_whole_without_the_header(tmp_path, skill):
    skill.write_text(HEADER + GUIDE)
    got = look(skill, opened_skill(tmp_path, GUIDE)).guides["charts"]
    assert (got.state, got.shown, got.needed) == ("whole", len(LINES), len(LINES))


def test_a_body_line_missing_is_still_part(tmp_path, skill):
    skill.write_text(HEADER + GUIDE)
    assert state(skill, opened_skill(tmp_path, GUIDE.replace("\nok\n", "\n"))) == "part"


def test_a_file_read_with_its_header_is_whole(tmp_path, skill):
    skill.write_text(HEADER + GUIDE)
    t = Talk(tmp_path)
    t.read("c1", "m1", numbered(HEADER + GUIDE))
    t.act()
    assert state(skill, t) == "whole"


def test_a_header_that_never_ends_needs_all_its_lines(tmp_path, skill):
    skill.write_text("---\nname: charts\n" + GUIDE)
    got = look(skill, opened_skill(tmp_path, GUIDE)).guides["charts"]
    assert (got.state, got.needed) == ("part", len(LINES) + 2)


def test_a_rule_line_further_down_is_needed(tmp_path, skill):
    skill.write_text(GUIDE + "---\nLabel both ends.\n---\n")
    assert state(skill, opened_skill(tmp_path, GUIDE + "Label both ends.\n")) == "part"


def test_another_file_that_begins_with_a_rule_line_needs_every_line(tmp_path, guide):
    guide.write_text("---\nNever skip the check.\n---\n" + GUIDE)
    t = Talk(tmp_path)
    t.read("c1", "m1", GUIDE)
    t.act()
    assert state(guide, t) == "part"


# ---- a compaction that keeps messages ----

FIRST = "\n".join(GUIDE.split("\n")[:3])
REST = "\n".join(GUIDE.split("\n")[3:])


def keeps(t, uuids, **more):
    """A compaction that keeps these lines, the summary after it, and the walk from the end never meets a kept line."""
    meta = {"preservedMessages": {"anchorUuid": "s", "uuids": uuids, "allUuids": [*uuids, "not-in-the-file"]},
            "preservedSegment": {"headUuid": "h", "anchorUuid": "s", "tailUuid": "t"}}
    t.add(parent=None, type="system", subtype="compact_boundary", compactMetadata=meta, **more)
    t.add(type="user", isCompactSummary=True, message={"role": "user", "content": "the summary"})


def read_lines(t, call, message, text):
    """A read, as the ids of the line of the call and of the line of its result."""
    use = t.use(call, message, name="Read", file_path="/path/to/charts.md")
    return use, t.result(call, text)


def test_a_guide_in_a_kept_message_is_whole(tmp_path, guide):
    t = Talk(tmp_path)
    kept = read_lines(t, "c1", "m1", numbered(GUIDE))
    keeps(t, list(kept))
    t.act()
    assert state(guide, t) == "whole"


@pytest.mark.parametrize("sidechain", [False, True], ids=["a line", "a helper's line"])
def test_a_line_that_is_not_in_the_list_never_counts(tmp_path, guide, sidechain):
    t = Talk(tmp_path)
    first = t.add(type="user", message={"role": "user", "content": "one"})
    t.sidechain = sidechain
    read_lines(t, "c1", "m1", numbered(GUIDE))       # between two kept lines, so the reading does pass it
    t.sidechain = False
    last = t.add(type="user", message={"role": "user", "content": "two"})
    keeps(t, [first, last])
    t.act()
    assert state(guide, t) == "none"


def test_half_in_a_kept_line_and_half_after_the_compaction_is_whole(tmp_path, guide):
    t = Talk(tmp_path)
    kept = read_lines(t, "c1", "m1", FIRST)
    keeps(t, list(kept))
    t.read("c2", "m2", REST)
    t.act()
    assert state(guide, t) == "whole"


def test_a_kept_result_counts_without_its_call(tmp_path, guide):
    t = Talk(tmp_path)
    _, result = read_lines(t, "c1", "m1", GUIDE)
    keeps(t, [result])
    t.act()
    assert state(guide, t) == "whole"


@pytest.mark.parametrize("keep_call, error, expected", [(True, False, "whole"), (True, True, "none"), (False, False, "none")])
def test_what_the_session_wrote_counts_with_the_line_of_its_call(tmp_path, guide, keep_call, error, expected):
    t = Talk(tmp_path)
    use = t.use("c1", "m1", name="Write", file_path=str(guide), content=GUIDE)
    result = t.result("c1", "answer", error=error)
    keeps(t, [use, result] if keep_call else [result])
    t.act()
    assert state(guide, t) == expected


@pytest.mark.parametrize("line", [
    dict(type="attachment", attachment={"type": "invoked_skills", "skills": [{"name": "charts", "content": GUIDE}]}),
    dict(type="user", isMeta=True, message={"role": "user", "content": [{"type": "text", "text": BASE + GUIDE}]}),
], ids=["attachment", "skill"])
def test_attachments_and_opened_skills_in_kept_lines_count(tmp_path, guide, line):
    t = Talk(tmp_path)
    kept = t.add(**line)
    keeps(t, [kept])
    t.act()
    assert state(guide, t) == "whole"


def test_a_kept_id_that_is_not_in_the_file_is_unknown(tmp_path, guide):
    t = Talk(tmp_path)
    t.add(type="user", message={"role": "user", "content": "go"})
    keeps(t, ["gone"])
    t.act()
    got = look(guide, t).guides["charts"]
    assert got.state == "unknown" and got.reason


@pytest.mark.parametrize("meta", [
    {"preservedSegment": {"headUuid": "u2", "anchorUuid": "s", "tailUuid": "u2"}},
    {"preservedMessages": {"anchorUuid": "s"}},
    {"preservedMessages": {"anchorUuid": "s", "uuids": "u2"}},
], ids=["segment only", "no uuids", "no list"])
def test_a_compaction_that_keeps_messages_without_a_list_is_unknown(tmp_path, guide, meta):
    t = Talk(tmp_path)
    t.read("c1", "m1", GUIDE)
    t.add(parent=None, type="system", subtype="compact_boundary", compactMetadata=meta)
    t.act()
    assert state(guide, t) == "unknown"


@pytest.mark.parametrize("newer_keeps", [True, False], ids=["a list without it", "nothing kept"])
def test_only_the_list_of_the_newest_compaction_counts(tmp_path, guide, newer_keeps):
    t = Talk(tmp_path)
    kept = read_lines(t, "c1", "m1", GUIDE)
    keeps(t, list(kept))
    other = t.add(type="user", message={"role": "user", "content": "later"})
    if newer_keeps:
        keeps(t, [other])
    else:
        t.compacted()
    t.act()
    assert state(guide, t) == "none"


def test_the_message_of_the_act_still_does_not_count_after_kept_messages(tmp_path, guide):
    t = Talk(tmp_path)
    kept = t.add(type="user", message={"role": "user", "content": "go"})
    keeps(t, [kept])
    t.read("c1", "m-act", GUIDE)
    t.act(message="m-act")
    assert state(guide, t) == "none"


@pytest.mark.parametrize("meta", [
    {"preservedSegment": {"headUuid": "u2", "anchorUuid": "s", "tailUuid": "u2"}},
    {"preservedMessages": {"anchorUuid": "s"}},
    {"preservedMessages": {"anchorUuid": "s", "uuids": ["u1"]}},
], ids=["segment only", "no uuids", "not in the list"])
def test_a_branch_hanging_on_a_line_nobody_listed_is_unknown(tmp_path, guide, meta):
    t = Talk(tmp_path)
    t.read("c1", "m1", GUIDE)
    tail = t.last
    t.add(parent=None, type="system", subtype="compact_boundary", compactMetadata=meta)
    t.add(parent=tail, type="user", message={"role": "user", "content": "go on"})
    t.act()
    assert state(guide, t) == "unknown"


def test_a_rewind_to_a_kept_line_does_not_count_the_kept_lines_after_it(tmp_path, guide):
    t = Talk(tmp_path)
    first = t.add(type="user", message={"role": "user", "content": "one"})
    use, result = read_lines(t, "c1", "m1", GUIDE)
    keeps(t, [first, use, result])
    t.add(parent=first, type="user", message={"role": "user", "content": "again from there"})
    t.act()
    assert state(guide, t) != "whole"


def test_a_branch_hanging_on_a_kept_line_counts_what_was_kept_up_to_it(tmp_path, guide):
    t = Talk(tmp_path)
    use, result = read_lines(t, "c1", "m1", GUIDE)
    keeps(t, [use, result])
    t.add(parent=result, type="user", message={"role": "user", "content": "go on"})
    t.act()
    assert state(guide, t) == "whole"


@pytest.mark.parametrize("line", [
    dict(type="attachment", attachment={"type": "invoked_skills", "skills": [{"name": "charts", "content": GUIDE}]}),
    dict(type="user", isMeta=True, message={"role": "user", "content": [{"type": "text", "text": BASE + GUIDE}]}),
], ids=["attachment", "skill"])
def test_an_unlisted_attachment_or_skill_between_kept_lines_never_counts(tmp_path, guide, line):
    t = Talk(tmp_path)
    first = t.add(type="user", message={"role": "user", "content": "one"})
    t.add(**line)
    last = t.add(type="user", message={"role": "user", "content": "two"})
    keeps(t, [first, last])
    t.act()
    assert state(guide, t) == "none"


# ---- a guide opened together with other calls in one message ----

def skill_line(t, parent):
    return t.add(parent=parent, type="user", isMeta=True,
                 message={"role": "user", "content": [{"type": "text", "text": BASE + GUIDE}]})


def hook_line(t, parent):
    return t.add(parent=parent, type="attachment",
                 attachment={"type": "hook_additional_context", "hookEvent": "PostToolUse", "content": [GUIDE]})


def plain_attachment(t, parent):
    return t.add(parent=parent, type="attachment", attachment={"type": "todo_reminder", "content": []})


def beside(t, under, skill_first=True, message="m1"):
    """Two calls in one message, as their two lines and the lines of their results. What `under` adds hangs under the
    result of the skill, and the conversation goes on from the result of the other call."""
    names = ["c-skill", "c-other"] if skill_first else ["c-other", "c-skill"]
    first = t.use(names[0], message, command="one")
    second = t.use(names[1], message, command="two")
    line = {names[0]: first, names[1]: second}
    shown = t.result("c-skill", "Launching skill: charts", parent=line["c-skill"])
    under(t, shown)
    # the other result hangs on the later of the two call lines, so that both of them stand on the branch
    t.result("c-other", "done", parent=second)


@pytest.mark.parametrize("skill_first", [True, False], ids=["the skill first", "the skill second"])
@pytest.mark.parametrize("under", [skill_line, hook_line, lambda t, at: skill_line(t, plain_attachment(t, at))],
                         ids=["skill text", "context of a hook", "skill text under an attachment"])
def test_what_hangs_under_a_result_beside_the_branch_counts(tmp_path, guide, under, skill_first):
    t = Talk(tmp_path)
    beside(t, under, skill_first)
    t.act()
    assert state(guide, t) == "whole"


def test_a_skill_opened_beside_the_act_in_its_own_message_was_not_read_before_it(tmp_path, guide):
    t = Talk(tmp_path)
    first = t.use("c-skill", "m-act", name="Skill", skill="charts")
    t.act(message="m-act")
    skill_line(t, t.result("c-skill", "Launching skill: charts", parent=first))
    assert state(guide, t) == "none"


def test_a_skill_under_a_result_whose_call_was_left_does_not_count(tmp_path, guide):
    t = Talk(tmp_path)
    start = t.add(type="user", message={"role": "user", "content": "go"})
    beside(t, skill_line)
    t.add(parent=start, type="user", message={"role": "user", "content": "do it another way"})
    t.act()
    assert state(guide, t) == "none"


def test_a_skill_text_under_another_line_beside_the_branch_does_not_count(tmp_path, guide):
    def under_an_answer(t, at):
        said = t.add(parent=at, type="assistant", message={"id": "m-left", "role": "assistant", "content": []})
        skill_line(t, said)

    t = Talk(tmp_path)
    beside(t, under_an_answer)
    t.act()
    assert state(guide, t) == "none"


def test_a_skill_text_that_a_compaction_does_not_list_never_counts(tmp_path, guide):
    t = Talk(tmp_path)
    use = t.use("c-skill", "m1", name="Skill", skill="charts")
    shown = t.result("c-skill", "Launching skill: charts")
    skill_line(t, shown)
    keeps(t, [use, shown])
    t.act()
    assert state(guide, t) == "none"


@pytest.mark.parametrize("between", [False, True], ids=["after the act", "between two calls of its message"])
def test_what_is_hung_on_an_old_result_later_was_not_read_before_the_act(tmp_path, guide, between):
    t = Talk(tmp_path)
    t.use("c1", "m1", command="one")
    old = t.result("c1", "done")
    if between:
        first = t.use("c2", "m-act", command="two")
        hook_line(t, old)
        t.act(parent=first)
    else:
        t.act()
        hook_line(t, old)
    assert state(guide, t) != "whole"


def test_a_skill_text_written_after_the_act_does_not_count(tmp_path, guide):
    t = Talk(tmp_path)
    first = t.use("c-skill", "m1", name="Skill", skill="charts")
    second = t.use("c-other", "m1", command="two")
    shown = t.result("c-skill", "Launching skill: charts", parent=first)
    other = t.result("c-other", "done", parent=second)
    t.act(parent=other)
    skill_line(t, shown)
    assert state(guide, t) != "whole"


@pytest.mark.parametrize("on_the_call", [False, True], ids=["from the result", "from the call"])
def test_a_skill_text_that_a_new_prompt_went_back_past_does_not_count(tmp_path, guide, on_the_call):
    t = Talk(tmp_path)
    call = t.use("c-skill", "m1", name="Skill", skill="charts")
    shown = t.result("c-skill", "Launching skill: charts")
    skill_line(t, shown)
    t.add(parent=call if on_the_call else shown, type="user", message={"role": "user", "content": "another way"})
    t.act()
    assert state(guide, t) == "none"


@pytest.mark.parametrize("between", [plain_attachment, lambda t, at: t.add(
    parent=at, type="user", isMeta=True, message={"role": "user", "content": "a note"})], ids=["attachment", "isMeta"])
@pytest.mark.parametrize("on_the_call", [False, True], ids=["from the result", "from the call"])
def test_a_prompt_behind_an_added_line_also_leaves_the_side(tmp_path, guide, between, on_the_call):
    t = Talk(tmp_path)
    call = t.use("c-skill", "m1", name="Skill", skill="charts")
    shown = t.result("c-skill", "Launching skill: charts")
    skill_line(t, shown)
    added = between(t, call if on_the_call else shown)
    t.add(parent=added, type="user", message={"role": "user", "content": "another way"})
    t.act()
    assert state(guide, t) == "none"


def test_a_read_that_a_new_prompt_went_back_past_does_not_count(tmp_path, guide):
    t = Talk(tmp_path)
    call = t.use("c1", "m1", name="Read", file_path="/path/to/charts.md")
    t.result("c1", GUIDE)
    t.add(parent=call, type="user", message={"role": "user", "content": "another way"})
    t.act()
    assert state(guide, t) == "none"


@pytest.mark.parametrize("shows", ["the result", "a skill text", "context of a hook"])
def test_parallel_calls_whose_results_end_out_of_order_still_count(tmp_path, guide, shows):
    t = Talk(tmp_path)
    first = t.use("c1", "m1", command="one")
    second = t.use("c2", "m1", command="two")
    got = t.result("c2", GUIDE if shows == "the result" else "done", parent=second)
    if shows == "a skill text":
        skill_line(t, got)
    elif shows == "context of a hook":
        hook_line(t, got)
    t.result("c1", "done", parent=first)        # written last, so the branch goes on here and passes the second call by
    t.act()
    assert state(guide, t) == "whole"


def test_a_call_beside_the_branch_of_a_message_that_was_left_does_not_count(tmp_path, guide):
    t = Talk(tmp_path)
    start = t.add(type="user", message={"role": "user", "content": "go"})
    first = t.use("c1", "m1", command="one")
    second = t.use("c2", "m1", command="two")
    t.result("c2", GUIDE, parent=second)
    t.result("c1", "done", parent=first)
    t.add(parent=start, type="user", message={"role": "user", "content": "another way"})
    t.act()
    assert state(guide, t) == "none"


def test_context_beside_a_result_that_the_next_answer_hangs_on_counts(tmp_path, guide):
    t = Talk(tmp_path)
    t.use("c1", "m1", command="one")
    got = t.result("c1", "done")
    hook_line(t, got)
    t.act(parent=got)
    assert state(guide, t) == "whole"


def test_a_result_that_begins_with_thousands_of_blanks_is_judged_at_once():
    began = time.process_time()
    assert not guide_shown.REFUSED.match(" " * 40_000 + "x")
    assert time.process_time() - began < 0.5
    for text in ("  Error:  Blocked: no", "\n<tool_use_error>\n PreToolUse:Bash hook error", "   Blocked: no"):
        assert guide_shown.REFUSED.match(text)
