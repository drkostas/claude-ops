"""The wide-kill hook: wide signals are refused, narrow ones are not.

Nothing here signals a process or reads the real process table. The processes `pgrep` would list
are a fake, and the one test that sends a signal starts its own child.
"""
import errno
import io
import json
import subprocess
import sys
import time

import pytest

from claude_ops.hooks import wide_kill as hook

CFG = {"protected": {"names": ["sshd", "tailscaled"], "labels": ["com.example.tunnel"],
                     "paths": ["/usr/sbin/sshd"]}}


def fake(lines=None):
    seen = []

    def resolve(args):
        seen.append(args)
        return lines

    resolve.seen = seen
    return resolve


def run(command, lines=(), cfg=CFG, groups=()):
    return hook.check({"tool_name": "Bash", "tool_input": {"command": command}}, cfg, fake(list(lines)),
                      lambda: set(groups))


@pytest.mark.parametrize("command", [
    "kill -1", "kill -9 -1", "kill 0", "kill -TERM 0", "kill 1", "kill -- -1234", "kill -9 -4321",
    "kill -- -$PGID", "kill -9 1 2", "kill 1 2 3 4", "kill $a $b $c $d",
    "killall node", "killall5", "sudo killall -9 Finder", "skill -u me",
    "pkill -u me", "pkill -9 -U 501", "pkill -v keepme",
    "xargs killall", "echo x | xargs -n1 killall",
    "bash -c 'kill -1'", "sh -c \"cd /tmp && kill 0\"", "eval 'killall node'",
    "echo $(kill -1)",
])
def test_structural_refusals(command):
    assert run(command)


@pytest.mark.parametrize("command", [
    "kill 4242", "kill -TERM $!", "kill -9 4242 4243 4244", "kill -0 4242", "kill -s TERM 4242",
    "kill -l", "kill -- 4242", "kill -TERM -$!", "sudo kill 4242",
    "lsof -ti:4321 | xargs kill", "lsof -ti:4321 | xargs -r kill -9", "kill $(lsof -ti:3000)",
    "kill $(cat app.pid)", "echo killed", "git commit -m 'kill -1 is refused now'",
    "ls | xargs echo", "grep -r skill docs", "ps -p 4242 -o pid= | xargs kill",
])
def test_narrow_kills_are_allowed(command):
    assert run(command) is None


def test_pattern_matching_a_protected_name_is_refused_without_reading_processes():
    resolve = fake([])
    cmd = "pkill -f ssh"
    assert hook.check({"tool_name": "Bash", "tool_input": {"command": cmd}}, CFG, resolve)
    assert not resolve.seen


@pytest.mark.parametrize("command", [
    "pkill -f sshd zzzqqq", "pkill -f zzzqqq sshd", "pkill sshd -f zzzqqq", "pkill zzzqqq sshd zzzqqq", "pkill -x zzzqqq sshd",
    "pkill -f -- zzzqqq sshd", "pkill -f -- sshd zzzqqq", "pkill -d , sshd", "pkill -c sshd", "pkill -g 5 sshd zzzqqq",
    "pgrep -f sshd zzzqqq | xargs kill", "kill $(pgrep -f sshd zzzqqq)", "pkill -TERM -f sshd zzzqqq", "pkill -f zzzqqq com.example.tunnel",
    "pkill -fv zzzqqq", "pkill -vf zzzqqq", "pkill -fu me zzzqqq", "pkill -ume zzzqqq", "pkill -fU 501 zzzqqq",
])
def test_every_pattern_and_every_option_written_together_counts(command):
    assert run(command), command


@pytest.mark.parametrize("command", [
    "pkill -f zzzqqq", "pkill -P 4242 zzzqqq", "pkill -t sshd zzzqqq", "pkill -F /x/sshd.pid", "pkill -F /x/sshd.pid zzzqqq",
    "pkill -fP 4242 zzzqqq", "pkill -g 5 zzzqqq", "pkill -tsshd zzzqqq", "pkill -ft sshd zzzqqq", "pkill -f zzzqqq yyyqqq", "pkill -f -- zzzqqq",
    "pgrep -d sshd zzzqqq | xargs kill", "pkill --pidfile /x/sshd.pid zzzqqq", "pkill --signal TERM zzzqqq", "pkill -9 zzzqqq",
])
def test_one_pattern_and_the_value_of_an_option_is_one_pattern(command):
    assert run(command) is None, command


