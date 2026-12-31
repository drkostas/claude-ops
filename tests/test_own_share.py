"""own_share runs a command through launchd as if it had been started here, exactly once, and stops it with its caller."""
from __future__ import annotations

import os
import plistlib
import signal
import subprocess
import sys
import time

import pytest

from claude_ops import cli, own_share

SRC = os.path.dirname(os.path.dirname(os.path.abspath(own_share.__file__)))

#: a launchctl that keeps what it was asked and starts the job as launchd would, or does not
LAUNCHCTL = """#!{python}
import os, plistlib, subprocess, sys, time
here = {here!r}
with open(os.path.join(here, "asked"), "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
how = open(os.path.join(here, "how")).read()
if sys.argv[1] != "bootstrap":
    sys.exit(0)
if how == "refuse" or (how == "no screen" and sys.argv[2].startswith("gui/")):
    sys.exit("Bootstrap failed: 5: planted")
job = plistlib.load(open(sys.argv[3], "rb"))
with open(os.path.join(here, "job.plist"), "wb") as f:
    plistlib.dump(job, f)
argv = job["ProgramArguments"]
if how == "never":
    sys.exit(0)
if how == "late":
    argv = ["/bin/sh", "-c", 'sleep 1.5; "$@"; echo came > "$0"', os.path.join(here, "late"), *argv]
subprocess.Popen(argv, env={{"PATH": "/usr/bin:/bin", "XPC_SERVICE_NAME": job["Label"]}}, cwd="/", stdin=subprocess.DEVNULL,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
"""
DRIVER = """
import sys
sys.path.insert(0, {src!r})
from claude_ops import own_share
own_share.LAUNCHCTL, own_share.START, own_share.sys.platform = {launchctl!r}, {start}, "darwin"
sys.exit(own_share.main(sys.argv[1:]))
"""


