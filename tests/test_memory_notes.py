"""memory_notes: large notes found by size and time alone, with the index line that links each."""
from __future__ import annotations

import os
from datetime import date, datetime

import pytest

from claude_ops import memory_notes as mn

NOW = 1_800_000_000.0
DAY = 86_400
HOUR = 3_600


def note(folder, name, size, age_s, text=None):
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / name
    p.write_text(text if text is not None else "x" * size)
    os.utime(p, (NOW - age_s, NOW - age_s))
    return p


def test_a_large_note_written_today_is_found(tmp_path):
    mem = tmp_path / "-home-a-proj" / "memory"
    note(mem, "build-state-2026-11-15.md", 70_000, 3600)
    got = mn.large_notes(tmp_path, now=NOW)
    assert [(n.path.name, n.size, n.label) for n in got] == [("build-state-2026-11-15.md", 70_000, None)]
    assert got[0].folder == mem and got[0].written_at == NOW - 3600


def test_small_or_old_notes_are_not(tmp_path):
    mem = tmp_path / "-home-a-proj" / "memory"
    note(mem, "small.md", 60_000, 60)
    note(mem, "old.md", 200_000, DAY + 60)
    note(mem, "not-markdown.txt", 200_000, 60)
    assert mn.large_notes(tmp_path, now=NOW) == []


def test_largest_first_across_folders(tmp_path):
    note(tmp_path / "-a" / "memory", "a.md", 61_000, 10)
    note(tmp_path / "-b" / "memory", "b.md", 90_000, 10)
    assert [n.path.name for n in mn.large_notes(tmp_path, now=NOW)] == ["b.md", "a.md"]


def test_the_index_line_names_the_note(tmp_path):
    mem = tmp_path / "-p" / "memory"
    note(mem, "build-state-2026-11-15.md", 80_000, 10)
    note(mem, "notes-index.md", 0, 10, "- [builder state, 15 Nov](build-state-2026-11-15.md) read it first\n")
    got = mn.large_notes(tmp_path, index_name="notes-index.md", now=NOW)
    assert [(n.path.name, n.label) for n in got] == [("build-state-2026-11-15.md", "builder state, 15 Nov")]


def test_a_rolled_note_is_left_out(tmp_path):
    mem = tmp_path / "-p" / "memory"
    # rolled into a new dated note: the index links the new one, the old one keeps its history
    note(mem, "build-state-2026-11-01-night.md", 150_000, 600)
    note(mem, "build-state-2026-11-15.md", 4_000, 60)
    # rolled into a note of another name: the index names the old file in its line
    note(mem, "calendar-work-2026-11-03.md", 170_000, 600)
    note(mem, "stats-state-2026-11-15.md", 3_000, 60)
    # never linked, never named, no linked note of its name: still being written by someone
    note(mem, "loose-notes.md", 65_000, 600)
    note(mem, "notes-index.md", 0, 30,
         "- [builder state](build-state-2026-11-15.md) read it\n"
         "- [stats state](stats-state-2026-11-15.md) older history in calendar-work-2026-11-03.md\n")
    # both successors were created 60 s ago, after the old notes' last writes
    got = mn.large_notes(tmp_path, index_name="notes-index.md", now=NOW, birth=lambda p: NOW - 60)
    assert [(n.path.name, n.label) for n in got] == [("loose-notes.md", None)]


def rolled(tmp_path, old_age_s, born_ago=120):
    mem = tmp_path / "-p" / "memory"
    note(mem, "build-state-2026-11-01-night.md", 150_000, old_age_s)
    note(mem, "build-state-2026-11-15.md", 4_000, 30)
    note(mem, "calendar-work-2026-11-03.md", 170_000, old_age_s)
    note(mem, "stats-state-2026-11-15.md", 3_000, 30)
    note(mem, "notes-index.md", 0, 30,
         "- [builder state](build-state-2026-11-15.md) read it\n"
         "- [stats state](stats-state-2026-11-15.md) older history in calendar-work-2026-11-03.md\n")
    born = {"build-state-2026-11-15.md": NOW - born_ago, "stats-state-2026-11-15.md": NOW - born_ago}
    return lambda p: born.get(p.name)