def test_the_refusal_names_the_pattern_that_reaches():
    assert "the pattern 'sshd' matches" in run("pkill -f sshd zzzqqq")
    assert "'zzz' or 'yyy' would reach" in run("pkill -f zzz yyy", ["/usr/sbin/sshd -D"])


def test_exact_pattern_must_equal_the_name():
    assert run("pkill -x ssh") is None
    assert run("pkill -x sshd")


def test_pattern_reaching_a_protected_process_is_refused():
    why = run("pkill -f 'web --port 80'", ["/opt/web --port 80", "/usr/sbin/sshd -D"])
    assert "sshd" in why or "/usr/sbin/sshd" in why


def test_pattern_reaching_a_protected_label_is_refused():
    assert run("pkill -f tunnel-agent", ["/x/tunnel-agent --label com.example.tunnel"])


def test_pattern_matching_many_processes_is_refused():
    lines = [f"/usr/bin/worker {i}" for i in range(5)]
    assert "5 processes" in run("pkill -f worker", lines)
    assert run("pkill -f worker", lines[:3]) is None


def test_an_unreadable_process_table_does_not_refuse():
    assert hook.check({"tool_name": "Bash", "tool_input": {"command": "pkill -f worker"}}, CFG, fake(None)) is None


def test_pgrep_piped_into_kill_is_a_pattern_kill():
    lines = [f"/usr/bin/worker {i}" for i in range(5)]
    assert run("pgrep -f worker | xargs kill", lines)
    assert run("kill $(pgrep -f worker)", lines)
    assert run('kill -9 "$(pgrep -f worker)"', lines)
    assert run("for p in $(pgrep -f worker); do kill $p; done", lines)
    assert run("pgrep -f worker | xargs kill", lines[:1]) is None
    assert run("kill $(pgrep -f worker)", lines[:1]) is None


def test_pgrep_without_a_kill_is_left_alone():
    lines = [f"/usr/bin/worker {i}" for i in range(9)]
    assert run("pgrep -f worker", lines) is None
    assert run("echo $(pgrep -f worker)", lines) is None


def test_ps_listing_is_read_through_its_grep_pattern():
    many = [f"/usr/bin/worker {i}" for i in range(5)]
    assert run("ps aux | grep worker | grep -v grep | awk '{print $2}' | xargs kill", many)
    assert run("kill $(ps aux | grep worker | awk '{print $2}')", many)
    assert run("ps aux | grep worker | awk '{print $2}' | xargs kill", many[:2]) is None
    assert run("ps -eo pid,command | grep sshd | awk '{print $1}' | xargs kill", ["/usr/sbin/sshd -D"])


def test_ps_listing_with_no_pattern_is_refused_only_when_it_feeds_the_kill():
    assert run("ps aux | awk '$3 > 50 {print $2}' | xargs kill")
    assert run("kill $(ps -Ao pid,ppid | awk '$2==77{print $1}')")
    assert run("C=$(ps -Ao pid,ppid | awk '$2==77{print $1}'); kill $C") is None


def test_the_first_match_only_skips_the_count_but_not_the_protected_check():
    many = [f"/usr/bin/worker {i}" for i in range(5)]
    assert run("P=$(ps aux | grep worker | awk '{print $2}' | head -1); kill $P", many) is None
    assert run("P=$(ps aux | grep sshd | awk '{print $2}' | head -1); kill $P", ["/usr/sbin/sshd -D"])


def test_text_that_is_data_is_not_read_as_a_substitution():
    assert run("git commit -m 'run `kill -1` and $(killall node) never'") is None
    assert run("python3 - <<'EOF'\ntext = \"`kill 0` and $(killall x)\"\nEOF") is None
    assert run("echo \"`kill -1`\"")


def test_lsof_by_user_is_refused():
    assert run("lsof -t -u me | xargs kill")


def test_pidof_of_a_protected_name_is_refused():
    assert run("kill $(pidof sshd)")
    assert run("kill $(pidof worker)", ["/usr/bin/worker"]) is None


