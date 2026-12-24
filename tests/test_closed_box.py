"""closed_box refuses what a box does not name, and its proof can tell a closed way from an attempt that proves nothing."""
import json
import os
import socket
import subprocess
import sys
import threading

import pytest

from claude_ops import closed_box as cb

SRC = os.path.dirname(os.path.dirname(os.path.abspath(cb.__file__)))
on_a_mac = pytest.mark.skipif(not os.path.exists(cb.SANDBOX_EXEC), reason="sandbox-exec is part of macOS")


@pytest.fixture
def box(tmp_path):
    (tmp_path / "in").mkdir()
    return cb.Box(programs=cb.python_programs(), read=cb.python_reads(), write=[str(tmp_path / "in")])


def run(box, code, *args, **env):
    p = cb.start(box, [sys.executable, "-I", "-S", "-c", code, *map(str, args)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out, err = p.communicate(timeout=120)
    return p.returncode, out.strip(), err


# --- the rules, without starting anything ---------------------------------------------------------------

def test_everything_is_refused_before_anything_is_allowed(box):
    lines = cb.rules(box).splitlines()
    assert lines[:2] == ["(version 1)", "(deny default)"]
    assert "network" not in cb.rules(box) and "mach-lookup" not in cb.rules(box)


def test_a_port_it_may_reach_is_not_one_it_may_listen_on():
    text = cb.rules(cb.Box(programs=[sys.executable], listen=[8080], reach=[9090]))
    assert '(allow network-bind network-inbound (local ip "localhost:8080"))' in text
    assert '(allow network-outbound (remote ip "localhost:9090"))' in text
    assert '(local ip "localhost:9090")' not in text


@pytest.mark.parametrize("wide", ["/", "/tmp", "/Users", "/usr/bin", os.path.expanduser("~"), os.path.dirname(os.path.expanduser("~"))])
@pytest.mark.parametrize("field", ["programs", "read", "write"])
def test_a_box_that_names_a_whole_disk_or_home_folder_is_refused(field, wide):
    with pytest.raises(cb.BoxError, match="holds so much"):
        cb.rules(cb.Box(**{"programs": [sys.executable], field: [wide]}))


@pytest.mark.parametrize("bad", [0, 65536, -1, True, "8080"])
def test_a_port_is_a_number_of_a_port(bad):
    with pytest.raises(cb.BoxError, match="port"):
        cb.rules(cb.Box(programs=[sys.executable], listen=[bad]))


def test_a_path_cannot_close_its_quote_and_add_a_rule(tmp_path):
    odd = tmp_path / 'a") (allow default) ("'
    odd.mkdir()
    text = cb.rules(cb.Box(programs=[sys.executable], read=[str(odd)]))
    assert '\\") (allow default) (\\"' in text and "\n(allow default)" not in text
    with pytest.raises(cb.BoxError, match="control character"):
        cb.rules(cb.Box(programs=[sys.executable], read=[str(tmp_path / "a\nb")]))


def test_a_box_needs_a_program_and_full_paths():
    with pytest.raises(cb.BoxError, match="at least one program"):
        cb.rules(cb.Box())
    with pytest.raises(cb.BoxError, match="full path"):
        cb.rules(cb.Box(programs=["python3"]))


def test_the_environment_is_not_handed_on(box, monkeypatch):
    monkeypatch.setenv("SOME_TOKEN", "invented")
    env = cb.environment(box, {"APP_DB": "copy"})
    assert "SOME_TOKEN" not in env and env["APP_DB"] == "copy"
    assert env["TMPDIR"] == os.path.realpath(box.write[0])


# --- what the proof says --------------------------------------------------------------------------------

def test_an_attempt_that_fails_outside_as_well_is_not_proved():
    tried = cb.judge({"a shell": "FileNotFoundError: x"}, {"a shell": "PermissionError: y"})
    assert tried[0].verdict == cb.NOT_PROVED
    assert cb.report(tried)[0] == 2


def test_an_open_way_is_wrong_and_a_closed_one_that_must_work_is_wrong_too():
    assert cb.report(cb.judge({"a shell": "open"}, {"a shell": "open"}))[0] == 1
    assert cb.report(cb.judge({"a second Python": "open"}, {"a second Python": "PermissionError: x"}))[0] == 1
    assert cb.report(cb.judge({"a shell": "open"}, {"a shell": "PermissionError: x"}))[0] == 0


def test_no_attempt_at_all_and_a_missing_one_are_not_a_proof():
    assert cb.report([])[0] == 2
    assert cb.report(cb.judge({}, {"a shell": "PermissionError: x"}))[0] == 2


# --- on a Mac, the box itself ---------------------------------------------------------------------------

@on_a_mac
def test_the_box_closes_every_way_it_does_not_name(box):
    tried = cb.prove(box)
    assert cb.report(tried)[0] == 0, cb.report(tried)[1]
    assert len(tried) == 12 and sum(t.must_close for t in tried) == 10


HOLES = {
    "a port of this Mac that the box does not name": '(allow network-outbound (remote ip "localhost:*"))',
    "a socket file that the box does not name": '(allow network-outbound (subpath "/private/tmp"))',
    "a new listener on a port that the box does not name": '(allow network-bind network-inbound (local ip "localhost:*"))',
    "a program that the box does not name": '(allow process-exec (literal "/usr/bin/true"))',
    "a shell": '(allow process-exec (literal "/bin/sh") (literal "/bin/bash"))(allow file-read* (literal "/bin/sh") (literal "/private/var/select/sh"))',
    "reading a file that the box does not name": '(allow file-read* (regex #"^/private/tmp/closed-box-.*/secret$"))',
    "the names in a folder that the box does not name": '(allow file-read* (regex #"^/private/tmp/closed-box-[^/]*$"))',
    "writing into a folder that the box does not name": '(allow file-write* (subpath "/private/tmp"))',
    # the service alone is not enough, since the library reads the files and settings of the keychains as well
    "the keychain": '(allow mach-lookup (global-name "com.apple.SecurityServer"))(allow file-read* ' + " ".join(
        f'(subpath "{p}")' for lib in ("/Library", os.path.realpath(os.path.expanduser("~/Library")))
        for p in (f"{lib}/Keychains", f"{lib}/Preferences")) + ")",
    "opening another app, as a link in a page can": '(allow lsopen)(allow mach-lookup (global-name-prefix "com.apple.lsd.")'
        ' (global-name "com.apple.coreservices.launchservicesd") (global-name "com.apple.CoreServices.coreservicesd")'
        ' (global-name "com.apple.coreservices.quarantine-resolver"))(allow file-read* (regex #"^/private/tmp/closed-box-[^/]*/attempt.app"))',
}


@on_a_mac
@pytest.mark.parametrize("name", HOLES)
def test_the_proof_sees_each_way_that_was_left_open(box, monkeypatch, name):
    real = cb.rules
    monkeypatch.setattr(cb, "rules", lambda b: real(b) + HOLES[name] + "\n")
    tried = cb.prove(box)
    assert [t.name for t in tried if not t.right] == [name], cb.report(tried)[1]
    assert cb.report(tried)[0] == 1


def test_every_way_that_must_close_has_a_hole_that_tests_it(box):
    assert cb._ATTEMPTS.count('way("') - 2 - len(cb.MUST_WORK) == len(HOLES)   # two are made only with elsewhere


@on_a_mac
def test_what_a_browser_needs_opens_none_of_the_ways(box):
    tried = cb.prove(cb.Box(**{**box.__dict__, "browser": True}))
    assert cb.report(tried)[0] == 0, cb.report(tried)[1]


@on_a_mac
def test_a_named_socket_file_and_port_answer_and_their_neighbours_do_not(box, tmp_path):
    servers = [socket.create_server(("127.0.0.1", 0)) for _ in range(2)]
    for s in servers:
        threading.Thread(target=lambda s=s: [s.accept()[0].sendall(b"ok") for _ in range(1)], daemon=True).start()
    named, other = (s.getsockname()[1] for s in servers)
    code = ("import socket, sys\nfor p in sys.argv[1:]:\n    try: print(socket.create_connection(('127.0.0.1', int(p)), 20).recv(2).decode())\n"
            "    except PermissionError: print('refused')")
    rc, out, err = run(cb.Box(**{**box.__dict__, "reach": [named]}), code, named, other)
    assert (rc, out.split()) == (0, ["ok", "refused"]), err


@on_a_mac
def test_what_a_boxed_program_starts_stands_in_the_same_box(box, tmp_path):
    (tmp_path / "secret").write_text("x")
    child = f"open({str(tmp_path / 'secret')!r})"
    rc, out, _ = run(box, "import subprocess, sys\nr = subprocess.run([sys.executable, '-I', '-S', '-c', sys.argv[1]], capture_output=True, text=True)\n"
                     "print(r.returncode, 'PermissionError' in r.stderr)", child)
    assert (rc, out) == (0, "1 True")


@on_a_mac
def test_the_command_ends_with_the_exit_code_of_what_it_ran(tmp_path):
    line = [sys.executable, "-m", "claude_ops.cli", "closed-box", "--python", "--write", str(tmp_path), "--env", "WORD=here", "--", sys.executable, "-I", "-S",
            "-c", "import json, os, sys; print(json.dumps([os.environ.get('WORD'), os.environ.get('SOME_TOKEN')])); sys.exit(7)"]
    r = subprocess.run(line, env={**os.environ, "PYTHONPATH": SRC, "SOME_TOKEN": "invented"}, capture_output=True, text=True, timeout=120)
    assert (r.returncode, json.loads(r.stdout)) == (7, ["here", None]), r.stderr