def test_a_rolled_note_still_written_is_reported_with_its_successors_label(tmp_path):
    # written 10 s ago, an hour after its successor was created: a session still appends to it
    birth = rolled(tmp_path, 10, born_ago=HOUR + 10)
    got = mn.large_notes(tmp_path, index_name="notes-index.md", now=NOW, birth=birth)
    assert sorted((n.path.name, n.label) for n in got) == [
        ("build-state-2026-11-01-night.md", "builder state"),
        ("calendar-work-2026-11-03.md", "stats state")]


def test_a_rolled_note_written_before_its_successor_is_left_out(tmp_path):
    birth = rolled(tmp_path, 600)
    assert mn.large_notes(tmp_path, index_name="notes-index.md", now=NOW, birth=birth) == []


def test_a_rolled_note_written_just_after_its_successor_is_left_out(tmp_path):
    # the roll's own closing line: the old note gets a pointer to the new one 16 s after the new one is made
    birth = rolled(tmp_path, 104, born_ago=120)
    assert mn.large_notes(tmp_path, index_name="notes-index.md", now=NOW, birth=birth) == []


def test_a_rolled_note_written_past_the_grace_is_still_appended_to(tmp_path):
    birth = rolled(tmp_path, 10, born_ago=mn.ROLL_GRACE_S + 20)
    got = mn.large_notes(tmp_path, index_name="notes-index.md", now=NOW, birth=birth)
    assert sorted(n.path.name for n in got) == ["build-state-2026-11-01-night.md", "calendar-work-2026-11-03.md"]


def test_without_a_creation_time_a_rolled_note_is_left_out(tmp_path):
    rolled(tmp_path, 10)
    assert mn.large_notes(tmp_path, index_name="notes-index.md", now=NOW, birth=lambda p: None) == []


def test_a_name_counts_only_whole():
    assert mn.names("older history in calendar-work-2026-11-03.md.", "calendar-work-2026-11-03.md")
    assert mn.names("see a.md, and b.md", "a.md")
    assert not mn.names("see data.md", "a.md")
    assert not mn.names("see a.md.bak and xa.md", "a.md")
    assert not mn.names("see a.mdx", "a.md")


def test_a_note_named_inside_a_longer_name_is_not_rolled(tmp_path):
    mem = tmp_path / "-p" / "memory"
    note(mem, "a.md", 70_000, 10)
    note(mem, "data-2026-11-15.md", 1_000, 30)
    note(mem, "notes-index.md", 0, 30, "- [data state](data-2026-11-15.md) built from olddata.md\n")
    got = mn.large_notes(tmp_path, index_name="notes-index.md", now=NOW, birth=lambda p: NOW - 60)
    assert [(n.path.name, n.label) for n in got] == [("a.md", None)]


def test_without_an_index_every_large_note_counts(tmp_path):
    mem = tmp_path / "-p" / "memory"
    note(mem, "build-state-2026-11-01-night.md", 150_000, 600)
    note(mem, "build-state-2026-11-15.md", 61_000, 60)
    got = mn.large_notes(tmp_path, index_name="notes-index.md", now=NOW)
    assert sorted(n.path.name for n in got) == ["build-state-2026-11-01-night.md", "build-state-2026-11-15.md"]


def test_a_large_linked_note_still_counts(tmp_path):
    mem = tmp_path / "-p" / "memory"
    note(mem, "build-state-2026-11-01.md", 300_000, 60)
    note(mem, "notes-index.md", 0, 30, "- [builder state](build-state-2026-11-01.md)\n")
    got = mn.large_notes(tmp_path, index_name="notes-index.md", now=NOW)
    assert [(n.path.name, n.label) for n in got] == [("build-state-2026-11-01.md", "builder state")]


def test_stem_drops_the_date_and_what_follows():
    assert mn.stem("build-state-2026-11-01-night.md") == "build-state"
    assert mn.stem("loose-notes.md") == "loose-notes"


def test_a_missing_projects_folder_gives_nothing(tmp_path):
    assert mn.large_notes(tmp_path / "absent", now=NOW) == []