def test_max_targets_is_configurable():
    cfg = {"max_targets": 5}
    assert run("kill 11 12 13 14 15", cfg=cfg) is None
    assert run("kill 11 12 13 14 15 16", cfg=cfg)


def test_the_structural_rules_hold_without_a_config():
    assert run("kill -1", cfg={})
    assert run("kill 4242", cfg={}) is None


def test_other_tools_are_ignored():
    assert hook.check({"tool_name": "Write", "tool_input": {"command": "kill -1"}}, CFG, fake([])) is None


@pytest.mark.parametrize("sub", [
    "sed 's/a)b//' f", 'grep "a)b" f', "grep a\\)b f", "grep 'a(b' f", "echo \"$(grep 'a)b' f)\"", "printf $'a\\')b' f",
    "wc -l f # it's a) list\n", "echo 'a)' | grep \"b')\"", "true; (cd /tmp && ls 'a)')", "echo \"a \\\" b)\"",
])
@pytest.mark.parametrize("frame", ["X=$({})", 'echo "$({})"', "diff <({}) g"])
def test_a_bracket_in_quotes_ends_no_substitution(sub, frame, monkeypatch):
    """The shell reads such a bracket as a letter. Read as the end, the rest of the line had quotes that did not pair, so the
    whole call went on unjudged."""
    missed = []
    monkeypatch.setattr(hook.ending, "fault", missed.append)
    line = frame.format(sub)
    text, subs = hook.split_substitutions(line)
    assert subs == [sub] and "__sub0__" in text
    assert hook.check_command(line + "; kill 4242", {}, lambda *a: []) is None and missed == []
    assert "killall" in hook.check_command(line + "; killall node", {}, lambda *a: [])
    assert "killall" in hook.check_command(frame.format("killall node; " + sub), {}, lambda *a: [])
    assert missed == []


def test_a_substitution_whose_quotes_do_not_pair_is_still_read():
    assert hook.split_substitutions("X=$(echo it's); ls") == ("X=__sub0__; ls", ["echo it's"])


def test_an_unfinished_quote_fails_open():
    assert run("kill 'oops") is None


def run_main(monkeypatch, capsys, payload, config):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    return hook.main(["--config", str(config)]), capsys.readouterr().err


def test_main_refuses_with_exit_2_and_the_signature(monkeypatch, capsys, tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"message": "Ask the owner."}))
    rc, err = run_main(monkeypatch, capsys, {"tool_name": "Bash", "tool_input": {"command": "kill -1"}}, cfg)
    assert rc == 2
    assert err.startswith("Blocked:")
    assert "lsof -ti" in err and "Ask the owner." in err


def test_main_lets_a_narrow_kill_through(monkeypatch, capsys, tmp_path):
    rc, err = run_main(monkeypatch, capsys, {"tool_name": "Bash", "tool_input": {"command": "kill 4242"}},
                       tmp_path / "missing.json")
    assert (rc, err) == (0, "")


def test_main_fails_open_on_garbage(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert hook.main(["--config", str(tmp_path / "x.json")]) == 0


def test_the_real_process_table_is_read_for_a_throwaway_child():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)  # wide-kill-test-marker"])
    try:
        lines, why = hook.read_processes(["-f", "wide-kill-test-marker"])
        assert lines is not None and any("wide-kill-test-marker" in ln for ln in lines), why or lines
    finally:
        child.kill()
        child.wait()


def test_a_search_that_does_not_feed_the_kill_is_only_checked_for_protected_processes():
    many = [f"/usr/bin/worker {i}" for i in range(9)]
    assert run("kill 4242; P=$(pgrep -f worker | head -1); echo $P", many) is None
    assert run("kill 4242; echo $(pgrep -f worker)", many) is None
    assert run("kill 4242; echo $(pgrep -f sshd)", ["/usr/sbin/sshd -D"])
    assert run("P=$(pgrep -f worker); kill $P", many)
    assert run("pkill -f worker -P $(pgrep -f parent | head -1)", many) is None