@pytest.fixture
def mac(tmp_path):
    """A caller with a stand-in launchctl. mac(how, *arguments) starts it and returns the Popen."""
    here = tmp_path / "launchd"
    here.mkdir()
    ctl = here / "launchctl"
    ctl.write_text(LAUNCHCTL.format(python=sys.executable, here=str(here)))
    ctl.chmod(0o755)
    left = []

    def start(how, *argv, start=20.0, **kw):
        (here / "how").write_text(how)
        driver = tmp_path / "driver.py"
        driver.write_text(DRIVER.format(src=SRC, launchctl=str(ctl), start=start))
        p = subprocess.Popen([sys.executable, str(driver), *argv], text=True, stdin=kw.pop("stdin", subprocess.DEVNULL),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
        left.append(p)
        return p

    start.here = here
    yield start
    for p in left:
        if p.poll() is None:
            p.kill()
        p.communicate()


def _gone(pid, seconds=15.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def _text(path, seconds=15.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if path.exists() and path.read_text().endswith("\n"):
            return path.read_text()
        time.sleep(0.05)
    raise AssertionError(f"{path} was not written in {seconds} s")


def _asked(mac):
    return [line.split()[0] for line in (mac.here / "asked").read_text().splitlines()]


SAYS = """
import os, resource, sys
print(os.getcwd(), os.environ["OF_THE_CALLER"], sys.stdin.readline().strip())
print(resource.getrlimit(resource.RLIMIT_NOFILE)[0], oct(os.umask(0)), os.getsid(0) == os.getpid())
print("to the other one", file=sys.stderr)
sys.exit(7)
"""


def test_the_command_has_everything_of_its_caller(mac, tmp_path):
    folder = tmp_path / "ä folder"
    folder.mkdir()
    given = tmp_path / "in"
    given.write_text("a line for it\n")
    with given.open() as f:
        p = mac("start", "--", sys.executable, "-c", SAYS, cwd=folder, stdin=f, env={**os.environ, "OF_THE_CALLER": "ö = \n"},
                preexec_fn=lambda: (__import__("resource").setrlimit(7 if sys.platform == "linux" else 8, (300, 300)), os.umask(0o027)))
        out, err = p.communicate(timeout=60)
    assert p.returncode == 7, err
    assert out == f"{os.path.realpath(folder)} ö = \n a line for it\n300 0o27 True\n"
    assert err == "to the other one\n"
    assert _asked(mac) == ["bootstrap", "bootout"]


def test_nothing_of_the_caller_is_written_to_disk(mac, tmp_path):
    p = mac("start", "--", sys.executable, "-c", "import os; print(os.environ['A_KEY'])", env={**os.environ, "A_KEY": "k3y"})
    assert p.communicate(timeout=60)[0] == "k3y\n"
    job = plistlib.loads((mac.here / "job.plist").read_bytes())
    assert sorted(job) == ["Label", "ProcessType", "ProgramArguments", "RunAtLoad"]
    assert job["ProcessType"] == "Interactive"
    assert job["ProgramArguments"][:3] == [sys.executable, "-I", own_share.JOB]
    assert job["ProgramArguments"][4:] == [str(p.pid)]
    assert not os.path.exists(os.path.dirname(job["ProgramArguments"][3]))


TWO = """
import os, signal, subprocess, sys, time
for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(s, signal.SIG_DFL)
child = subprocess.Popen(["/bin/sleep", "60"])
with open(sys.argv[1], "w") as f:
    f.write(f"{os.getpid()} {child.pid}\\n")
time.sleep(60)
"""


NICE = "import os; print(os.nice(0))"


@pytest.mark.parametrize("asked, got", [([], 5), (["--nice", "7"], 7)])
def test_the_command_has_the_callers_priority_or_the_one_asked_for(mac, asked, got):
    p = mac("start", *asked, "--", sys.executable, "-c", NICE, preexec_fn=lambda: os.nice(5))
    out, err = p.communicate(timeout=60)
    assert (p.returncode, out, err) == (0, f"{got}\n", "")


@pytest.mark.parametrize("asked, got", [("0", 5), ("7", 7)])
def test_in_the_ordinary_way_a_priority_can_only_become_worse(mac, asked, got):
    p = mac("refuse", "--nice", asked, "--", sys.executable, "-c", NICE, preexec_fn=lambda: os.nice(5))
    out, _err = p.communicate(timeout=60)
    assert (p.returncode, out) == (0, f"{got}\n")


def test_a_reader_of_parents_finds_the_caller(mac):
    up = "import os, subprocess; print(subprocess.run(['ps', '-ww', '-o', 'command=', '-p', str(os.getppid())], capture_output=True, text=True).stdout)"
    p = mac("start", "--", sys.executable, "-c", up)
    line = p.communicate(timeout=60)[0].strip()
    assert own_share.caller(line) == p.pid
    assert own_share.caller(f"vim {own_share.JOB} 12") is None
    assert own_share.caller("/usr/bin/python3 -I /else/job.py /tmp/s 12") is None


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_signal_reaches_the_command_and_what_it_started(mac, tmp_path, sig):
    pids = tmp_path / "pids"
    p = mac("start", "--", sys.executable, "-c", TWO, str(pids))
    both = [int(x) for x in _text(pids).split()]
    p.send_signal(sig)
    p.communicate(timeout=30)
    assert p.returncode == 128 + sig
    assert all(_gone(x) for x in both)


def test_a_command_that_ends_by_itself_after_a_signal_keeps_its_exit_code(mac, tmp_path):
    ready = tmp_path / "ready"
    p = mac("start", "--", "/bin/sh", "-c", f'trap "exit 3" TERM; echo now > "{ready}"; while :; do sleep 0.1; done')
    _text(ready)
    p.terminate()
    p.communicate(timeout=30)
    assert p.returncode == 3


def test_the_command_ends_with_a_caller_that_was_killed(mac, tmp_path):
    ready = tmp_path / "ready"
    p = mac("start", "--", "/bin/sh", "-c", f'echo $$ > "{ready}"; exec sleep 60')
    pid = int(_text(ready))
    p.kill()
    assert _gone(pid)


def test_the_pid_file_names_the_command(mac, tmp_path):
    ready, named = tmp_path / "ready", tmp_path / "pid"
    p = mac("start", "--pid-file", str(named), "--", "/bin/sh", "-c", f'echo $$ > "{ready}"; exec sleep 60')
    assert _text(named) == _text(ready)
    p.terminate()


def test_a_command_that_cannot_start_says_so(mac):
    p = mac("start", "--", "/nowhere/to/be found")
    out, err = p.communicate(timeout=60)
    assert p.returncode == 127 and "could not start /nowhere/to/be found" in err


def test_without_launchd_it_runs_in_the_ordinary_way_and_says_so(mac, tmp_path):
    named = tmp_path / "pid"
    p = mac("refuse", "--pid-file", str(named), "--", "/bin/sh", "-c", "echo ran $$; exit 4")
    out, err = p.communicate(timeout=60)
    assert p.returncode == 4 and out == f"ran {p.pid}\n" and named.read_text() == f"{p.pid}\n"
    assert "launchd did not take the job (Bootstrap failed: 5: planted), so the command runs in the ordinary group" in err
    asked = (mac.here / "asked").read_text()
    assert f"bootstrap gui/{os.getuid()} " in asked and f"bootstrap user/{os.getuid()} " in asked


def test_a_mac_where_nobody_is_logged_in_uses_the_other_place(mac):
    p = mac("no screen", "--", "/bin/echo", "ran")
    out, err = p.communicate(timeout=60)
    assert (p.returncode, out, err) == (0, "ran\n", "")
    assert f"bootout user/{os.getuid()}/claude-ops.own-share." in (mac.here / "asked").read_text()


def test_a_job_that_comes_too_late_does_not_run_it_a_second_time(mac, tmp_path):
    ran = tmp_path / "ran"
    p = mac("late", "--", "/bin/sh", "-c", f'echo once >> "{ran}"', start=0.3)
    _, err = p.communicate(timeout=60)
    assert p.returncode == 0 and "did not start the job within" in err
    _text(mac.here / "late")
    assert ran.read_text() == "once\n"


def test_a_stop_before_the_command_was_handed_over_runs_nothing(mac, tmp_path):
    ran = tmp_path / "ran"
    p = mac("never", "--", "/bin/sh", "-c", f'echo once >> "{ran}"', start=2.0)
    asked = mac.here / "job.plist"
    end = time.monotonic() + 20
    while not asked.exists() and time.monotonic() < end:
        time.sleep(0.05)
    p.terminate()
    p.communicate(timeout=60)
    assert p.returncode == 128 + signal.SIGTERM and not ran.exists()


def test_no_command_is_an_error(capsys):
    with pytest.raises(SystemExit) as e:
        own_share.main(["--"])
    assert e.value.code == 2 and "no command" in capsys.readouterr().err


def test_the_command_line_knows_it():
    r = subprocess.run([sys.executable, "-m", "claude_ops.cli", "own-share", "--help"], capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": SRC})
    assert r.returncode == 0 and "--pid-file" in r.stdout, r.stderr
    assert cli


@pytest.mark.skipif(sys.platform != "darwin" or bool(os.environ.get("CI")), reason="needs the launchd of a Mac somebody is logged in to")
def test_the_real_launchd_starts_it_outside_the_callers_tree():
    parent = "import os, subprocess; print(subprocess.run(['/bin/ps', '-o', 'ppid=', '-p', str(os.getppid())], capture_output=True, text=True).stdout.strip())"
    r = subprocess.run([sys.executable, "-m", "claude_ops.own_share", "--", sys.executable, "-c", parent], capture_output=True, text=True,
                       timeout=100, env={**os.environ, "PYTHONPATH": SRC})
    assert (r.returncode, r.stdout, r.stderr) == (0, "1\n", "")


@pytest.mark.skipif(sys.platform != "darwin" or bool(os.environ.get("CI")), reason="needs the launchd of a Mac somebody is logged in to")
@pytest.mark.parametrize("asked, got", [([], 5), (["--nice", "0"], 0)])
def test_the_real_launchd_gives_a_better_priority_than_the_callers(asked, got):
    r = subprocess.run([sys.executable, "-m", "claude_ops.own_share", *asked, "--", sys.executable, "-c", NICE], capture_output=True, text=True,
                       timeout=100, env={**os.environ, "PYTHONPATH": SRC}, preexec_fn=lambda: os.nice(5))
    assert (r.returncode, r.stdout, r.stderr) == (0, f"{got}\n", "")