def history_linked(tmp_path, old_age_s, born_ago=120):
    """A note rolled into a new one whose index line still links it, after the new note's link."""
    mem = tmp_path / "-p" / "memory"
    note(mem, "build-state-2026-11-15c.md", 61_000, old_age_s)
    note(mem, "build-state-2026-11-16.md", 4_000, 30)
    note(mem, "notes-index.md", 0, 30,
         "- [builder state, 16 Nov](build-state-2026-11-16.md) read it first, "
         "older history in [part c](build-state-2026-11-15c.md) and part b\n")
    return lambda p: {"build-state-2026-11-16.md": NOW - born_ago}.get(p.name)


def test_a_note_linked_after_a_lines_first_link_is_rolled(tmp_path):
    birth = history_linked(tmp_path, 600)
    assert mn.large_notes(tmp_path, index_name="notes-index.md", now=NOW, birth=birth) == []


def test_a_history_linked_note_still_written_takes_the_first_links_label(tmp_path):
    birth = history_linked(tmp_path, 10, born_ago=HOUR + 10)
    got = mn.large_notes(tmp_path, index_name="notes-index.md", now=NOW, birth=birth)
    assert [(n.path.name, n.label) for n in got] == [("build-state-2026-11-15c.md", "builder state, 16 Nov")]


def test_the_first_link_of_a_line_is_current_and_later_ones_are_history():
    index = mn.Index({"new.md": "state", "old.md": "part c"},
                     [("- [state](new.md), older in [part c](old.md)", ["new.md", "old.md"])])
    assert mn.successor("new.md", index) is None
    assert mn.successor("old.md", index) == "new.md"


def test_a_folder_reached_through_links_reports_a_note_once(tmp_path):
    projects = tmp_path / "projects"
    mem = projects / "-home-a-proj" / "memory"
    note(mem, "build-state-2026-11-15.md", 70_000, 60)
    (projects / "-home-a-proj-worktree").mkdir()
    (projects / "-home-a-proj-worktree" / "memory").symlink_to(mem)
    (projects / "-home-a-proj-copy").symlink_to(projects / "-home-a-proj")
    got = mn.large_notes(projects, now=NOW)
    assert [(n.path.name, n.folder) for n in got] == [("build-state-2026-11-15.md", mem)]


def test_a_shared_folder_outside_the_projects_is_reported_once_under_its_first_link(tmp_path):
    shared = tmp_path / "shared-memory"
    note(shared, "build-state-2026-11-15.md", 70_000, 60)
    projects = tmp_path / "projects"
    for name in ("-b", "-a"):
        (projects / name).mkdir(parents=True)
        (projects / name / "memory").symlink_to(shared)
    got = mn.large_notes(projects, now=NOW)
    assert [(n.path.name, n.folder) for n in got] == [("build-state-2026-11-15.md", projects / "-a" / "memory")]


def test_memory_folders_lists_each_real_folder_once(tmp_path):
    (tmp_path / "-a" / "memory").mkdir(parents=True)
    (tmp_path / "-b" / "memory").mkdir(parents=True)
    (tmp_path / "-c").mkdir()
    (tmp_path / "-c" / "memory").symlink_to(tmp_path / "-a" / "memory")
    (tmp_path / "-d").mkdir()                     # a project with no memory folder
    assert mn.memory_folders(tmp_path) == [tmp_path / "-a" / "memory", tmp_path / "-b" / "memory"]


def only_a_later_index(tmp_path, old_age_s, born_ago=120):
    """A folder whose only index is MEMORY.md, which links the new note first and the old one later on its line."""
    mem = tmp_path / "-p" / "memory"
    note(mem, "project_in_flight_14nov.md", 73_000, old_age_s)
    note(mem, "project_in_flight_16nov.md", 4_000, 30)
    note(mem, "MEMORY.md", 0, 30,
         "- [project_in_flight_16nov.md](project_in_flight_16nov.md), the 14 to 16 Nov history in "
         "[project_in_flight_14nov.md](project_in_flight_14nov.md)\n")
    return lambda p: {"project_in_flight_16nov.md": NOW - born_ago}.get(p.name)


def test_a_folder_whose_only_index_is_a_later_name_reads_that_index(tmp_path):
    birth = only_a_later_index(tmp_path, 600)
    wanted = ("chat-state-notes.md", "MEMORY.md")
    assert mn.large_notes(tmp_path, index_name=wanted, now=NOW, birth=birth) == []
    # one name only, which this folder does not hold: the rolled note reads as unlinked and is reported
    got = mn.large_notes(tmp_path, index_name="chat-state-notes.md", now=NOW, birth=birth)
    assert [(n.path.name, n.label) for n in got] == [("project_in_flight_14nov.md", None)]