def test_a_group_the_session_started_is_allowed_when_written_as_a_number():
    assert run("kill -TERM -- -4321", groups=[4321]) is None
    assert run("kill -9 -4321", groups=[4321]) is None
    assert run("kill -TERM -- -4322", groups=[4321])
    assert run("kill -TERM -- -1", groups=[1])
    assert "write the group's number" in run("kill -TERM -$pg", groups=[4321])


def test_lines_holding_the_packages_own_name_are_read_like_any_other():
    four = [f"python3 -m claude_ops.tavily {i}" for i in range(4)]
    assert "4 processes" in run("pkill -f claude_ops", four)
    assert "4 processes" in run("pkill -f tavily", four)


def test_the_process_listing_leaves_out_only_the_hook_and_its_parent(monkeypatch):
    import os
    out = f"{os.getpid()} python3 -m claude_ops.hooks.chain\n{os.getppid()} claude\n7 python3 -m claude_ops.tavily\n"
    monkeypatch.setattr(hook.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
    assert hook.processes(["-f", "x"]) == ["python3 -m claude_ops.tavily"]


@pytest.mark.parametrize("failure, said", [
    (subprocess.TimeoutExpired(["pgrep"], 3), "pgrep ran past its 3 s limit"),
    # a fork the system refuses for want of processes (EAGAIN, whose number differs by platform), which
    # Python names by its subclass
    (OSError(errno.EAGAIN, "Resource temporarily unavailable"), "pgrep could not be started (BlockingIOError: "),
    (subprocess.CompletedProcess(["pgrep"], 3, "", "pgrep: Cannot get process list\n"),
     "pgrep exited 3 (pgrep: Cannot get process list)"),
    (subprocess.CompletedProcess(["pgrep"], 2, "", ""), "pgrep exited 2 (nothing on stderr)"),
])
def test_a_process_table_that_cannot_be_read_says_which_way_it_failed(monkeypatch, failure, said):
    def run(*a, **k):
        if isinstance(failure, BaseException):
            raise failure
        return failure
    monkeypatch.setattr(hook.subprocess, "run", run)
    lines, why = hook.read_processes(["-f", "x"])
    assert lines is None and why.startswith(said), why
    assert hook.processes(["-f", "x"]) is None


def test_a_group_is_refused_as_unread_when_the_processes_are_not_listed(monkeypatch):
    """A slow ps once read as no groups at all, and a session was told that the job it had started
    itself was not its own."""
    monkeypatch.setattr(hook.killguard, "process_table", lambda **_k: None)
    assert hook.session_groups() is None
    why = hook.check_kill(["-TERM", "-9001"], {})
    assert "could not be listed" in why and "-9001" in why and "did not start" not in why
    assert hook.check_kill(["-TERM", "9001"], {}) is None, "one process needs no table"
    # a table that was read and does not hold the group is another caller's, and says so
    monkeypatch.setattr(hook.killguard, "process_table", lambda **_k: {1: (0, 1, "/sbin/launchd")})
    assert "did not start" in hook.check_kill(["-TERM", "-9001"], {})


def test_a_process_table_that_was_read_carries_no_reason(monkeypatch):
    monkeypatch.setattr(hook.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", ""))
    assert hook.read_processes(["-f", "x"]) == ([], "")


# --- a group `claude-ops detach` started is the session's own ---------------------------------------

def test_a_kill_of_a_recorded_detached_group_is_allowed_and_any_other_group_is_not(tmp_path, monkeypatch):
    from claude_ops import killguard
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path))
    starts = {500: "t500", 9001: "t9001"}
    killguard.record_group(9001, 500, start_of=starts.get)
    table = {500: (1, 400, "claude")}
    monkeypatch.setattr(killguard, "process_table", lambda **_k: table)
    monkeypatch.setattr(killguard, "session_root", lambda t, start=None: 500)
    monkeypatch.setattr(killguard, "process_start", starts.get)
    own = hook.session_groups()
    assert own == {9001}
    assert hook.check_kill(["-TERM", "-9001"], {}, owns=lambda: own) is None
    assert hook.check_kill(["-TERM", "-9002"], {}, owns=lambda: own)


LISTING = "ps -Ao pid,command | grep server | awk '{print $1}'"


