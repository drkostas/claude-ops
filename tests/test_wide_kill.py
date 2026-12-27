"""The wide-kill hook: wide signals are refused, narrow ones are not.

Nothing here signals a process or reads the real process table. The processes `pgrep` would list
are a fake, and the one test that sends a signal starts its own child.
"""
import errno
import io
import json
import subprocess
import sys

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


# --- a listing beside a kill, and a listing that feeds it ----------------------------------------------

MANY = [f"/opt/tool worker {n}" for n in range(9)]
#: a listing that is only shown, beside a kill whose target comes from elsewhere
ONLY_SHOWN = [
    'echo "$(ps aux | grep worker | awk \'{print $2}\')"; P=$(lsof -ti:8080 | head -1); kill $P',
    'N=$(pgrep worker | wc -l); echo "$N left"; P=$(lsof -ti:8080 | head -1); kill "$P"',
    'server & P=$!; sleep 1; echo "$(pgrep worker)" | head -3; kill $P',
    'for i in 1 2 3; do N=$(pgrep worker | wc -l); [ "$N" -gt 0 ] && echo "$i $N"; done; P=$(cat server.pid); kill ${P}',
    'N=$(pgrep worker | wc -l); real=$((real+1)); echo "${N}/${#N}/$((N+1))"; P=$(cat server.pid); kill $P',
    'N=$(pgrep worker); M="all $N"; if [ -n "$M" ]; then echo "$M" >&2; fi; kill $OTHER',
]
#: the same listing, whose output can come to the kill
FEEDS = [
    'P=$(pgrep worker); kill $P',
    'N=$(pgrep worker); P="$N"; kill $P',
    'N=$(pgrep worker); P=$(echo "$N" | sort); kill $P',
    'N=$(pgrep worker); P=""; P+="$N"; kill $P',
    'N=$(pgrep worker); for p in $N; do kill $p; done',
    'for p in $(pgrep worker); do kill "$p"; done',
    'echo "$(pgrep worker)" > pids; P=$(cat pids); kill $P',                       # a file that is read later
    'N=$(pgrep worker | tee pids); P=$(cat pids); kill $P',
    'N=$(pgrep worker); { echo "$N"; } > pids; P=$(cat pids); kill $P',
    'N=$(pgrep worker); if true; then echo "$N"; fi > pids; P=$(cat pids); kill $P',
    'N=$(pgrep worker); cat > pids <<E\n$N\nE\nP=$(cat pids); kill $P',
    'N=$(pgrep worker); printf "%s" "$N" | tee pids; P=$(cat pids); kill $P',
    'echo "$(pgrep worker)" | while read p; do kill $p; done',                     # a while read loop
    'while read p; do kill $p; done <<< "$(pgrep worker)"',
    'N=$(pgrep worker); read P <<< "$N"; kill $P',
    'N=$(pgrep worker); echo "$N" | xargs kill; kill $OTHER',                      # xargs
    'A=($(pgrep worker)); kill ${A[0]} ${A[1]} ${A[2]}',                           # an array
    'A=($(pgrep worker)); P="${A[@]}"; kill $P',
    'N=$(pgrep worker); set -- $N; kill $1',
    'f() { echo "$(pgrep worker)"; }; P=$(f); kill $P',                            # a function that is called later
    'N=$(pgrep worker); for p in ${=N}; do kill $p; done',                         # the forms of zsh
    'N=$(pgrep worker); for p in $=N; do kill $p; done',
    'N=$(pgrep worker)\nfor p in ${(f)N}; do kill "$p"; done',
    'N=$(pgrep worker); M=N; P=${(P)M}; kill $P',                                  # a name that names it
    'N=$(pgrep worker); M=N; P=${!M}; kill $P',
    'declare -n P=N; N=$(pgrep worker); kill $P',
    'N=$(pgrep worker); P=$((N + 1)); kill $P',                          # arithmetic
    'N=$(pgrep worker); ((P = N)); kill $P',
    'N=$(pgrep worker); let P=N; kill $P',
    'P=$(pgrep -f "worker\\(a"); for p in $P; do kill $p; done; echo "$(pgrep worker | wc -l) left"',
    'N=$(pgrep worker); python3 keep.py "$N"; P=$(python3 give.py); kill $P',      # a program nobody can look into
    'N=$(pgrep worker); eval "P=\$N"; kill $P',
    'printf -v P "%s" "$(pgrep worker)"; kill $P',
    'N=$(pgrep worker); : ${P:=$N}; kill $P',
    '[[ "$(pgrep worker)" =~ (.*) ]]; P=${BASH_REMATCH[1]}; kill $P',
    'echo "$(pgrep worker)"; kill $_',
    'echo "$(pgrep worker)"; P=$_; kill $P',
    '[[ "$(pgrep worker)" =~ [0-9]+ ]]; P=$BASH_REMATCH; kill $P',
    'echo "${P:=$(pgrep worker)}"; kill $P',
    'f() {\n  echo "$(pgrep worker)"\n}\nP=$(f); kill $P',
    '(echo "$(pgrep worker)"; true) > pids; P=$(cat pids); kill $P',
    'echo "$(pgrep worker)"; cat > a.txt <<E\n$(date\nE\nkill $P',                 # a text the reading cannot follow
    'PATH="$(pgrep worker)"; P=$(python3 give.py); kill $P',
    'export PATH="$(pgrep worker)"; P=$(python3 give.py); kill $P',
]


def _many(args):
    return list(MANY)


@pytest.mark.parametrize("command", ONLY_SHOWN)
def test_a_listing_that_is_only_shown_is_no_target_of_a_kill_beside_it(command, monkeypatch):
    assert hook.check_command(command, {}, _many) is None
    monkeypatch.setattr(hook, "reaches_kill", lambda *a: True)
    assert "processes" in hook.check_command(command, {}, _many), "the first reading refuses it, or this proves nothing"


@pytest.mark.parametrize("command", FEEDS)
def test_a_listing_whose_output_can_come_to_the_kill_stays_refused(command):
    assert hook.check_command(command, {}, _many)


def test_a_shown_listing_that_reaches_a_protected_process_stays_refused():
    cfg = {"protected": {"names": ["sshd"]}}
    assert "sshd" in hook.check_command('echo "$(pgrep ssh)"; kill $P', cfg, _many)


def test_an_error_of_the_closer_reading_takes_no_refusal_away(monkeypatch, capsys):
    def breaks(command):
        raise KeyError("x")
    monkeypatch.setattr(hook.commandline, "read", breaks)
    monkeypatch.setattr(hook, "processes", _many)
    monkeypatch.setattr(hook.check, "__defaults__", (_many, hook.session_groups))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": ONLY_SHOWN[0]}})))
    rc = hook.main(["--config", "/dev/null"])
    assert rc == 2 and rc.aside == "KeyError" and capsys.readouterr().err.startswith("Blocked:")