def test_a_rolled_note_still_written_takes_its_label_from_the_later_index_name(tmp_path):
    birth = only_a_later_index(tmp_path, 10, born_ago=HOUR + 10)
    got = mn.large_notes(tmp_path, index_name=["chat-state-notes.md", "MEMORY.md"], now=NOW, birth=birth)
    assert [(n.path.name, n.label) for n in got] == [("project_in_flight_14nov.md", "project_in_flight_16nov.md")]


def test_the_first_index_name_a_folder_holds_is_its_index(tmp_path):
    mem = tmp_path / "-p" / "memory"
    note(mem, "state-a.md", 70_000, 60)
    note(mem, "notes-index.md", 0, 30, "- [chat a state](state-a.md)\n")
    note(mem, "MEMORY.md", 0, 30, "- [memory line](state-a.md)\n")
    got = mn.large_notes(tmp_path, index_name=["notes-index.md", "MEMORY.md"], now=NOW)
    assert [n.label for n in got] == ["chat a state"]
    got = mn.large_notes(tmp_path, index_name=["absent.md", "MEMORY.md"], now=NOW)
    assert [n.label for n in got] == ["memory line"]


def test_a_note_with_an_index_name_is_never_taken_for_a_rolled_note(tmp_path):
    mem = tmp_path / "-p" / "memory"
    note(mem, "MEMORY.md", 70_000, 600)
    note(mem, "state-b.md", 4_000, 30)
    note(mem, "notes-index.md", 0, 30, "- [chat b state](state-b.md), also listed in MEMORY.md\n")
    birth = lambda p: NOW - 120
    got = mn.large_notes(tmp_path, index_name=("notes-index.md", "MEMORY.md"), now=NOW, birth=birth)
    assert [n.path.name for n in got] == ["MEMORY.md"]


def test_index_names_takes_one_name_several_or_none():
    assert mn.index_names("a.md") == ("a.md",)
    assert mn.index_names(["a.md", "", "b.md"]) == ("a.md", "b.md")
    assert mn.index_names(None) == ()
    assert mn.index_names("") == ()


def _index(tmp_path, project, *, lines, width=10, name="MEMORY.md"):
    folder = tmp_path / project / "memory"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("".join(("x" * width) + "\n" for _ in range(lines)))
    return folder


def test_an_index_near_its_byte_cap_is_found_and_one_over_is_marked_over(tmp_path):
    _index(tmp_path, "-near", lines=100, width=204)      # 20,500 bytes, 82 % of 25,000
    _index(tmp_path, "-over", lines=100, width=251)      # 25,200 bytes
    _index(tmp_path, "-fine", lines=100, width=150)      # 15,100 bytes, 100 lines
    got = {i.folder.parent.name: i for i in mn.full_indexes(tmp_path)}
    assert set(got) == {"-near", "-over"}
    assert not got["-near"].over and got["-near"].dimension == "bytes" and got["-near"].size == 20_500
    assert got["-over"].over and round(got["-over"].fraction, 3) == 1.008


def test_an_index_near_its_line_cap_is_found_by_its_lines(tmp_path):
    _index(tmp_path, "-many", lines=161, width=10)        # 1,771 bytes, 161 of 200 lines
    _index(tmp_path, "-just-under", lines=159, width=10)
    (got,) = mn.full_indexes(tmp_path)
    assert got.folder.parent.name == "-many" and got.dimension == "lines" and got.lines == 161
    assert not got.over


def test_the_caps_and_the_index_name_are_the_callers(tmp_path):
    _index(tmp_path, "-a", lines=10, width=99, name="INDEX.md")   # 1,000 bytes
    assert mn.full_indexes(tmp_path) == []
    (got,) = mn.full_indexes(tmp_path, index_name="INDEX.md", max_bytes=1_000, max_lines=50)
    assert got.fraction == 1.0 and not got.over
    (got,) = mn.full_indexes(tmp_path, index_name="INDEX.md", max_bytes=999, max_lines=50)
    assert got.over