@pytest.mark.parametrize("command", [
    f'X=$({LISTING}); echo "$X"; P=$(lsof -ti:4321 | head -1); kill $P',
    f'X=$({LISTING}); P=$(cat app.pid); Q=$P; kill -TERM "$Q"',
    f'echo "$({LISTING})"; P=4242; kill $P',
    f"X=$({LISTING}); P=$(lsof -ti:4321 | awk '{{print $1}}'); kill $P",     # $1 in single quotes is awk's own
    f'X=$({LISTING}); N=4321; P=$(lsof -ti:$N); kill $P',
    f'X=$({LISTING}); echo "$X" > all.txt; P=$(cat app.pid 2>/dev/null); kill $P',
    f'X=$({LISTING}); echo "$X" | sort | head -3; P=$(python3 give.py); kill $P',     # shown, and never kept
    f'X=$({LISTING}); D=$(date); python3 note.py "$D"; echo "$X"; P=$(cat app.pid); kill $P',   # another value goes to the program
    f"X=$({LISTING}); P=$(lsof -ti:4321 | grep -v '$X'); kill $P",       # single quotes: no variable
    f'f() {{ date; }}; f; echo "$({LISTING})"; P=$(cat app.pid); kill $P',      # a function that does not give the target
    f'X=$({LISTING}); Y=$X; echo "$Y"; P=$(cat app.pid); kill $P',      # a value handed to a variable is not a program
])
def test_a_listing_that_only_prints_does_not_count_for_a_kill_of_another_variable(command):
    assert run(command, lines=list("123456")) is None


@pytest.mark.parametrize("command", [
    f"P=$({LISTING}); kill $P",
    f"X=$({LISTING}); P=$X; kill $P",                       # through a second variable
    f"P=4242; P=$({LISTING}); kill $P",                      # one of two values
    f"P=4242; P+=\" $({LISTING})\"; kill $P",
    f"P=($({LISTING})); kill ${{P[@]}}",                     # an array
    f"for p in $({LISTING}); do kill $p; done",
    f"X=$({LISTING}); for p in $X; do kill $p; done",
    f"X=$({LISTING}); read P <<< \"$X\"; kill $P",
    f"X=$({LISTING}); eval P=\\$X; kill $P",
    f'P=4242; X=$({LISTING}); eval "echo; P=$X"; kill $P',      # a value that only the eval gives
    f"X=$({LISTING}); kill $P",                             # nothing here says what P holds
    f"X=$({LISTING}); set -- $X; kill $1",
    f"X=$({LISTING}); P=$(echo $X); kill $P",               # a variable inside the substitution that gives the target
    f'X=$({LISTING}); P=$(echo "$X" | head -9); kill $P',
    f"X=`{LISTING}`; P=`echo $X`; kill $P",
    f'X=$({LISTING}); P=$(echo "$(echo $X)"); kill $P',
    f'X=$({LISTING}); Y=$(echo "$X" | head -9); P=$(echo $Y); kill $P',
    f"X=$({LISTING}); P=$(cat <<E\n$X\nE\n); kill $P",
    f"X=$({LISTING}); echo $X > a.txt; P=$(cat a.txt); kill $P",    # through a file that the line writes
    f"X=$({LISTING}); echo $X | tee -a a.txt; P=$(head -1 < a.txt); kill $P",
    f"X=$({LISTING}); let P=X; kill $P",                    # arithmetic, where a bare word is a variable
    f"X=$({LISTING}); ((P=X)); kill $P",
    f"X=$({LISTING}); declare -i P; P=X; kill $P",
    f"X=$({LISTING}); declare -i P=X; kill $P",
    f"X=$({LISTING}); typeset -n P=X; kill $P",
    f"X=$({LISTING}); P=$((X)); kill $P",
    f'f() {{ echo "$({LISTING})"; }}; P=$(f); kill $P',         # a function gives it, called later
    f'f() {{\n  echo "$({LISTING})"\n}}\nP=$(f); kill $P',
    f'function f {{ echo "$({LISTING})"; }}; P=$(f | head -9); kill $P',
    f'function f {{\n  echo "$({LISTING})"\n}}\nP=$(f); kill $P',
    f"""X=$({LISTING}); P=$(echo "'$X'"); kill $P""",
    f'X=$({LISTING}); python3 keep.py "$X"; P=$(python3 give.py); kill $P',      # one program keeps it, another gives it
    f'X=$({LISTING}); Y="$X"; echo "$Y" | python3 keep.py; P=$(cat app.pid); kill $P',
    f'X=$({LISTING}); python3 keep.py <<< "$X"; P=$(cat app.pid); kill $P',
    f'X=$({LISTING}); Y=$(echo "$X"); python3 keep.py "$Y"; P=$(cat app.pid); kill $P',
    f'python3 keep.py < $({LISTING}); P=$(cat app.pid); kill $P',
    f'X=$({LISTING}); Y=$(python3 keep.py "$X"); P=$(cat app.pid); kill $P',
    f'X=$({LISTING}); echo "$X" > all.txt; P=$(python3 give.py); kill $P',       # a file that a program may read unseen
    f"X=$({LISTING}); P=$(python3 -c \"print('$X')\"); kill $P",    # a single quote between double quotes closes nothing
])
def test_a_listing_that_can_reach_the_kill_still_counts(command):
    assert run(command, lines=list("123456"))


