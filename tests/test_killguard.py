"""The shared pre-kill check. Only throwaway children started by the test are ever signalled."""
import os
import signal
import subprocess
import sys
import time

import pytest

from claude_ops import killguard


@pytest.mark.parametrize("targets", [[1], [0], [-1], [-4242], [True], ["12"], [11, 12, 13, 14], [5, 1]])
def test_refused(targets):
    assert killguard.check(targets)
    with pytest.raises(killguard.Refused):
        killguard.require(targets)


@pytest.mark.parametrize("targets", [[], [4242], [11, 12, 13]])
def test_allowed(targets):
    assert killguard.check(targets) is None


def test_a_group_the_caller_started_is_allowed():
    assert killguard.check([-4242], own_groups=[4242]) is None
    assert killguard.check([-4243], own_groups=[4242])


def test_pid_one_and_everything_stay_refused_whatever_the_caller_owns():
    assert killguard.check([-1], own_groups=[1])
    assert killguard.check([1], own_groups=[1])


def test_the_limit_is_a_parameter():
    assert killguard.check([11, 12, 13, 14], max_targets=4) is None
    assert killguard.check([11, 12], max_targets=1)


def test_kill_checks_before_sending():
    sent = []
    with pytest.raises(killguard.Refused):
        killguard.kill([4242, 1], send=lambda p, s: sent.append(p))
    assert sent == []
    killguard.kill([4242, 4243], signal.SIGTERM, send=lambda p, s: sent.append((p, s)))
    assert sent == [(4242, signal.SIGTERM), (4243, signal.SIGTERM)]


def test_kill_ends_a_throwaway_child():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    killguard.kill([child.pid])
    assert child.wait(timeout=10) == -signal.SIGTERM


def test_command_line_exit_codes(capsys):
    assert killguard.main(["4242", "4243"]) == 0
    assert killguard.main(["-1"]) == 2
    assert capsys.readouterr().err.startswith("Blocked:")
    assert killguard.main(["--own-group", "7", "--", "-7"]) == 0
    assert killguard.main(["--max", "1", "11", "12"]) == 2
    assert killguard.main(["abc"]) == 2


TABLE = {                         # pid: (ppid, pgid, command)
    10: (1, 10, "/usr/bin/claude"),
    11: (10, 10, "python3 -m claude_ops.hooks.chain"),
    20: (10, 20, "zsh -c run_tests.sh"),
    21: (20, 20, "pytest"),
    22: (21, 22, "sleep 100"),
    30: (1, 30, "/usr/bin/claude"),
    31: (30, 31, "zsh -c other"),
    40: (1, 40, "sshd"),
}


def test_the_session_root_is_the_nearest_claude_ancestor():
    assert killguard.session_root(TABLE, start=11) == 10
    assert killguard.session_root(TABLE, start=40) is None


def test_started_groups_are_those_of_descendants_of_the_session():
    assert killguard.started_groups(TABLE, root=10) == {20, 22}
    assert killguard.started_groups(TABLE, root=30) == {31}


def test_started_groups_without_a_session_is_empty():
    assert killguard.started_groups({40: (1, 40, "sshd")}) == set()


# --- groups a detached command leads --------------------------------------------------------------

def _starts(table):
    return lambda pid: table.get(pid)


#: these sessions name no conversation, so each test says so rather than asking the real machine
NO_CONV = lambda _pid: None   # noqa: E731