def test_a_folder_reached_through_a_link_is_read_once(tmp_path):
    folder = _index(tmp_path, "-real", lines=100, width=251)
    (tmp_path / "-alias").mkdir()
    os.symlink(folder, tmp_path / "-alias" / "memory")
    assert [i.folder.parent.name for i in mn.full_indexes(tmp_path)] == ["-real"]


def test_no_projects_folder_answers_nothing(tmp_path):
    assert mn.full_indexes(tmp_path / "missing") == []


def block(title, kb):
    return f"## {title}\n\n" + ("word " * 200 + "\n") * kb


def moved_text(got):
    """The blocks of every part, without each part's own heading lines."""
    return "".join(p.read_text().split("---\n\n", 1)[1] for p in got.parts)


def test_a_split_moves_the_older_blocks_and_loses_nothing(tmp_path):
    blocks = [block(f"State at 0{i}:00 on 23 December 2026", 8) for i in range(9)]
    p = tmp_path / "build-state.md"
    p.write_text("---\nname: build-state\n---\n\nOnly what is open.\n\n" + "".join(blocks))
    before = p.stat().st_size
    got = mn.split_note(p)
    text = p.read_text()
    assert text.startswith("---\nname: build-state\n---\n\nOnly what is open.\n\nOlder blocks of this note are in [build-state-part-1]")
    assert text.endswith(blocks[-1]) and got.before == before and got.after == p.stat().st_size < 21_000
    kept = text.split("look something up.\n\n", 1)[1]
    assert moved_text(got) + kept == "".join(blocks)
    assert len(got.parts) > 1 and all(q.stat().st_size < mn.PART_BYTES + 500 for q in got.parts)
    assert got.moved == [f"State at 0{i}:00 on 23 December 2026" for i in range(len(got.moved))]


TODAY = date(2026, 12, 25)


def headings(p):
    return [ln[3:] for ln in p.read_text().splitlines() if ln.startswith("## ")]


def on(p, *when):
    """Give the note the day it was last written, which decides the year of a heading without one."""
    at = datetime(*when).timestamp()
    os.utime(p, (at, at))
    return p


def test_each_block_goes_by_its_own_date_and_not_by_the_end_it_stands_at(tmp_path):
    p = tmp_path / "n.md"
    titles = ["24 Dec 19:42, the ovens", "24 Dec 18:10, flour", "24 Dec 16:00, yeast", "24 Dec 15:20, salt",
              "24 Dec 14:05, water", "24 Dec 13:00, trays", "24 Dec 12:13, the shop", "What to keep in mind",
              "24 Dec 22:53, the van", "25 Dec 00:02, the order"]
    p.write_text("".join(block(t, 6) for t in titles))
    got = mn.split_note(on(p, 2026, 12, 25, 0, 3))
    assert headings(p) == ["24 Dec 19:42, the ovens", "What to keep in mind", "24 Dec 22:53, the van",
                           "25 Dec 00:02, the order"]
    assert got.moved == titles[6:0:-1]


def test_blocks_without_a_date_never_move(tmp_path):
    p = tmp_path / "n.md"
    titles = ["Mistakes to keep in mind", "My open items", "State on 23 December 2026 at 22.31", "23 December 2026, 9:05",
              "6 decisions I made", "How 3 marked files may move"]
    p.write_text("".join(block(t, 15) for t in titles))
    got = mn.split_note(on(p, 2026, 12, 24))
    assert got.moved == ["23 December 2026, 9:05"]
    assert headings(p) == [t for t in titles if t not in got.moved]
    assert got.after > mn.PART_BYTES                              # still long, and the caller is told so
    assert mn.movable_bytes(p) == 0 and mn.split_note(p) is None


@pytest.mark.parametrize("heading, at", [
    ("State at 20:46 on 23 December 2026 (after 20:02)", (2026, 12, 23, 20, 46)),
    ("24 Dec, 22.31", (2026, 12, 24, 22, 31)),
    ("Written 2026-12-24 at 07:18", (2026, 12, 24, 7, 18)),
    ("STATE AT 23:45, 23 NOV", (2026, 11, 23, 23, 45)),
    ("Dec 24, 2026, 6:05", (2026, 12, 24, 6, 5)),
    ("30 Dec, 10:00", (2025, 12, 30, 10, 0)),
])
def test_a_heading_says_when(heading, at):
    assert mn.heading_time(f"## {heading}\ntext 1 Jan 2020 at 01:01\n", TODAY) == (datetime(*at),) * 2


