"""Every module reads one transcript folder, and CLAUDE_OPS_PROJECTS moves all of them."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from claude_ops.paths import chat_of, transcripts

NAMES = "chat.PROJECTS, restore.PROJECTS, sessions.ROOT, update.PROJECTS, worktree.PROJECTS"


def read(env: dict[str, str]) -> set[str]:
    code = ("from claude_ops import chat, restore, sessions, update, worktree\n"
            f"print(*map(str, ({NAMES})), sep=chr(10))")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    return set(out.stdout.split())


def test_the_variable_moves_every_module(tmp_path):
    env = {**os.environ, "CLAUDE_OPS_PROJECTS": str(tmp_path)}
    assert read(env) == {str(tmp_path)}


def test_unset_every_module_reads_claude_codes_folder(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_OPS_PROJECTS"}
    env["HOME"] = str(tmp_path)
    assert read(env) == {str(Path(tmp_path) / ".claude" / "projects")}


def test_the_hook_reads_session_ids_from_the_same_folder(tmp_path):
    project = tmp_path / "-project"
    project.mkdir()
    (project / "0d0e0f10-1111-4222-8333-444455556666.jsonl").write_text("")
    code = ("from claude_ops.hooks import no_session_links as h\n"
            "print(*sorted(h.session_ids()), sep=chr(10))")
    env = {**os.environ, "CLAUDE_OPS_PROJECTS": str(tmp_path)}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["0d0e0f10-1111-4222-8333-444455556666"]


def test_a_transcript_names_its_chat_at_any_depth(tmp_path):
    root = tmp_path / "subagents" / "projects"      # a folder above the transcripts may carry the word too
    want = {"-p/s-1.jsonl": ("s-1", False), "-p/s-1/subagents/agent-a.jsonl": ("s-1", True),
            "-p/s-1/subagents/workflows/wf_1-ab/agent-b.jsonl": ("s-1", True)}
    for name in (*want, "-p/s-1/subagents/workflows/wf_1-ab/journal.jsonl", "-p/s-1/tool-results/x.jsonl"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("{}\n")
    assert {str(p.relative_to(root)): chat_of(p) for p in transcripts(root)} == want
    assert list(transcripts(tmp_path / "missing")) == []