@pytest.mark.parametrize("command", [
    "pgrep server | while read p; do kill $p; done",
    'pgrep server | while IFS= read -r p; do kill -9 "$p"; done',
    f"{LISTING} | while read -r p; do kill $p; done",
    "pgrep server | sort | while read p; do echo $p; kill $p; done",
    "pgrep server |\n  while read p\n  do\n    kill $p\n  done",
    "pgrep server | until ! read p; do kill $p; done",
    "pgrep server | { read p; kill $p; }",
    "pgrep server | (while read p; do kill $p; done)",
    "pgrep server | while read; do kill $REPLY; done",
    "pgrep server | while read p; do q=$p; kill $q; done",
    "pgrep -l server | while read line; do kill $(echo $line | cut -d' ' -f1); done",
    "pgrep server | while read p; do echo $p | xargs kill; done",
    "pgrep server | while read p; do for i in 1 2; do sleep 1; done; kill $p; done",       # the inner done closes the inner loop
    "pgrep server | while read p; do P=\"$P $p\"; done; kill $P",      # zsh runs the loop in the same shell
    "pgrep server | while read p; do if [ -n \"$p\" ]; then kill $p; fi; done",
    "ps ax | while read p rest; do kill $p; done",                     # a bare listing, and nothing chooses among its lines
    "ls; ps ax -o pid= | while read p\ndo\nkill $p\ndone",
    "while read p; do kill $p; done < <(pgrep server)",
    f"while read p; do kill $p; done < <({LISTING})",
    "mapfile -t P < <(pgrep server); kill ${P[@]}",
    "while read p; do kill $p; done <<< \"$(pgrep server)\"",
    "echo <(kill -1)",
])
def test_a_listing_that_read_hands_to_the_kill_is_a_pattern_kill(command):
    assert run(command, lines=list("123456"))


@pytest.mark.parametrize("command", [
    "pgrep server | while read p; do echo $p; done; kill 4242",
    "pgrep server | while read p; do ps -o command= -p $p; done; P=$(cat app.pid); kill $P",
    "pgrep server | while read p; do echo $p; done; for p in $(cat app.pid); do kill $p; done",      # the same name, used again
    "for p in 41 42; do kill $p; done; pgrep server | while read p; do echo $p; done",
    "pgrep server | while read p; do for i in 1 2; do echo $i; done; done; kill $p",
    "pgrep server | while read p; do echo $p; kill $!; done",
    "cat app.pid | while read p; do kill $p; done",
    "lsof -ti:4321 | while read p; do kill $p; done",
    "while read p; do kill $p; done < app.pid",
    "while read p; do kill $p; done < <(lsof -ti:4321)",
    "ps ax -o pid=,command= | while read p c; do if echo $c | grep -q mine; then kill $p; fi; done",
    "ps ax -o pid=,command= | while read p c; do case $c in *mine*) kill $p;; esac; done",      # the body chooses
    'read P < app.pid; echo "a <(pgrep server) b"; kill $P',      # text, since it stands between quotes
    "pgrep server | while read p; do echo 'kill $p'; done",
])
def test_a_loop_that_only_shows_or_reads_something_narrow_is_left_alone(command):
    assert run(command, lines=list("123456")) is None