@pytest.mark.parametrize("heading", ["6 decisions", "3 marked files", "3 may stay", "31 February", "written at 14:06",
                                     "What to keep"])
def test_a_heading_without_a_day_says_nothing(heading):
    assert mn.heading_time(f"## {heading}\n", TODAY) is None


@pytest.mark.parametrize("heading", ["24 Dec, version 2.1.337", "24 Dec, 12.50% done", "24 Dec 2026"])
def test_a_number_that_is_no_clock_leaves_the_whole_day(heading):
    assert mn.heading_time(f"## {heading}\n", TODAY) == (datetime(2026, 12, 24), datetime(2026, 12, 24, 23, 59))


def test_a_day_without_a_clock_keeps_both_blocks_that_can_be_the_newest():
    blocks = [block(t, 20) for t in ("24 Dec", "24 Dec 23:50", "24 Dec 08:00", "23 Dec")]
    assert mn.older_blocks(blocks, TODAY) == [3, 2]


def test_of_blocks_that_can_all_be_the_newest_none_moves():
    assert mn.older_blocks([block(t, 20) for t in ("24 Dec, ovens", "24 Dec, flour", "23 Dec")], TODAY) == [2]
    assert mn.older_blocks([block(t, 20) for t in ("24 Dec 23:5x", "24 Dec 23:52", "24 Dec 23:4x", "24 Dec 23:41")],
                           TODAY) == [3, 2]


def test_a_link_is_followed_and_stays_a_link(tmp_path):
    real = tmp_path / "real" / "n.md"
    real.parent.mkdir()
    real.write_text("".join(block(f"{d} Dec 2026", 9) for d in (1, 2, 3, 4)))
    link = tmp_path / "n.md"
    link.symlink_to(real)
    got = mn.split_note(link)
    assert link.is_symlink() and link.read_text() == real.read_text()
    assert got.path == real.resolve() and all(q.parent == real.parent.resolve() for q in got.parts)


def test_a_second_split_makes_new_parts_and_leaves_the_first_alone(tmp_path):
    p = tmp_path / "n.md"
    p.write_text("".join(block(f"{d} Dec", 9) for d in (1, 2, 3)))
    first = mn.split_note(p).parts
    kept = first[0].read_bytes()
    p.write_text(p.read_text() + "".join(block(f"{d} Dec", 9) for d in (4, 5, 6)))
    second = mn.split_note(p).parts
    assert not set(first) & set(second) and first[0].read_bytes() == kept
    assert all(q.name in p.read_text() for q in first + second)


def test_nothing_to_move_leaves_the_note(tmp_path):
    for text in ("no blocks " * 9_000, block("only one", 60), "a\n" + block("x", 1) + block("y", 1)):
        p = tmp_path / "n.md"
        p.write_text(text)
        assert mn.split_note(p) is None and p.read_text() == text
    assert [q.name for q in tmp_path.iterdir()] == ["n.md"]


def test_a_note_written_while_it_is_split_is_left_as_it_is(tmp_path, monkeypatch):
    p = tmp_path / "n.md"
    p.write_text("".join(block(f"{d} Dec", 9) for d in (1, 2, 3, 4)))
    chmod = os.chmod

    def written_meanwhile(path, mode):
        chmod(path, mode)
        p.write_text(p.read_text() + "a late line\n")
        os.utime(p, ns=(1, 1))

    monkeypatch.setattr(mn.os, "chmod", written_meanwhile)
    with pytest.raises(RuntimeError, match="changed while it was split"):
        mn.split_note(p)
    assert p.read_text().endswith("a late line\n") and [q.name for q in tmp_path.iterdir()] == ["n.md"]


def test_bytes_that_are_not_text_survive(tmp_path):
    p = tmp_path / "n.md"
    raw = (block("1 Dec", 9) + block("2 Dec", 9) + block("3 Dec", 9)).encode().replace(b"word", b"w\xffrd", 1)
    p.write_bytes(raw)
    got = mn.split_note(p)
    assert b"w\xffrd" in got.parts[0].read_bytes()