def test_a_recorded_group_is_known_while_its_leader_is_the_process_that_started(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    starts = {500: "Mon Jan  1 10:00:00 2024", 9001: "Mon Jan  1 10:05:00 2024"}
    assert killguard.record_group(9001, 500, start_of=_starts(starts), conv_of=NO_CONV)
    assert killguard.recorded_groups(500, start_of=_starts(starts), conv_of=NO_CONV) == {9001}
    mine = killguard.recorded_groups(500, start_of=_starts(starts), conv_of=NO_CONV)
    assert killguard.check([-9001], own_groups=mine) is None


def test_a_reused_pid_does_not_inherit_the_allowance(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    starts = {500: "Mon Jan  1 10:00:00 2024", 9001: "Mon Jan  1 10:05:00 2024"}
    killguard.record_group(9001, 500, start_of=_starts(starts), conv_of=NO_CONV)
    starts[9001] = "Tue Jan  2 08:00:00 2024"          # the pid now belongs to another process
    assert killguard.recorded_groups(500, start_of=_starts(starts), conv_of=NO_CONV) == set()
    del starts[9001]                                    # and a group whose leader is gone
    assert killguard.recorded_groups(500, start_of=_starts(starts), conv_of=NO_CONV) == set()


def test_another_session_does_not_see_the_group(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    starts = {500: "t500", 600: "t600", 9001: "t9001"}
    killguard.record_group(9001, 500, start_of=_starts(starts), conv_of=NO_CONV)
    assert killguard.recorded_groups(600, start_of=_starts(starts), conv_of=NO_CONV) == set()
    # the same pid number with another start time is a different session
    starts[500] = "t500-later"
    assert killguard.recorded_groups(500, start_of=_starts(starts), conv_of=NO_CONV) == set()


def test_nothing_is_recorded_without_a_session_or_a_leader(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    assert not killguard.record_group(9001, None, table={}, start_of=_starts({9001: "t"}))
    assert not killguard.record_group(9001, 500, start_of=_starts({500: "t"}))
    assert not list(tmp_path.rglob("*.json"))


def test_a_group_that_ended_is_dropped_from_the_file_when_another_is_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    starts = {500: "t500", 9001: "a", 9002: "b"}
    killguard.record_group(9001, 500, start_of=_starts(starts), conv_of=NO_CONV)
    del starts[9001]
    killguard.record_group(9002, 500, start_of=_starts(starts), conv_of=NO_CONV)
    (path,) = tmp_path.rglob("*.json")
    assert [r["group"] for r in __import__("json").loads(path.read_text())] == [9002]


# --- the record follows the conversation, not the process -----------------------------------------

def _conv(table):
    return lambda pid: table.get(pid)


def test_a_restart_into_the_same_conversation_keeps_the_groups_it_started(tmp_path, monkeypatch):
    """The fault this change fixes. keep_current ends the Claude Code process and starts the SAME
    conversation again, so the pid and the start time both change. A record filed under the process
    is never read after that, and the chat is refused the group it started itself."""
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    talk = "0d0e0f10-1111-4222-8333-444455556666"
    starts = {500: "Mon Jan  1 10:00:00 2024", 9001: "Mon Jan  1 10:05:00 2024"}
    assert killguard.record_group(9001, 500, start_of=_starts(starts), conv_of=_conv({500: talk}))
    # the restart: a new process, a new start time, the same conversation
    starts[700] = "Mon Jan  1 11:30:00 2024"
    del starts[500]
    assert killguard.recorded_groups(700, start_of=_starts(starts), conv_of=_conv({700: talk})) == {9001}
    assert killguard.check([-9001], own_groups=killguard.recorded_groups(
        700, start_of=_starts(starts), conv_of=_conv({700: talk}))) is None


def test_another_conversation_still_does_not_see_the_group(tmp_path, monkeypatch):
    """NEAR MISS, and it must pass on both trees. Keying by conversation must not let any other
    session reach the group: a different conversation, and a session naming none, both see nothing."""
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    mine, theirs = "0d0e0f10-1111-4222-8333-444455556666", "0d0e0f10-1111-4222-8333-999988887777"
    starts = {500: "t500", 700: "t700", 9001: "t9001"}
    killguard.record_group(9001, 500, start_of=_starts(starts), conv_of=_conv({500: mine}))
    assert killguard.recorded_groups(700, start_of=_starts(starts), conv_of=_conv({700: theirs})) == set()
    assert killguard.recorded_groups(700, start_of=_starts(starts), conv_of=NO_CONV) == set()


def test_the_first_life_is_still_read_until_the_process_goes(tmp_path, monkeypatch):
    """A chat records under its process while it names no conversation, and must still find that
    record once it has one, as long as it is the same process."""
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    talk = "0d0e0f10-1111-4222-8333-444455556666"
    starts = {500: "t500", 9001: "t9001"}
    killguard.record_group(9001, 500, start_of=_starts(starts), conv_of=NO_CONV)
    assert killguard.recorded_groups(500, start_of=_starts(starts), conv_of=_conv({500: talk})) == {9001}


def test_only_a_claude_program_can_be_a_session(tmp_path):
    """NEAR MISS for the borrowing worry. The root is found by the PROGRAM a process runs, so a
    script that names --resume with somebody's conversation id in its own arguments is not a session
    and can never supply the key."""
    assert killguard._is_claude("/usr/local/bin/claude --resume 0d0e0f10-1111-4222-8333-444455556666")
    assert not killguard._is_claude("/bin/bash -c claude --resume 0d0e0f10-1111-4222-8333-444455556666")
    assert not killguard._is_claude("python3 run.py --resume 0d0e0f10-1111-4222-8333-444455556666")
    # and session_root walks past such a process to the real one above it
    table = {10: (1, 10, "/usr/local/bin/claude --resume 0d0e0f10-1111-4222-8333-444455556666"),
             20: (10, 20, "/bin/bash -c ./job.sh --resume 0d0e0f10-1111-4222-8333-999988887777"),
             30: (20, 30, "python3 job.py")}
    assert killguard.session_root(table, start=30) == 10


# --- the sweep ------------------------------------------------------------------------------------

def _sweep_setup(tmp_path, monkeypatch, convs):
    import claude_ops.config as cfg
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(cfg, "owned_conversations", lambda pids, env=None: convs)
    folder = tmp_path / "detached-groups"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def test_the_sweep_removes_only_what_is_both_gone_and_old(tmp_path, monkeypatch):
    talk = "0d0e0f10-1111-4222-8333-444455556666"
    folder = _sweep_setup(tmp_path, monkeypatch, {10: talk})
    old, fresh = 0.0, 10 * 86400.0          # "now" is 10 days
    for name, when in [("conv-" + talk + ".json", old),        # live conversation, old: KEPT
                       ("conv-0d0e0f10-1111-4222-8333-999988887777.json", old),   # gone, old: GOES
                       ("conv-0d0e0f10-1111-4222-8333-555566667777.json", fresh), # gone, fresh: KEPT
                       ("4242-Mon-Jan-1-10-00-00-2024.json", old),                # gone, old: GOES
                       ("not-a-record.txt", old)]:                                # not ours: KEPT
        f = folder / name
        f.write_text("[]")
        os.utime(f, (when, when))
    table = {10: (1, 10, "/usr/local/bin/claude --resume " + talk)}
    removed = killguard.sweep(table=table, now=10 * 86400.0, keep_days=7.0,
                              start_of=_starts({10: "t10"}))
    assert removed == 2
    assert sorted(p.name for p in folder.iterdir()) == [
        "conv-" + talk + ".json",                              # the live conversation, however old
        "conv-0d0e0f10-1111-4222-8333-555566667777.json",      # gone, but not yet old enough
        "not-a-record.txt"]                                    # not a record of ours at all


def test_the_sweep_keeps_a_live_session_filed_under_its_process(tmp_path, monkeypatch):
    folder = _sweep_setup(tmp_path, monkeypatch, {})
    f = folder / "10-t10.json"
    f.write_text("[]")
    os.utime(f, (0.0, 0.0))
    table = {10: (1, 10, "/usr/local/bin/claude")}
    assert killguard.sweep(table=table, now=10 * 86400.0, keep_days=7.0, start_of=_starts({10: "t10"})) == 0
    assert f.exists()


def test_an_unreadable_machine_removes_nothing(tmp_path, monkeypatch):
    """⛔ A ps that fails must never look like every session having gone, which would drop live
    chats' records and make them refuse to stop their own jobs."""
    folder = _sweep_setup(tmp_path, monkeypatch, {})
    f = folder / "4242-Mon-Jan-1-10-00-00-2024.json"
    f.write_text("[]")
    os.utime(f, (0.0, 0.0))
    assert killguard.sweep(table={}, now=10 * 86400.0, keep_days=7.0, start_of=_starts({})) == 0
    import claude_ops.config as cfg
    monkeypatch.setattr(cfg, "owned_conversations", lambda pids, env=None: None)   # ps unreadable
    table = {10: (1, 10, "/usr/local/bin/claude")}
    assert killguard.sweep(table=table, now=10 * 86400.0, keep_days=7.0, start_of=_starts({10: "t10"})) == 0
    assert f.exists()


def test_the_default_path_reads_the_conversation_from_the_process(tmp_path, monkeypatch):
    """⭐ The WIRING, not the helper. Nothing is injected here but the machine readings themselves,
    so this fails if _session_file ever stops asking config.resume_ids. A helper test would pass
    with the wiring cut."""
    import claude_ops.config as cfg
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    talk = "0d0e0f10-1111-4222-8333-444455556666"
    monkeypatch.setattr(cfg, "_command_lines",
                        lambda pids, env=None: {p: f"/usr/local/bin/claude --resume {talk}" for p in pids})
    starts = {500: "t500", 700: "t700", 9001: "t9001"}
    assert killguard.record_group(9001, 500, start_of=_starts(starts))
    assert killguard.recorded_groups(700, start_of=_starts(starts)) == {9001}


def test_a_fork_and_its_parent_do_not_share_an_allowance(tmp_path, monkeypatch):
    """⛔ NEAR MISS, and the reason the key is not simply the resumed id. A session started as
    `claude --resume <id> --fork-session` carries its PARENT's conversation on its command line. If
    that counted as the fork's own, a fork and its parent would file under one name and each could
    stop the other's detached jobs, which is the one thing this guard exists to prevent."""
    import claude_ops.config as cfg
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    talk = "0d0e0f10-1111-4222-8333-444455556666"
    parent, fork = 500, 700
    lines = {parent: f"/usr/local/bin/claude --resume {talk}",
             fork: f"/usr/local/bin/claude --resume {talk} --fork-session"}
    monkeypatch.setattr(cfg, "_command_lines", lambda pids, env=None: {p: lines[p] for p in pids if p in lines})
    # the parent owns the conversation, the fork owns none
    assert cfg.owned_conversations([parent, fork]) == {parent: talk}
    # and resume_ids still answers the other question, which conversation each was STARTED for
    assert cfg.resume_ids([parent, fork]) == {parent: talk, fork: talk}
    starts = {parent: "t500", fork: "t700", 9001: "t9001", 9002: "t9002"}
    killguard.record_group(9001, parent, start_of=_starts(starts))
    killguard.record_group(9002, fork, start_of=_starts(starts))
    assert killguard.recorded_groups(parent, start_of=_starts(starts)) == {9001}
    assert killguard.recorded_groups(fork, start_of=_starts(starts)) == {9002}
    # neither may signal the other's group
    assert killguard.check([-9002], own_groups=killguard.recorded_groups(parent, start_of=_starts(starts)))
    assert killguard.check([-9001], own_groups=killguard.recorded_groups(fork, start_of=_starts(starts)))


def test_recording_a_group_sweeps_at_most_once_a_day(tmp_path, monkeypatch):
    """⭐ THE WIRING. A sweep nothing calls cleans nothing, so this asserts that recording a group
    runs it, and that a second record straight after does not run it again."""
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    ran = []
    monkeypatch.setattr(killguard, "sweep", lambda **kw: ran.append(kw.get("now")) or 0)
    starts = {500: "t500", 9001: "t9001", 9002: "t9002"}
    killguard.record_group(9001, 500, start_of=_starts(starts), conv_of=NO_CONV)
    assert len(ran) == 1, "recording a group must run the sweep"
    killguard.record_group(9002, 500, start_of=_starts(starts), conv_of=NO_CONV)
    assert len(ran) == 1, "and must not run it again the same day"
    # a day later it runs again
    stamp = tmp_path / "detached-groups" / ".swept"
    os.utime(stamp, (0.0, 0.0))
    killguard.record_group(9002, 500, start_of=_starts(starts), conv_of=NO_CONV)
    assert len(ran) == 2


def test_the_sweep_stamp_is_not_itself_a_record(tmp_path, monkeypatch):
    """NEAR MISS. The stamp lives in the same folder, so the sweep must not read or remove it."""
    folder = _sweep_setup(tmp_path, monkeypatch, {})
    stamp = folder / ".swept"
    stamp.write_text("")
    os.utime(stamp, (0.0, 0.0))
    killguard.sweep(table={10: (1, 10, "/usr/local/bin/claude")}, now=10 * 86400.0, keep_days=7.0,
                    start_of=_starts({10: "t10"}))
    assert stamp.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="libproc is macOS")
def test_the_tree_is_the_one_ps_prints_and_starts_nothing(monkeypatch):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)  # tree-test-marker"], start_new_session=True)
    ended = subprocess.Popen(["/usr/bin/true"])     # not waited for, so it stays in the table as ps lists it
    try:
        time.sleep(0.3)
        out = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,pgid="], capture_output=True, text=True, check=True).stdout
        ps = {int(a): (int(b), int(c)) for a, b, c in (ln.split() for ln in out.splitlines())}
        with monkeypatch.context() as m:
            m.setattr(killguard.subprocess, "run", None)     # a reader that starts a process fails here
            tree = killguard.process_table(commands=False)
            said, gone = killguard.command(child.pid), killguard.command(ended.pid)
            assert killguard.command(child.pid, {child.pid: (1, 1, "from the row")}) == "from the row"
    finally:
        child.kill()
        child.wait()
        ended.wait()
    assert tree[child.pid] == (os.getpid(), child.pid, "") and tree[ended.pid][0] == os.getpid()
    assert tree[1][0] == 0, "another user's process is in it"
    both = set(ps) & set(tree)
    assert len(both) > 0.8 * len(ps) and sum(tree[p][:2] != ps[p] for p in both) <= 3
    assert said.startswith(sys.executable) or "tree-test-marker" in said
    assert said.endswith("# tree-test-marker") and gone == ""


def test_the_tree_falls_back_to_ps_where_there_is_no_libproc(monkeypatch):
    monkeypatch.setattr(killguard, "_kernel_table", lambda commands: None)
    row = killguard.process_table(commands=False)[os.getpid()]
    assert row[0] == os.getppid() and row[2], "a list from ps has the commands too"


def test_a_session_is_found_when_the_table_holds_no_commands(monkeypatch):
    monkeypatch.setattr(killguard, "command", lambda pid, table=None: "claude --resume x" if pid == 10 else "zsh")
    tree = {pid: (row[0], row[1], "") for pid, row in TABLE.items()}
    assert killguard.session_root(tree, start=11) == 10
