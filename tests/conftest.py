import contextlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

_real_kill = os.kill


@pytest.fixture(autouse=True, scope="session")
def _a_time_limit_ends_its_program():
    """A program over its time limit is ended whatever a test puts in place of `os.kill`. subprocess.run ends it
    through `os.kill` and then waits for it with no limit, so while a test's stand-in was there nothing was sent, and
    on a slow machine the whole run waited for ever on one `ps` nobody read. A test that watches `os.kill` still sees
    every call the package makes itself."""
    def send_signal(self, sig):
        self.poll()
        if self.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                _real_kill(self.pid, sig)

    before = subprocess.Popen.send_signal
    subprocess.Popen.send_signal = send_signal
    yield
    subprocess.Popen.send_signal = before


@pytest.fixture(autouse=True, scope="session")
def _no_real_hook_notes(tmp_path_factory):
    """No test writes in the hook chain's folder of the person running the suite. The chain keeps a copy of its settings
    and a note of each step that could not run there, so a test's stand-in step would read as a broken check of theirs."""
    saved = os.environ.get("CLAUDE_OPS_HOOK_CHAIN_STATE")
    os.environ["CLAUDE_OPS_HOOK_CHAIN_STATE"] = str(tmp_path_factory.mktemp("hook-chain"))
    yield
    os.environ.pop("CLAUDE_OPS_HOOK_CHAIN_STATE")
    if saved is not None:
        os.environ["CLAUDE_OPS_HOOK_CHAIN_STATE"] = saved


@pytest.fixture(autouse=True)
def _no_real_merge_gate(monkeypatch, tmp_path_factory):
    """No test asks the approval command of the person running the suite. `claude-ops merge` reads the settings of the
    merge gate at their default path, so that path leads to a file no test wrote, until a test writes its own."""
    from claude_ops.hooks import merge_gate
    monkeypatch.delenv("CLAUDE_OPS_MERGE_GATE_CONFIG", raising=False)
    monkeypatch.setattr(merge_gate, "DEFAULT_CONFIG", str(tmp_path_factory.mktemp("merge-gate") / "merge-gate.json"))


@pytest.fixture(autouse=True, scope="session")
def _no_real_tmux():
    """No test reaches the tmux server of the person running the suite. Inside a tmux pane, tmux
    follows $TMUX before TMUX_TMPDIR, so a test's `tmux kill-server` once ended every session on
    the machine. Every test runs with $TMUX unset and its own TMUX_TMPDIR."""
    saved = {k: os.environ.get(k) for k in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")}
    os.environ.pop("TMUX", None)
    os.environ.pop("TMUX_PANE", None)
    # a short folder: a socket path longer than 104 bytes fails on macOS
    private = tempfile.mkdtemp(prefix="co-", dir="/tmp")
    os.environ["TMUX_TMPDIR"] = private
    yield
    shutil.rmtree(private, ignore_errors=True)
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(autouse=True)
def _no_real_input_locks(monkeypatch, tmp_path):
    """No test takes a chat's input lock on the machine running the suite: every test has its own
    lock folder, through `inject.LOCKS` here and CLAUDE_OPS_INPUT_LOCKS for a process it starts."""
    from claude_ops import inject

    locks = tmp_path / "input-locks"
    monkeypatch.setenv("CLAUDE_OPS_INPUT_LOCKS", str(locks))
    monkeypatch.setattr(inject, "LOCKS", locks)


@pytest.fixture(autouse=True)
def _no_real_meter_store(monkeypatch, tmp_path):
    """No test opens the meter's store of the person running the suite. `meter.connect()` with no path opens
    ~/.local/state/claude-ops/meter.sqlite3, and opening an older store changes its format and makes it read every
    transcript again. Every test gets an empty store in its own folder, through `meter.DB` for this process and
    CLAUDE_OPS_METER_DB for any process it starts. A test that needs another store still names its own."""
    from claude_ops import meter

    store = tmp_path / "meter-store" / "meter.sqlite3"
    monkeypatch.setenv("CLAUDE_OPS_METER_DB", str(store))
    monkeypatch.setattr(meter, "DB", store)

@pytest.fixture(autouse=True)
def _no_real_guide_files(monkeypatch, tmp_path):
    """No test writes the guide files of the person running the suite: `rule_at_act` and `guide_files` keep a list
    for each conversation there, so a test's invented conversation would stand among theirs and change the result
    of the next run. Every test has a folder of its own that does not exist yet."""
    monkeypatch.setenv("CLAUDE_OPS_GUIDE_FILES", str(tmp_path / "guide-files"))


@pytest.fixture
def ps_only(monkeypatch):
    """The kernel gives no list of processes, as off macOS, so the readers ask `ps`, which a test can stand in for."""
    from claude_ops import proclist
    monkeypatch.setattr(proclist, "_libraries", lambda: None)


def write_chat(root: Path, folder: str, sid: str, records: list[dict]) -> Path:
    d = root / folder
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sid}.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in records))
    return p


@pytest.fixture
def chat_tree(tmp_path):
    root = tmp_path / "projects"
    write_chat(root, "-work-alpha", "aaa", [
        {"type": "user", "cwd": "/work/alpha", "gitBranch": "main", "timestamp": "2026-01-01T10:00:00Z",
         "message": {"content": "fix the login page"}},
        {"type": "assistant", "timestamp": "2026-01-01T10:05:00Z", "message": {"content": [{"type": "text", "text": "done"}]}},
        {"customTitle": "alpha-login"},
    ])
    write_chat(root, "-work-beta", "bbb", [
        {"type": "user", "cwd": "/work/beta", "timestamp": "2026-02-01T09:00:00Z",
         "message": {"content": [{"type": "text", "text": "<command-name>/clear</command-name>"}]}},
        {"type": "user", "timestamp": "2026-02-01T09:01:00Z", "message": {"content": "write the backup script"}},
        {"type": "assistant", "timestamp": "2026-02-01T09:30:00Z", "message": {"content": "the word zebra appears here"}},
    ])
    return root
