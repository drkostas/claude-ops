"""What the hooks cost on a long call: the time may grow with its length, never with the square of it."""
import json
import time

import pytest

from claude_ops.hooks import chain

HOOKS = ["no_session_links", "public_voice", "protected_checkouts", "merge_gate", "guarded_labels", "plain_voice",
         "held_worktrees", "conflict_markers", "stray_refs", "kept_out", "no_restore", "wide_kill", "clock_ahead",
         "relative_time", "unexplained_words", "stale_status", "quoted_globs", "unwritten_reads", "gone_folders", "busy_logs",
         "held_devices", "helper_acts", "no_way_back", "guide_files", "rtk_rewrite", "rule_at_act", "guide_count"]
SIZE = 20_000
TEXTS = {"one long word": "a" * SIZE, "a word of digits": "0" * SIZE, "a long path": "ab/cd." * (SIZE // 6),
         "words": "plain words " * (SIZE // 12), "spaces": "12:30" + " " * SIZE + "x", "newlines": "12:30" + "\n" * SIZE + "x",
         "short lines": "ab\n" * (SIZE // 3)}


@pytest.mark.parametrize("shape", TEXTS)
def test_a_long_message_costs_every_hook_less_than_a_second(shape, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_CLOCK_AHEAD_CONFIG", "")
    (tmp_path / "gone.jsonl").write_text("".join(json.dumps({"path": f"/work/fix-{i}", "words": "gone"}) + "\n" for i in range(500)))
    monkeypatch.setenv("CLAUDE_OPS_GONE_FOLDERS", str(tmp_path / "gone.jsonl"))       # without a list that hook ends at once
    raw = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(tmp_path),
                      "tool_input": {"command": f"git commit --allow-empty -m '{TEXTS[shape]}'"}})
    (tmp_path / "rules.json").write_text(json.dumps({"r1": "Look first."}))          # and this one without its moments
    (tmp_path / "moments.json").write_text(json.dumps({"rules": "rules.json", "moments": [
        {"name": "bare", "bare": r"\bgit push\b", "rules": ["r1"]}, {"name": "command", "command": r"--force\b", "rules": ["r1"]},
        {"name": "files", "files": r"/kept/.*\.md$", "rules": ["r1"]}, {"name": "folder", "folder": r"/kept(?:/|$)", "rules": ["r1"]}]}))
    given = {name: ["--config", str(tmp_path / "moments.json")] for name in ("rule_at_act", "guide_count")}
    monkeypatch.setenv("CLAUDE_OPS_GUIDE_FILES", str(tmp_path / "state"))
    slow = {}
    for name in HOOKS:
        began = time.process_time()             # the processor's time, so a busy machine changes nothing
        chain.run_module(f"claude_ops.hooks.{name}", given.get(name, []), raw)
        took = time.process_time() - began
        if took > 1:
            slow[name] = round(took, 1)
    assert not slow
