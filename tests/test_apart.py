import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from claude_ops import apart


@pytest.fixture
def mod(tmp_path, monkeypatch):
    """A module the child can import, from a folder that is only on this process's own path."""
    (tmp_path / "apart_target.py").write_text(textwrap.dedent('''
        import os, sys, time

        def add(a, b=1):
            print("a word on standard output")
            return {"sum": a + b, "pid": os.getpid(), "tuple": (1, 2)}

        def fail(why):
            raise LookupError(why)

        def die():
            print("the last words", file=sys.stderr)
            sys.stderr.flush()
            os._exit(3)

        def not_data():
            return {"open": object()}

        def wait_for(path, started):
            open(started, "w").write(str(os.getpid()))
            while not os.path.exists(path):
                time.sleep(0.05)

        def env():
            return dict(os.environ)
    '''))
    monkeypatch.syspath_prepend(str(tmp_path))
    return "apart_target"


def _alive(pid):
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                          text=True, check=False).stdout.strip()[:1] not in ("", "Z")


def _until(true, seconds=60):
    end = time.monotonic() + seconds
    while not true() and time.monotonic() < end:
        time.sleep(0.05)
    return true()


def test_the_function_runs_in_another_process_and_its_answer_comes_back(mod):
    got = apart.call(f"{mod}:add", {"a": 2, "b": 3})
    assert got["sum"] == 5 and got["pid"] != os.getpid()
    assert got["tuple"] == [1, 2]       # the answer travels as JSON


def test_a_failure_says_why_and_is_never_an_empty_answer(mod):
    with pytest.raises(apart.Failed, match="LookupError: no such chat"):
        apart.call(f"{mod}:fail", {"why": "no such chat"})
    with pytest.raises(apart.Failed, match=r"exit 3\): the last words"):
        apart.call(f"{mod}:die", {})
    with pytest.raises(apart.Failed, match="not JSON serializable"):
        apart.call(f"{mod}:not_data", {})
    with pytest.raises(apart.Failed, match="ModuleNotFoundError"):
        apart.call("no_such_module_here:f", {})
    with pytest.raises(ValueError):
        apart.call("no_function_named", {})


def test_a_child_past_its_limit_is_ended(mod, tmp_path):
    started = tmp_path / "started"
    # the limit is long enough for a Python to start on a busy machine, and the wait never ends by itself
    with pytest.raises(apart.TimedOut, match="still running after 20 s"):
        apart.call(f"{mod}:wait_for", {"path": str(tmp_path / "never"), "started": str(started)}, limit_s=20)
    assert not _alive(int(started.read_text()))


def test_the_child_gets_the_given_environment_and_reads_no_python_variable(mod, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    (other / "apart_target.py").write_text("def env():\n    return 'the wrong module'\n")
    monkeypatch.setenv("PYTHONPATH", str(other))
    monkeypatch.setenv("SECRET", "x")
    monkeypatch.chdir(other)            # nor from the current folder
    got = apart.call(f"{mod}:env", {}, env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(other)})
    assert got["PATH"] == "/usr/bin:/bin" and "SECRET" not in got
    assert apart.call(f"{mod}:env", {})["SECRET"] == "x"


def test_a_child_ends_when_its_caller_has_died(mod, tmp_path):
    started = tmp_path / "started"
    src = str(Path(apart.__file__).resolve().parent.parent)
    code = (f"import sys; sys.path[:0] = [{src!r}, {str(tmp_path)!r}]\nfrom claude_ops import apart\n"
            f"apart.call('{mod}:wait_for', {{'path': {str(tmp_path / 'never')!r}, 'started': {str(started)!r}}})")
    caller = subprocess.Popen([sys.executable, "-c", code])
    try:
        assert _until(lambda: started.exists() and started.read_text())
        child = int(started.read_text())
        assert _alive(child)
    finally:
        caller.kill()
        caller.wait()
    assert _until(lambda: not _alive(child))