def test_a_loop_over_few_processes_is_allowed_unless_one_is_protected():
    line = "pgrep server | while read p; do kill $p; done"
    assert run(line, lines=["a", "b"]) is None
    assert "sshd" in run(line, lines=["/usr/sbin/sshd -D"])
    assert run("pgrep server | head -1 | while read p; do kill $p; done", lines=list("123456")) is None


@pytest.mark.parametrize("give,refused", [("echo $A{}", False), ("python3 keep.py $A{}", True)])
def test_a_very_long_line_is_read_in_time(give, refused):
    """A hook that runs out of time checks nothing. Following each of 200 variables by itself took seconds here."""
    chain = "; ".join(f"A{i}=$({give.format(i - 1)})" for i in range(1, 200))
    begun = time.process_time()
    why = run(f"A0=$({LISTING}); {chain}; P=$(cat app.pid); kill $P", lines=list("123456"))
    assert (bool(why), time.process_time() - begun < 2) == (refused, True)
    assert run(f"A0=$({LISTING}); {chain}; kill $A199", lines=list("123456"))


# --- a listing kept in a file ---------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "pgrep worker > /tmp/f; kill $(cat /tmp/f)",
    "pgrep worker > /tmp/f; kill `cat /tmp/f`",
    "pgrep worker > /tmp/f; kill $(</tmp/f)",
    "pgrep worker >> '/tmp/f' && for p in $(cat /tmp/f); do kill $p; done",
    "pgrep worker > /tmp/f && xargs kill < /tmp/f",
    "pgrep worker > /tmp/f; cat /tmp/f | xargs kill -9",
    "pgrep worker > /tmp/f; while read p; do kill $p; done < /tmp/f",
    "pgrep worker | tee /tmp/f; kill $(cat /tmp/f)",
    "F=/tmp/f; pgrep worker > $F; kill $(cat \"$F\")",
    "ps ax | grep worker | awk '{print $1}' > /tmp/f; kill $(cat /tmp/f)",
    "ps ax > /tmp/f; grep worker /tmp/f | awk '{print $1}' | xargs kill",
    "ps ax > /tmp/f; kill $(grep worker /tmp/f | cut -c1-5)",
    "bash -c 'pgrep worker > /tmp/f; kill $(cat /tmp/f)'",
    "xargs kill < <(pgrep worker)",
    "kill $(cat <(pgrep worker))",
])
def test_a_listing_that_reaches_the_kill_through_a_file_is_a_pattern_kill(command):
    assert run(command, ["worker"] * 9) is not None


@pytest.mark.parametrize("command", [
    "kill $(cat /tmp/server.pid)",                                      # nothing says what it holds
    "my-server & echo $! > /tmp/f; kill $(cat /tmp/f)",
    "lsof -ti:4321 > /tmp/f; xargs kill < /tmp/f",
    "pgrep worker > /tmp/f; kill 4242",
    "pgrep worker > /tmp/f; grep -c . /tmp/f; kill 4242",
    "pgrep worker > /tmp/f; wc -l < /tmp/f; kill $(cat /tmp/server.pid)",
    "pgrep worker > /tmp/f; kill $(cat /tmp/f.pid)",                    # another file whose name only begins the same
    "kill $(cat /tmp/f); pgrep worker > /tmp/f",                        # written after the kill
    "ps ax > /tmp/before; kill 4242; ps ax > /tmp/after; diff /tmp/before /tmp/after",
    "ps -p 4242 > /tmp/f; my-server & P=$!; kill $P",
])
def test_a_listing_in_a_file_that_no_kill_takes_goes_through(command):
    assert run(command, ["worker"] * 9) is None


def test_a_long_line_with_many_listings_is_read_in_time():
    line = "; ".join(f"pgrep worker > /tmp/f{i}; grep a{'b' * 200} /tmp/g{i}" for i in range(400)) + "; kill 4242"
    before = time.process_time()
    assert run(line, ["worker"] * 9) is None
    assert time.process_time() - before < 5
