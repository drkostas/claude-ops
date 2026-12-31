"""When a chat may be touched, and how it is restarted in place."""
from __future__ import annotations

import os
import pathlib
import signal
import datetime as dt
import json
import subprocess

import pytest

from claude_ops import update as cu

NOW = dt.datetime(2026, 10, 9, 12, 0, tzinfo=dt.timezone.utc)
MCP_ONLY = {100: {"ppid": 1, "comm": "claude"}, 101: {"ppid": 100, "comm": "node"},
            102: {"ppid": 100, "comm": "/opt/homebrew/bin/uv"}}
WITH_CMD = {**MCP_ONLY, 103: {"ppid": 100, "comm": "/bin/zsh"}}


def ago(s):
    return NOW - dt.timedelta(seconds=s)


def test_idle():
    assert cu.idle(100, MCP_ONLY, ago(120), ago(110), NOW)[0]
    assert not cu.idle(100, WITH_CMD, ago(120), ago(110), NOW)[0]
    assert not cu.idle(100, MCP_ONLY, ago(60), ago(600), NOW)[0]      # written since its turn ended
    assert not cu.idle(100, MCP_ONLY, ago(10), ago(9), NOW)[0]        # turn ended seconds ago
    assert not cu.idle(100, MCP_ONLY, None, ago(9), NOW)[0]           # no transcript: unknown
    assert not cu.idle(100, MCP_ONLY, ago(300), None, NOW)[0]         # no end of turn: wait longer
    assert cu.idle(100, MCP_ONLY, ago(900), None, NOW)[0]
    assert not cu.idle(100, MCP_ONLY, ago(900), None, NOW, prompt_on_screen=False)[0]
    assert cu.idle(100, MCP_ONLY, ago(70), None, NOW, quiet_unhooked_s=60)[0]


def test_a_slash_command_waits_for_the_turn_and_not_for_commands_left_in_the_background():
    ok, why = cu.idle(100, WITH_CMD, ago(120), ago(110), NOW, background_ok=True)
    assert ok and "background" in why
    assert not cu.idle(100, WITH_CMD, ago(120), ago(110), NOW)[0]                       # a restart still waits
    assert not cu.idle(100, WITH_CMD, ago(60), ago(600), NOW, background_ok=True)[0]    # written since: it works
    assert not cu.idle(100, WITH_CMD, ago(10), ago(9), NOW, background_ok=True)[0]      # its turn just ended
    assert not cu.idle(100, WITH_CMD, ago(900), None, NOW, background_ok=True)[0]       # no recorded end


def test_ready_for_a_slash_command_is_not_held_by_a_background_agent(monkeypatch):
    seen = {}
    monkeypatch.setattr(cu, "idle", lambda *a, **k: (seen.update(k) or True, "its turn ended"))
    monkeypatch.setattr(cu, "background_agent", lambda *a, **k: "agent-1")
    monkeypatch.setattr(cu, "last_activity", lambda *a, **k: None)
    monkeypatch.setattr(cu, "transcript_of", lambda *a, **k: None)
    screen = "───\n❯ \n───\n  ⏵⏵ accept edits on"
    assert cu.ready(100, MCP_ONLY, "c", screen, ago(110), NOW, commands={}, background_ok=True)[0]
    assert seen.get("background_ok") is True
    assert not cu.ready(100, MCP_ONLY, "c", screen, ago(110), NOW, commands={})[0]      # an agent holds a restart


def test_a_turn_that_ended_in_an_error_does_not_read_as_working_for_ever():
    # an API error ends the turn without a Stop hook, so the transcript is newer than the last
    # recorded end of turn (portal-local-gguf, 2026-10-11)
    ok, why = cu.idle(100, MCP_ONLY, ago(900), ago(3600), NOW, prompt_on_screen=True)
    assert ok and "error" in why
    assert not cu.idle(100, MCP_ONLY, ago(900), ago(3600), NOW)[0]                  # screen unknown
    assert not cu.idle(100, MCP_ONLY, ago(900), ago(3600), NOW, prompt_on_screen=False)[0]
    assert not cu.idle(100, MCP_ONLY, ago(120), ago(3600), NOW, prompt_on_screen=True)[0]  # recent
    assert not cu.idle(100, WITH_CMD, ago(900), ago(3600), NOW, prompt_on_screen=True)[0]  # a command


def test_may_be_typing():
    assert cu.may_be_typing(30, "iTerm2")
    assert not cu.may_be_typing(30, "Google Chrome")
    assert not cu.may_be_typing(600, "iTerm2")
    assert cu.may_be_typing(None, "Google Chrome")
    assert cu.may_be_typing(30, "Terminal", terminal="Terminal")


def test_last_activity_is_the_last_message(tmp_path):
    t = tmp_path / "x.jsonl"
    t.write_text("\n".join(json.dumps(r) for r in [
        {"type": "user", "timestamp": "2026-10-09T09:00:00Z"},
        {"type": "assistant", "timestamp": "2026-10-09T09:04:10Z"},
        {"type": "system", "subtype": "stop_hook_summary", "timestamp": "2026-10-09T09:04:16Z"},
        {"type": "artifact-autoreact-ledger"}]) + "\n")
    assert cu.last_activity(t) == dt.datetime(2026, 10, 9, 9, 4, 10, tzinfo=dt.timezone.utc)
    with open(t, "a") as f:
        f.write(json.dumps({"type": "queue-operation", "timestamp": "2026-10-09T09:10:00Z"}) + "\n")
    assert cu.last_activity(t).minute == 10
    assert cu.last_activity(None) is None


def test_a_compaction_is_not_activity(tmp_path):
    t = tmp_path / "compacted.jsonl"
    t.write_text("\n".join(json.dumps(r) for r in [
        {"type": "assistant", "timestamp": "2026-10-09T17:36:24Z"},
        {"type": "system", "subtype": "stop_hook_summary", "timestamp": "2026-10-09T17:36:25Z"},
        {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-10-09T18:32:00Z"},
        {"type": "user", "isCompactSummary": True, "isVisibleInTranscriptOnly": True,
         "timestamp": "2026-10-09T18:32:00Z"}]) + "\n")
    assert cu.last_activity(t) == dt.datetime(2026, 10, 9, 17, 36, 24, tzinfo=dt.timezone.utc)


def test_a_local_command_is_not_activity(tmp_path):
    t = tmp_path / "refreshed.jsonl"
    t.write_text("\n".join(json.dumps(r) for r in [
        {"type": "assistant", "timestamp": "2026-10-09T16:02:48Z"},
        {"type": "user", "timestamp": "2026-10-09T16:46:47Z", "message": {"content":
            "<command-name>/reload-plugins</command-name>\n<command-message>reload-plugins</command-message>"}},
        {"type": "user", "isMeta": True, "timestamp": "2026-10-09T16:46:47Z",
         "message": {"content": "<local-command-caveat>The command below was run directly</local-command-caveat>"}},
        {"type": "user", "timestamp": "2026-10-09T16:46:48Z", "message": {"content":
            "<local-command-stdout>Reloaded 4 plugins</local-command-stdout>"}}]) + "\n")
    assert cu.last_activity(t) == dt.datetime(2026, 10, 9, 16, 2, 48, tzinfo=dt.timezone.utc)
    with open(t, "a") as f:                       # a message he types afterwards still counts
        f.write(json.dumps({"type": "user", "timestamp": "2026-10-09T17:00:00Z",
                            "message": {"content": "please check the deploy"}}) + "\n")
    assert cu.last_activity(t).hour == 17



#: what a resumed session writes about the background tasks the restart stopped (the ids are invented)
ORPHAN = ("<task-notification>\n<task-id>b0000001</task-id>\n<task-id>__orphan_summary__:shell</task-id>\n"
          "<status>stopped</status>\n</task-notification>")


def test_a_resumes_note_of_stopped_tasks_is_not_activity(tmp_path):
    t = tmp_path / "resumed.jsonl"
    t.write_text("\n".join(json.dumps(r) for r in [
        {"type": "assistant", "timestamp": "2026-10-09T16:02:48Z"},
        {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-10-09T17:59:22Z", "content": ORPHAN},
        {"type": "queue-operation", "operation": "dequeue", "timestamp": "2026-10-09T17:59:22Z"},
        {"type": "user", "timestamp": "2026-10-09T17:59:22Z", "message": {"content": ORPHAN}},
        {"type": "system", "subtype": "bridge_status", "timestamp": "2026-10-09T17:59:25Z"}]) + "\n")
    # the resume starts no turn, so the session is as quiet as its last turn left it
    assert cu.last_activity(t) == dt.datetime(2026, 10, 9, 16, 2, 48, tzinfo=dt.timezone.utc)
    with open(t, "a") as f:                       # a turn that does follow is seen by its own records
        f.write(json.dumps({"type": "assistant", "timestamp": "2026-10-09T18:00:00Z"}) + "\n")
    assert cu.last_activity(t).hour == 18
    note = ORPHAN.replace("__orphan_summary__:shell", "b0000002")
    t.write_text(json.dumps({"type": "user", "timestamp": "2026-10-09T19:00:00Z", "message": {"content": note}}) + "\n")
    assert cu.last_activity(t).hour == 19         # while a background task's own notification counts


def test_a_resumes_note_of_one_stopped_task_is_not_activity(tmp_path):
    # Claude Code 2.1.358, restarted while one background command ran: the exit queues "was stopped", the resume
    # queues its own note and writes it as a user record for the transcript only. No turn follows (invented ids)
    head = "<task-notification>\n<task-id>b0000003</task-id>\n"
    killed = head + "<status>killed</status>\n<summary>Background command \"wait\" was stopped</summary>\n</task-notification>"
    note = (head + "<status>stopped</status>\n<summary>Background shell command didn't finish before the previous "
            "session ended</summary>\n</task-notification>")
    turn = {"type": "assistant", "timestamp": "2026-10-09T16:02:48Z"}
    ended = dt.datetime(2026, 10, 9, 16, 2, 48, tzinfo=dt.timezone.utc)
    lines = [turn,
             {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-10-09T16:04:00Z", "content": killed},
             {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-10-09T16:04:20Z", "content": note},
             {"type": "queue-operation", "operation": "dequeue", "timestamp": "2026-10-09T16:04:20Z"},
             {"type": "user", "timestamp": "2026-10-09T16:04:22Z", "queueTranscriptOnly": True, "message": {"content": note}}]
    t = tmp_path / "one.jsonl"
    for n in range(2, len(lines) + 1):       # at no moment of the restart does the session read as working
        t.write_text("\n".join(json.dumps(r) for r in lines[:n]) + "\n")
        assert cu.last_activity(t) == ended, n

    def after(record):
        t.write_text("\n".join(json.dumps(r) for r in [turn, record]) + "\n")
        return cu.last_activity(t) != ended
    at = "2026-10-09T16:05:00Z"
    done = killed.replace("killed", "completed")
    # the near misses, which do start a turn
    assert after({"type": "user", "timestamp": at, "message": {"content": killed}})
    assert after({"type": "queue-operation", "operation": "enqueue", "timestamp": at, "content": done})
    assert after({"type": "user", "timestamp": at, "queueTranscriptOnly": False, "message": {"content": done}})
    assert after({"type": "user", "timestamp": at, "message": {"content": "it ended before the previous session ended"}})
    assert after({"type": "user", "timestamp": at, "message": {"content": "read this <task-notification> " + note}})


def test_a_real_queued_message_is_activity(tmp_path):
    # a message typed while the session worked is written as enqueue, dequeue and its own user record;
    # the dequeue is skipped, so the user record that follows is what counts
    t = tmp_path / "queued.jsonl"
    t.write_text("\n".join(json.dumps(r) for r in [
        {"type": "assistant", "timestamp": "2026-10-09T16:02:48Z"},
        {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-10-09T16:05:00Z",
         "content": "please check the deploy"},
        {"type": "queue-operation", "operation": "dequeue", "timestamp": "2026-10-09T16:10:00Z"},
        {"type": "user", "timestamp": "2026-10-09T16:10:01Z",
         "message": {"content": "please check the deploy"}}]) + "\n")
    assert cu.last_activity(t) == dt.datetime(2026, 10, 9, 16, 10, 1, tzinfo=dt.timezone.utc)


def test_last_activity_reads_past_a_long_run_of_bookkeeping(tmp_path):
    t = tmp_path / "deep.jsonl"
    with open(t, "w") as f:
        f.write(json.dumps({"type": "assistant", "timestamp": "2026-10-09T09:00:00Z"}) + "\n")
        for _ in range(400):
            f.write(json.dumps({"type": "artifact-autoreact-ledger", "pad": "x" * 2000}) + "\n")
    assert cu.last_activity(t, first=4096) == dt.datetime(2026, 10, 9, 9, 0, tzinfo=dt.timezone.utc)


def test_resume_line_and_permission_mode():
    assert (cu.resume_line("claude --allow-dangerously-skip-permissions --resume old", "U")
            == "claude --allow-dangerously-skip-permissions --resume U")
    assert cu.resume_line("claude -n x --remote-control x -c", "U") == "claude -n x --remote-control x --resume U"
    started_with_a_prompt = ("claude --allow-dangerously-skip-permissions --name atlas "
                             "You are the atlas chat. Read ~/x.md --permission-mode bypassPermissions "
                             "--resume OLD")
    assert (cu.resume_line(started_with_a_prompt, "U", "bypassPermissions")
            == "claude --allow-dangerously-skip-permissions --name atlas "
               "--permission-mode bypassPermissions --resume U")
    assert cu.resume_line("claude --some-new-flag value", "U") == "claude --resume U"
    # a chat started with its own settings file (a local model, say) stays on it after a restart
    assert (cu.resume_line("claude --settings /s.json -n x", "U")
            == "claude --settings /s.json -n x --resume U")
    assert cu.resume_line("/opt/homebrew/bin/node something", "U") == "claude --resume U"
    assert cu.permission_mode("x\n  ⏵⏵ bypass permissions on (shift+tab to cycle)") == "bypassPermissions"


def test_resume_line_keeps_gives_and_removes_a_chats_own_mcp_servers():
    own = "claude --strict-mcp-config --mcp-config /m/a.json -n x"
    # a chat started with its own MCP servers keeps them across a restart
    assert cu.resume_line(own, "U") == "claude --strict-mcp-config --mcp-config /m/a.json -n x --resume U"
    # a chat started with every server is given its own file from this restart on
    assert (cu.resume_line("claude -n x", "U", mcp_config="/m/x.json")
            == "claude -n x --strict-mcp-config --mcp-config /m/x.json --resume U")
    # another file replaces the one it had, never beside it
    assert (cu.resume_line(own, "U", mcp_config="/m/b.json")
            == "claude --strict-mcp-config --mcp-config /m/b.json -n x --resume U")
    # and False starts it again with every server its configuration names
    assert cu.resume_line(own, "U", mcp_config=False) == "claude -n x --resume U"
    assert cu.resume_line("claude -n x", "U", mcp_config=False) == "claude -n x --resume U"
    # with mcp_strict=False a file joins the configured servers: no --strict-mcp-config, and a chat
    # started strict loses the flag at its restart
    assert (cu.resume_line("claude -n x", "U", mcp_config="/m/x.json", mcp_strict=False)
            == "claude -n x --mcp-config /m/x.json --resume U")
    assert (cu.resume_line(own, "U", mcp_config="/m/b.json", mcp_strict=False)
            == "claude --mcp-config /m/b.json -n x --resume U")
    assert cu.permission_mode("❯ \n────") is None


def test_empty_prompt():
    assert cu.empty_prompt("hello\n───\n❯ \n───\n  ⏵⏵ accept edits on")[0]
    assert not cu.empty_prompt("───\n❯ half a sentence\n───")[0]
    assert not cu.empty_prompt("You have 1 unsent feedback draft\nEnter to review & send · Esc to discard")[0]
    assert not cu.empty_prompt(None)[0]



def test_a_paste_held_in_the_input_line_is_seen_with_its_size():
    # Claude Code shows a long paste it has not sent as one stand-in in its input line
    held = "⏺ Done.\n───\n❯ [Pasted text #24 +20 lines]\n───\n  ⏵⏵ bypass permissions on"
    assert cu.held_paste(held) == 20
    assert cu.empty_prompt(held) == (False, cu.TYPED)
    # the no-break space Claude Code draws after the glyph, and a long paste of one line, which
    # names no count
    assert cu.held_paste("───\n❯\xa0[Pasted text #3 +1 lines]\n───") == 1
    assert cu.held_paste("───\n❯ [Pasted text #3]\n───") == 0
    # a stand-in beside typed words is somebody's message, and so is plain text
    assert cu.held_paste("───\n❯ please read [Pasted text #3 +5 lines]\n───") is None
    assert cu.held_paste("───\n❯ [Pasted text #3 +5 lines] and this\n───") is None
    assert cu.held_paste("───\n❯ half a sentence\n───") is None
    # an empty input line, a stand-in only in the conversation above it, and no screen hold none
    assert cu.held_paste("⏺ It showed [Pasted text #2 +4 lines]\n───\n❯ \n───") is None
    assert cu.held_paste(None) is None and cu.held_paste("") is None
    # a stand-in answered as a dialog's choice is not the input line either
    assert cu.held_paste("Pick one\n❯ 1. [Pasted text #3 +5 lines]\nEnter to select") is None


def test_several_pastes_held_in_the_input_line_are_seen_in_order():
    # three pastes that each lost their Enter sit side by side as three stand-ins
    three = ("⏺ Done.\n───\n❯ [Pasted text #177 +5 lines][Pasted text #178 +19 lines]"
             "[Pasted text #179 +27 lines]\n───\n  ⏵⏵ bypass permissions on")
    assert cu.held_pastes(three) == [5, 19, 27]
    assert cu.empty_prompt(three) == (False, cu.TYPED)
    # held_paste keeps its meaning: one stand-in and nothing else
    assert cu.held_paste(three) is None
    # a space between them, a one-line paste among them, and a single one
    assert cu.held_pastes("───\n❯\xa0[Pasted text #1 +2 lines] [Pasted text #2]\n───") == [2, 0]
    assert cu.held_pastes("───\n❯ [Pasted text #24 +20 lines]\n───") == [20]
    # a line too long for the pane goes on in the next screen line, up to the box's lower edge
    wrapped = "───\n❯ [Pasted text #7 +5 lines][Pasted text #8 +19 lines]\n  [Pasted text #9 +27 lines]\n───"
    assert cu.held_pastes(wrapped) == [5, 19, 27]
    # typed words anywhere among them make it somebody's message
    assert cu.held_pastes("───\n❯ [Pasted text #1 +2 lines] see [Pasted text #2 +3 lines]\n───") is None
    assert cu.held_pastes("───\n❯ [Pasted text #1 +2 lines]\n  and this\n───") is None
    assert cu.held_pastes("───\n❯ \n───") is None and cu.held_pastes(None) is None
    assert cu.held_pastes("Pick one\n❯ 1. [Pasted text #3 +5 lines]\nEnter to select") is None

def test_a_paste_still_open_is_not_an_empty_input_line():
    # a paste whose end marker has not arrived: the input line reads empty, and the hint under the box
    # belongs to the paste being read, so a paste or a typed command now would join it
    open_paste = ("  line 15 of the notes\n  line 16 of the notes\n" + "─" * 40 + "\n❯\xa0\n" + "─" * 40
                  + "\n  paste again to expand")
    assert cu.paste_open(open_paste)
    assert cu.empty_prompt(open_paste) == (False, cu.PASTE_OPEN)
    # the same hint under a stand-in is a paste that ended and waits for its Enter (held_paste)
    ended = "───\n❯ [Pasted text #1 +16 lines]\n───\n  paste again to expand"
    assert not cu.paste_open(ended) and cu.empty_prompt(ended) == (False, cu.TYPED)
    # an empty line with the usual footer, the hint only in the conversation above, and no screen
    assert not cu.paste_open("hello\n❯ \n───\n  ⏵⏵ bypass permissions on")
    assert not cu.paste_open("⏺ it said paste again to expand\n───\n❯ \n───\n  ⏵⏵ bypass permissions on")
    assert not cu.paste_open(None) and not cu.paste_open("")


#: the menu a session opens for /remote-control while its Remote Control is on (the link is invented)
RC_MENU_SCREEN = """⏺ Done, the tests pass.

   This session is available in the Claude mobile app and at https://example.org/s/abc123.

     Disconnect this session
     Show QR code   Scan with your phone to open this session
   ❯ Continue

   Enter to select · Esc to continue
"""


def test_the_remote_control_menu_is_seen_and_reads_as_a_question():
    assert cu.rc_menu(RC_MENU_SCREEN)
    # its "❯ Continue" is the menu's cursor, not text typed into the input line
    assert cu.empty_prompt(RC_MENU_SCREEN) == (False, cu.ASKING)
    closed = ("⏺ Done, the tests pass.\n  /remote-control is active · Continue here, on your phone, "
              "or at https://example.org/s/abc123\n───\n❯ \n───\n  ⏵⏵ accept edits on")
    assert not cu.rc_menu(closed) and cu.empty_prompt(closed)[0]
    # the same words in a conversation are no menu, and neither is another menu that continues
    talk = "⏺ It offers Disconnect this session, and Esc to continue.\n───\n❯ \n───\n  ⏵⏵ accept edits on"
    assert not cu.rc_menu(talk) and cu.empty_prompt(talk)[0]
    other = "Pick one\n❯ First\n  Second\nEnter to select · Esc to continue"
    assert not cu.rc_menu(other) and cu.empty_prompt(other) == (False, cu.ASKING)
    assert not cu.rc_menu(None) and not cu.rc_menu("")


def test_the_remote_control_menu_with_the_newer_close_hint_is_seen():
    """Newer versions end the same menu with "Esc to close". A reader that knew only "Esc to continue"
    left it open, and the session took no message until a person pressed Escape."""
    newer = RC_MENU_SCREEN.replace("Enter to select · Esc to continue", "Esc to close")
    assert cu.rc_menu(newer)
    assert cu.empty_prompt(newer) == (False, cu.ASKING)
    assert cu.rc_menu(RC_MENU_SCREEN.replace("Esc to continue", "Esc to close"))
    # the words in a conversation, above an input line, are still no menu
    talk = "⏺ The menu offers Disconnect this session, Esc to close.\n───\n❯ \n───\n  ⏵⏵ accept edits on"
    assert not cu.rc_menu(talk) and cu.empty_prompt(talk)[0]


RULE = "\x1b[38;5;244m" + "─" * 40
FOOTER = "\x1b[39m  \x1b[38;5;211m⏵⏵ bypass permissions on\x1b[38;5;246m (shift+tab to cycle)\x1b[39m"


def test_a_suggested_prompt_is_not_typed_text():
    # Claude Code draws a suggested next prompt dim after the ❯; real typing is plain text
    suggested = "\n".join([RULE, "\x1b[39m❯\xa0\x1b[2mrun the tests again\x1b[0m", RULE, FOOTER])
    assert cu.empty_prompt(cu.plain_screen(suggested)) == (True, "its input line is empty")
    typed = "\n".join([RULE, "\x1b[38;5;246m\x1b[48;5;237m❯ \x1b[38;5;231mhalf a sentence\x1b[39m", RULE, FOOTER])
    assert cu.empty_prompt(cu.plain_screen(typed)) == (False, cu.TYPED)
    both = "\n".join([RULE, "\x1b[39m❯ half\x1b[2m a suggestion\x1b[22m", RULE])
    assert cu.plain_screen(both).splitlines()[1] == "❯ half"


def test_plain_screen_keeps_everything_off_the_input_line():
    # a dim hint outside the input line still names a dialog
    dialog = "Allow this edit?\n\x1b[2mEnter to confirm · Esc to cancel\x1b[0m"
    assert cu.plain_screen(dialog) == "Allow this edit?\nEnter to confirm · Esc to cancel"
    assert cu.empty_prompt(cu.plain_screen(dialog)) == (False, cu.ASKING)
    # a 2 inside a 24-bit colour is a colour, not dim, and dim carries over a line break
    assert cu.plain_screen("\x1b[38;2;2;2;2m❯ typed") == "❯ typed"
    assert cu.plain_screen("\x1b[2mhint\n❯\xa0ghost\x1b[0m") == "hint\n❯"
    assert cu.plain_screen("\x1b]8;;https://example.org\x07link\x1b]8;;\x07") == "link"


def test_screen_of_a_tmux_pane_reads_it_styled(monkeypatch):
    seen = []

    def fake(argv, **k):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "\x1b[39m❯\xa0\x1b[2mrun the tests again\x1b[0m\n", "")

    monkeypatch.setattr(subprocess, "run", fake)
    assert cu.screen_of("tmux", "chat-a") == "❯\xa0\n"
    assert "-e" in seen[0]


def test_transcript_of_finds_the_newest(tmp_path):
    (tmp_path / "-a").mkdir()
    (tmp_path / "-a" / "ID.jsonl").write_text("x")
    assert cu.transcript_of("ID", tmp_path) == tmp_path / "-a" / "ID.jsonl"
    assert cu.transcript_of("NONE", tmp_path) is None


def test_the_mac_readings_carry_the_env(monkeypatch):
    seen = []

    def fake(argv, **k):
        seen.append(k.get("env"))
        out = {"/usr/sbin/ioreg": '"HIDIdleTime" = 5000000000\n', "/usr/bin/osascript": "❯ \n"}.get(
            argv[0], '"LSDisplayName"="iTerm2"\n')
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(subprocess, "run", fake)
    env = {"PATH": "/usr/bin:/bin"}
    assert cu.seconds_since_input(env=env) == 5.0
    assert cu.front_app(env=env) == "iTerm2"
    assert cu.screen_of("iterm", "ABC", env=env) == "❯ \n"
    assert seen and all(e is env for e in seen)


def test_restart_iterm_terminates_waits_and_types_the_resume_line(monkeypatch):
    killed, typed = [], []
    state = {"claude": True}
    monkeypatch.setattr(cu, "screen_of", lambda kind, h, env=None: "⏵⏵ plan mode on")
    monkeypatch.setattr(cu, "process_args", lambda pid, env=None: "claude -n soma --resume OLD")
    monkeypatch.setattr(cu.os, "kill", lambda pid, sig: (killed.append(pid), state.update(claude=False)))
    monkeypatch.setattr(cu._inject, "iterm_sessions", lambda env=None: {
        "ABC": {"name": "soma (2.1.294)" if state["claude"] else "soma (-zsh)"}})

    def send(sid, text, enter, env=None):
        typed.append(text)
        state["claude"] = True
        return True, "sent"

    monkeypatch.setattr(cu._inject, "send_iterm", send)
    monkeypatch.setattr(cu.time, "sleep", lambda s: None)
    ok, how = cu.restart_iterm(100, "ABC", "/work/soma", "NEW", stop_s=5, back_s=5)
    assert ok and killed == [100]
    assert typed == ["cd /work/soma && claude -n soma --permission-mode plan --resume NEW"]


def test_restart_iterm_comes_back_in_the_mode_the_supervisor_chooses(monkeypatch):
    typed, state = [], {"claude": True}
    monkeypatch.setattr(cu, "screen_of", lambda kind, h, env=None: "⏵⏵ accept edits on")
    monkeypatch.setattr(cu, "process_args", lambda pid, env=None: "claude -n soma --resume OLD")
    monkeypatch.setattr(cu.os, "kill", lambda pid, sig: state.update(claude=False))
    monkeypatch.setattr(cu._inject, "iterm_sessions", lambda env=None: {
        "ABC": {"name": "soma (2.1.294)" if state["claude"] else "soma (-zsh)"}})
    monkeypatch.setattr(cu._inject, "send_iterm",
                        lambda sid, text, enter, env=None: (typed.append(text), state.update(claude=True)) and (True, "sent"))
    monkeypatch.setattr(cu.time, "sleep", lambda s: None)
    seen = []
    ok, _ = cu.restart_iterm(100, "ABC", "/work/soma", "NEW", stop_s=5, back_s=5,
                             choose_mode=lambda m: seen.append(m) or ("plan" if m == "plan" else "bypassPermissions"))
    assert ok and seen == ["acceptEdits"]
    assert typed == ["cd /work/soma && claude -n soma --permission-mode bypassPermissions --resume NEW"]


def test_remote_control_of_reads_the_newest_bridge_status(tmp_path):
    t = tmp_path / "chat.jsonl"
    active = {"type": "system", "subtype": "bridge_status",
              "content": "/remote-control is active · Continue here, on your phone"}
    blocked = {"type": "system", "subtype": "informational",
               "content": "Remote Control not started here · another Claude Code has it"}
    t.write_text(json.dumps(active) + "\n" + json.dumps(blocked) + "\n")
    # the newest bridge_status decides; a note that it could not start here is not the user turning it off
    assert cu.remote_control_of(t) is True
    t.write_text(json.dumps(active) + "\n" + json.dumps(
        {"type": "system", "subtype": "bridge_status", "content": "/remote-control is off"}) + "\n")
    assert cu.remote_control_of(t) is False
    t.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
    assert cu.remote_control_of(t) is False
    assert cu.remote_control_of(None) is False
    assert cu.remote_control_of(tmp_path / "missing.jsonl") is False


def test_resume_line_keeps_remote_control_switched_on_inside_the_chat():
    started = "claude --allow-dangerously-skip-permissions -n ops-core"
    assert (cu.resume_line(started, "U", remote_control=True)
            == "claude --allow-dangerously-skip-permissions -n ops-core --remote-control ops-core --resume U")
    assert (cu.resume_line("claude --allow-dangerously-skip-permissions", "U", "bypassPermissions",
                           remote_control=True)
            == "claude --allow-dangerously-skip-permissions --remote-control --permission-mode bypassPermissions --resume U")
    assert (cu.resume_line("claude", "U", remote_control="core")
            == "claude --remote-control core --resume U")
    # started with the flag: kept once, never doubled
    assert (cu.resume_line("claude -n x --remote-control x", "U", remote_control=True)
            == "claude -n x --remote-control x --resume U")
    assert cu.resume_line("claude -n x", "U") == "claude -n x --resume U"


def _chat_dir(tmp_path, chat_id="C1"):
    proj = tmp_path / "projects" / "-work-x"
    proj.mkdir(parents=True)
    (proj / f"{chat_id}.jsonl").write_text(json.dumps({"type": "user", "timestamp": "2026-10-09T11:00:00Z"}) + "\n")
    return tmp_path / "projects", proj


def test_title_of_is_the_newest_custom_title(tmp_path):
    t = tmp_path / "c.jsonl"
    t.write_text("\n".join(json.dumps(r) for r in (
        {"type": "custom-title", "customTitle": "old"}, {"type": "user"},
        {"type": "custom-title", "customTitle": "stats-chat"})) + "\n")
    assert cu.title_of(t) == "stats-chat"
    assert cu.title_of(None) is None and cu.title_of(tmp_path / "missing.jsonl") is None


def test_a_background_agent_keeps_a_chat_busy(tmp_path):
    projects, proj = _chat_dir(tmp_path)
    assert cu.background_agent("C1", projects=projects) is None
    sub = proj / "C1" / "subagents"
    sub.mkdir(parents=True)
    f = sub / "agent-a1.jsonl"
    f.write_text("{}\n")
    assert cu.background_agent("C1", projects=projects) == "agent-a1"
    old = f.stat().st_mtime - 3600
    import os
    os.utime(f, (old, old))
    assert cu.background_agent("C1", projects=projects) is None


def test_a_running_workflow_keeps_a_chat_busy(tmp_path):
    import os
    projects, proj = _chat_dir(tmp_path)
    run = proj / "C1" / "subagents" / "workflows" / "wf_0001"
    run.mkdir(parents=True)
    agent = run / "agent-b2.jsonl"
    agent.write_text("{}\n")
    assert cu.background_agent("C1", projects=projects) == "workflows/wf_0001/agent-b2", \
        "a workflow's agent writing one folder deeper is working"
    journal = run / "journal.jsonl"
    journal.write_text('{"type":"started"}\n')
    old = agent.stat().st_mtime - 600
    os.utime(agent, (old, old))
    assert cu.background_agent("C1", projects=projects) == "workflow wf_0001", \
        "between phases no agent writes, and the run still counts while its journal is recent"
    state = proj / "C1" / "workflows" / "wf_0001.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"status": "completed"}')
    assert cu.background_agent("C1", projects=projects) is None, "a run with a final state is over"
    state.unlink()
    stale = journal.stat().st_mtime - 7200
    os.utime(journal, (stale, stale))
    assert cu.background_agent("C1", projects=projects) is None, \
        "a run whose process died without a final state does not hold the chat for ever"


def test_ready_names_a_question_waiting_for_the_person(tmp_path, monkeypatch):
    projects, _ = _chat_dir(tmp_path)
    asking = "❯ 1. Digest them (Recommended)\n  2. Push them too\nEnter to select · Esc to cancel\n"
    ok, why = cu.ready(100, MCP_ONLY, "C1", asking, ago(3600), NOW, projects=projects)
    assert not ok and "question" in why
    monkeypatch.setattr(cu, "last_activity", lambda p: ago(120))
    ok, why = cu.ready(100, MCP_ONLY, "C1", "ok\n───\n❯ \n───\n", ago(110), NOW, projects=projects)
    assert ok, why
    assert not cu.ready(100, WITH_CMD, "C1", "ok\n───\n❯ \n───\n", ago(110), NOW, projects=projects)[0]
    agent = projects / "-work-x" / "C1" / "subagents"
    agent.mkdir(parents=True)
    (agent / "agent-b2.jsonl").write_text("{}\n")
    monkeypatch.setattr(cu.time, "time", lambda: NOW.timestamp())
    import os
    os.utime(agent / "agent-b2.jsonl", (NOW.timestamp() - 10, NOW.timestamp() - 10))
    ok, why = cu.ready(100, MCP_ONLY, "C1", "ok\n───\n❯ \n───\n", ago(110), NOW, projects=projects)
    assert not ok and "agent-b2" in why


def test_tmux_name_keeps_only_safe_characters():
    assert cu.tmux_name("ops-core", "abc") == "claude-ops-core"
    assert cu.tmux_name("my.chat:1", "abc") == "claude-my-chat-1"
    assert cu.tmux_name(None, "2296e6b7-452a") == "claude-2296e6b7"


def test_restart_tmux_resumes_inside_the_same_pane(monkeypatch):
    monkeypatch.setattr(cu, "process_folder", lambda pid, env=None: None)
    killed, typed = [], []
    state = {"claude": True}
    monkeypatch.setattr(cu.os, "kill", lambda pid, sig: (killed.append(pid), state.update(claude=False)))
    monkeypatch.setattr(cu._inject, "tmux_sessions", lambda env=None: {
        "claude-x": {"name": "claude-x", "command": "2.1.296" if state["claude"] else "zsh"}})

    def send(name, text, enter, env=None):
        typed.append((name, text))
        state["claude"] = True
        return True, ""

    monkeypatch.setattr(cu._inject, "send_tmux", send)
    monkeypatch.setattr(cu.time, "sleep", lambda s: None)
    ok, how = cu.restart_tmux(200, "claude-x", "U", command="claude --resume U -n x", stop_s=5, back_s=5)
    assert ok and killed == [200] and typed == [("claude-x", "claude --resume U -n x")]
    # no new session is made: the only tmux call that changes anything is the typing into its pane


def _renamed(tmp_path, chat_id="NEW"):
    """A transcript started as `garden` and renamed `garden-core` later."""
    t = tmp_path / f"{chat_id}.jsonl"
    t.write_text("\n".join(json.dumps(r) for r in (
        {"type": "custom-title", "customTitle": "garden"}, {"type": "user", "message": {"content": "hi"}},
        {"type": "custom-title", "customTitle": "garden-core"})) + "\n")
    return t


def test_restart_iterm_keeps_a_rename(monkeypatch, tmp_path):
    typed, state = [], {"claude": True}
    t = _renamed(tmp_path)
    monkeypatch.setattr(cu, "transcript_of", lambda chat_id, projects=None: t)
    monkeypatch.setattr(cu, "screen_of", lambda kind, h, env=None: "")
    monkeypatch.setattr(cu, "process_args", lambda pid, env=None: "claude -n garden --remote-control garden --resume OLD")
    monkeypatch.setattr(cu.os, "kill", lambda pid, sig: state.update(claude=False))
    monkeypatch.setattr(cu._inject, "iterm_sessions", lambda env=None: {
        "ABC": {"name": "garden (2.1.294)" if state["claude"] else "garden (-zsh)"}})
    monkeypatch.setattr(cu._inject, "send_iterm", lambda sid, text, enter, env=None: (
        typed.append(text), state.update(claude=True)) and (True, "sent"))
    monkeypatch.setattr(cu.time, "sleep", lambda s: None)
    cu.restart_iterm(100, "ABC", "/work/garden", "NEW", stop_s=5, back_s=5)
    # the old -n would be written back as the chat's title and undo the rename
    assert typed == ["cd /work/garden && claude -n garden-core --remote-control garden-core --resume NEW"]


def test_restart_tmux_keeps_a_rename(monkeypatch, tmp_path):
    monkeypatch.setattr(cu, "process_folder", lambda pid, env=None: None)
    typed, state = [], {"claude": True}
    t = _renamed(tmp_path)
    monkeypatch.setattr(cu, "transcript_of", lambda chat_id, projects=None: t)
    monkeypatch.setattr(cu, "screen_of", lambda kind, h, env=None: "")
    monkeypatch.setattr(cu, "process_args", lambda pid, env=None: "claude -n garden --resume OLD")
    monkeypatch.setattr(cu.os, "kill", lambda pid, sig: state.update(claude=False))
    monkeypatch.setattr(cu._inject, "tmux_sessions", lambda env=None: {
        "claude-garden": {"name": "claude-garden", "command": "2.1.296" if state["claude"] else "zsh"}})
    monkeypatch.setattr(cu._inject, "send_tmux", lambda name, text, enter, env=None: (
        typed.append(text), state.update(claude=True)) and (True, ""))
    monkeypatch.setattr(cu.time, "sleep", lambda s: None)
    cu.restart_tmux(200, "claude-garden", "NEW", stop_s=5, back_s=5)
    assert typed == ["claude -n garden-core --resume NEW"]


def _tmux_pane(monkeypatch, killed, typed):
    state = {"claude": True}
    monkeypatch.setattr(cu.os, "kill", lambda pid, sig: (killed.append(pid), state.update(claude=False)))
    monkeypatch.setattr(cu._inject, "tmux_sessions", lambda env=None: {
        "claude-x": {"name": "claude-x", "command": "2.1.296" if state["claude"] else "zsh"}})
    monkeypatch.setattr(cu._inject, "send_tmux", lambda name, text, enter, env=None: (
        typed.append(text), state.update(claude=True)) and (True, ""))
    monkeypatch.setattr(cu.time, "sleep", lambda s: None)


def test_restart_tmux_enters_the_folder_before_it_resumes(monkeypatch, tmp_path):
    # a pane's shell keeps the folder it entered: one deleted and made again at the same path makes
    # `claude --resume` exit at once, so the line enters the folder now at that path first
    killed, typed = [], []
    _tmux_pane(monkeypatch, killed, typed)
    work = tmp_path / "my work"
    work.mkdir()
    monkeypatch.setattr(cu, "process_folder", lambda pid, env=None: str(work))
    ok, _how = cu.restart_tmux(200, "claude-x", "U", command="claude --resume U", stop_s=5, back_s=5)
    assert ok and killed == [200] and typed == [f"cd '{work}' && claude --resume U"]
    typed.clear()
    other = tmp_path / "given"
    other.mkdir()
    cu.restart_tmux(200, "claude-x", "U", command="claude --resume U", stop_s=5, back_s=5, cwd=str(other))
    assert typed == [f"cd {other} && claude --resume U"]


def test_restart_tmux_ends_nothing_when_its_folder_is_gone(monkeypatch, tmp_path):
    killed, typed = [], []
    _tmux_pane(monkeypatch, killed, typed)
    gone = tmp_path / "removed"
    monkeypatch.setattr(cu, "process_folder", lambda pid, env=None: str(gone))
    ok, how = cu.restart_tmux(200, "claude-x", "U", command="claude --resume U", stop_s=5, back_s=5)
    assert not ok and killed == [] and typed == [] and "no longer exists" in how


def test_process_folder_reads_this_process(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert os.path.realpath(cu.process_folder(os.getpid())) == os.path.realpath(tmp_path)
    assert cu.process_folder(2 ** 22 + 7) is None


def test_title_and_remote_control_are_read_from_the_end(tmp_path):
    t = tmp_path / "long.jsonl"
    filler = json.dumps({"type": "assistant", "message": {"content": "x" * 900}}) + "\n"
    with t.open("w") as f:
        f.write(json.dumps({"type": "custom-title", "customTitle": "first"}) + "\n")
        f.write(json.dumps({"type": "system", "subtype": "bridge_status", "content": "/remote-control is active"}) + "\n")
        f.write(filler * 3000)   # about 3 MB, so the records sit several read blocks back
        f.write(json.dumps({"type": "custom-title", "customTitle": "renamed"}) + "\n")
        f.write(filler * 3000)
    assert cu.title_of(t) == "renamed"
    assert cu.remote_control_of(t) is True
    with t.open("a") as f:
        f.write(json.dumps({"type": "system", "subtype": "bridge_status", "content": "/remote-control is off"}) + "\n")
    assert cu.remote_control_of(t) is False


def test_restart_tmux_reports_a_claude_that_will_not_stop(monkeypatch):
    monkeypatch.setattr(cu, "process_folder", lambda pid, env=None: None)
    monkeypatch.setattr(cu.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(cu._inject, "tmux_sessions", lambda env=None: {"claude-x": {"command": "2.1.296"}})
    monkeypatch.setattr(cu.time, "sleep", lambda s: None)
    ok, how = cu.restart_tmux(200, "claude-x", "U", command="claude", stop_s=0.01, back_s=0.01)
    assert not ok and "did not stop" in how


def test_restart_into_tmux_types_one_line_into_the_same_tab(monkeypatch):
    killed, typed = [], []
    state = {"claude": True, "tmux": False}
    monkeypatch.setattr(cu._chat, "server_context", lambda env=None: "iterm")
    monkeypatch.setattr(cu, "screen_of", lambda kind, h, env=None: "⏵⏵ accept edits on")
    monkeypatch.setattr(cu, "process_args", lambda pid, env=None: "claude --allow-dangerously-skip-permissions")
    monkeypatch.setattr(cu, "transcript_of", lambda cid, projects=None: None)
    monkeypatch.setattr(cu.os, "kill", lambda pid, sig: (killed.append(pid), state.update(claude=False)))
    monkeypatch.setattr(cu._inject, "iterm_sessions", lambda env=None: {
        "TAB": {"name": "atlas (node)" if state["claude"] else "atlas (-zsh)"}})
    monkeypatch.setattr(cu._inject, "tmux_sessions", lambda env=None: (
        {"claude-atlas": {"command": "2.1.296"}} if state["tmux"] else {}))

    def send(sid, text, enter, env=None):
        typed.append((sid, text))
        state["tmux"] = True
        return True, ""

    monkeypatch.setattr(cu._inject, "send_iterm", send)
    monkeypatch.setattr(cu.time, "sleep", lambda s: None)
    ok, detail = cu.restart_into_tmux(300, "TAB", "/work/project", "C5", title="atlas", stop_s=5, back_s=5)
    assert ok and detail == {"tmux": "claude-atlas", "tab": "TAB", "shown": "plain tmux"}
    assert killed == [300] and len(typed) == 1 and typed[0][0] == "TAB"
    line = typed[0][1]
    assert "new-session -d -s claude-atlas" in line and "attach -t claude-atlas" in line
    assert "set-titles on" in line and "--remote-control atlas" in line
    assert "--permission-mode acceptEdits" in line and "--resume C5" in line


# ------------------------------------------------------------------ a read that timed out is "not yet"

class _TimesOut:
    """A stand-in for `inject.tmux_sessions` whose next `left` reads raise TimeoutError, as a tmux
    server that has not answered in time does, and whose other reads give `answer()`."""

    def __init__(self, answer, left=0):
        self.answer, self.left, self.timeouts = answer, left, 0

    def __call__(self, env=None):
        if self.left:
            self.left -= 1
            self.timeouts += 1
            raise TimeoutError("tmux list-sessions did not answer")
        return self.answer()


def _restart_tmux_world(monkeypatch, before_send, after_send):
    """restart_tmux against a pane that runs Claude until its process is ended, and Claude again once
    the resume line is typed. `before_send` and `after_send` are how many reads time out first in the
    wait for the shell and in the wait for Claude to come back (None: every read times out)."""
    state = {"claude": True}
    monkeypatch.setattr(cu, "process_folder", lambda pid, env=None: None)
    monkeypatch.setattr(cu.os, "kill", lambda pid, sig: state.update(claude=False))
    reader = _TimesOut(lambda: {"claude-x": {"name": "claude-x", "command": "2.1.296" if state["claude"] else "zsh"}},
                       left=10 ** 9 if before_send is None else before_send)
    typed = []

    def send(name, text, enter, env=None):
        typed.append(text)
        state["claude"] = True
        reader.left = 10 ** 9 if after_send is None else after_send
        return True, ""

    monkeypatch.setattr(cu._inject, "tmux_sessions", reader)
    monkeypatch.setattr(cu._inject, "send_tmux", send)
    monkeypatch.setattr(cu.time, "sleep", lambda s: None)
    return reader, typed


def test_restart_tmux_waits_through_a_session_list_that_timed_out(monkeypatch):
    """The chat's process is already ended when restart_tmux waits, so a slow tmux read is "not yet",
    never the end of the restart: once tmux answers again, both waits finish as before."""
    reader, typed = _restart_tmux_world(monkeypatch, before_send=1, after_send=1)
    ok, how = cu.restart_tmux(200, "claude-x", "U", command="claude --resume U", stop_s=5, back_s=5)
    assert ok and how == "tmux claude-x resumed in its own pane"
    assert typed == ["claude --resume U"] and reader.timeouts == 2


def test_restart_tmux_gives_up_at_its_deadlines_while_every_read_times_out(monkeypatch):
    reader, typed = _restart_tmux_world(monkeypatch, before_send=None, after_send=0)
    ok, how = cu.restart_tmux(200, "claude-x", "U", command="claude", stop_s=0.01, back_s=5)
    assert not ok and how == "Claude did not stop in claude-x within 0 seconds"
    assert typed == [] and reader.timeouts >= 1
    reader, typed = _restart_tmux_world(monkeypatch, before_send=0, after_send=None)
    ok, how = cu.restart_tmux(200, "claude-x", "U", command="claude", stop_s=5, back_s=0.01)
    assert not ok and how == "claude-x did not come back to Claude within 0 seconds"
    assert typed == ["claude"] and reader.timeouts >= 1


def _into_tmux_world(monkeypatch, after_send):
    """restart_into_tmux from an iTerm2 tab, where the reads of the new tmux session after the typing
    time out `after_send` times first (None: every one does)."""
    state = {"claude": True, "tmux": False}
    monkeypatch.setattr(cu._chat, "server_context", lambda env=None: "iterm")
    monkeypatch.setattr(cu, "screen_of", lambda kind, h, env=None: "⏵⏵ accept edits on")
    monkeypatch.setattr(cu, "process_args", lambda pid, env=None: "claude")
    monkeypatch.setattr(cu, "transcript_of", lambda cid, projects=None: None)
    monkeypatch.setattr(cu.os, "kill", lambda pid, sig: state.update(claude=False))
    monkeypatch.setattr(cu._inject, "iterm_sessions", lambda env=None: {
        "TAB": {"name": "atlas (node)" if state["claude"] else "atlas (-zsh)"}})
    reader = _TimesOut(lambda: {"claude-atlas": {"command": "2.1.296"}} if state["tmux"] else {})

    def send(sid, text, enter, env=None):
        state["tmux"] = True
        reader.left = 10 ** 9 if after_send is None else after_send
        return True, ""

    monkeypatch.setattr(cu._inject, "tmux_sessions", reader)
    monkeypatch.setattr(cu._inject, "send_iterm", send)
    monkeypatch.setattr(cu.time, "sleep", lambda s: None)
    return reader


def test_restart_into_tmux_waits_through_a_session_list_that_timed_out(monkeypatch):
    reader = _into_tmux_world(monkeypatch, after_send=1)
    ok, detail = cu.restart_into_tmux(300, "TAB", "/work/project", "C5", title="atlas", stop_s=5, back_s=5)
    assert ok and detail == {"tmux": "claude-atlas", "tab": "TAB", "shown": "plain tmux"}
    assert reader.timeouts == 1


def test_restart_into_tmux_gives_up_at_its_deadline_while_every_read_times_out(monkeypatch):
    reader = _into_tmux_world(monkeypatch, after_send=None)
    ok, detail = cu.restart_into_tmux(300, "TAB", "/work/project", "C5", title="atlas", stop_s=5, back_s=0.01)
    assert not ok and detail == {"step": "resume", "tmux": "claude-atlas",
                                 "why": "the chat did not come back in tmux within 0 seconds"}
    assert reader.timeouts >= 1


def test_a_wait_counts_only_a_timeout_as_not_yet():
    """A timed-out reading is "not yet". Any other error, a missing program for one, keeps its meaning
    and ends the wait at once."""
    reads = iter([TimeoutError("slow"), True])

    def once_slow():
        r = next(reads)
        if isinstance(r, Exception):
            raise r
        return r

    assert cu._wait(once_slow, 5) is True
    assert cu._wait(lambda: (_ for _ in ()).throw(TimeoutError("slow")), 0.01) is False
    with pytest.raises(FileNotFoundError):
        cu._wait(lambda: (_ for _ in ()).throw(FileNotFoundError("tmux")), 5)


def test_restart_into_tmux_refuses_a_server_that_cannot_script_iterm(monkeypatch):
    monkeypatch.setattr(cu._chat, "server_context", lambda env=None: "outside")
    monkeypatch.setattr(cu.os, "kill", lambda pid, sig: (_ for _ in ()).throw(AssertionError("killed")))
    ok, detail = cu.restart_into_tmux(300, "TAB", "/w", "C5", title="atlas")
    assert not ok and detail["step"] == "check" and "iTerm2" in detail["why"]


def test_front_app_gives_the_name_or_the_bundle_id(monkeypatch):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        out = {"front": "ASN:0x0-0x1234:\n",
               "name": '"LSDisplayName"="iTerm2"\n',
               "bundleid": '"CFBundleIdentifier"="com.googlecode.iterm2"\n'}
        key = "front" if argv[1] == "front" else argv[3]
        return subprocess.CompletedProcess(argv, 0, out[key], "")

    monkeypatch.setattr(cu.subprocess, "run", run)
    assert cu.front_app() == "iTerm2"
    assert cu.front_app(bundle_id=True) == "com.googlecode.iterm2"


def _assistant(model, effort, *, requested=None, sidechain=False):
    r = {"type": "assistant", "isSidechain": sidechain, "message": {"model": model}, "effort": effort}
    if requested:
        r["requestedModel"] = requested
    return json.dumps(r)


def test_model_of_reads_the_newest_turn_of_the_chat_itself(tmp_path):
    t = tmp_path / "c.jsonl"
    t.write_text("\n".join([
        _assistant("claude-opus-5-5", "medium"),
        json.dumps({"type": "user", "message": {"content": "/model"}}),
        _assistant("claude-sonnet-5", "high", requested="claude-sonnet-5[1m]"),
        _assistant("claude-haiku-5-5", "low", sidechain=True),      # a subagent's turn
        _assistant("<synthetic>", None),
    ]) + "\n")
    assert cu.model_of(t) == ("claude-sonnet-5[1m]", "high")
    assert cu.model_of(None) == (None, None)
    assert cu.model_of(tmp_path / "missing.jsonl") == (None, None)
    (tmp_path / "old.jsonl").write_text(_assistant("claude-opus-4-8", None) + "\n")
    assert cu.model_of(tmp_path / "old.jsonl") == ("claude-opus-4-8", None)


def test_model_of_reads_backwards_across_blocks(tmp_path):
    t = tmp_path / "long.jsonl"
    filler = json.dumps({"type": "user", "message": {"content": "x" * 300}})
    t.write_text(_assistant("claude-opus-5-5", "xhigh") + "\n" + "\n".join([filler] * 50) + "\n")
    lines = list(cu._lines_from_end(t, block=97))
    assert len(lines) == 51 and json.loads(lines[-1])["effort"] == "xhigh"
    assert cu.model_of(t) == ("claude-opus-5-5", "xhigh")


def _stamped(at, record):
    return json.dumps({**(json.loads(record) if isinstance(record, str) else record), "timestamp": f"2026-01-02T{at}:00.000Z"})


def _said(text, **more):
    return {"type": "user", "message": {"role": "user", "content": f"<local-command-stdout>{text}</local-command-stdout>"}, **more}


def test_model_now_is_the_newest_of_an_answer_and_a_typed_model(tmp_path):
    """After a /model the last answer still names the model before it, and after the next answer both agree."""
    t = tmp_path / "c.jsonl"

    def now(*records, **kw):
        t.write_text("\n".join(_stamped(at, r) for at, r in records) + "\n")
        return cu.model_now(t, **kw)

    old, new = _assistant("claude-opus-5-6", "high"), _assistant("claude-sonnet-5-6", "high")
    typed = _said("Set model to `Sonnet 5.6` and saved as your default for new sessions")
    at = dt.datetime(2026, 1, 2, 10, 5, tzinfo=dt.timezone.utc)
    assert now(("10:00", old)) == ("claude-opus-5-6", None, None)
    assert now(("10:00", old), ("10:05", typed)) == ("Sonnet 5.6", "Sonnet 5.6", at)
    assert cu.model_of(t)[0] == "claude-opus-5-6"
    assert now(("10:00", old), ("10:05", typed), ("10:06", new)) == ("claude-sonnet-5-6", "Sonnet 5.6", at)
    for words in ("Set model to \x1b[1mSonnet 5.6\x1b[22m", "Set model to `Sonnet 5.6` for this session only · it was not saved",
                  "Set model to Sonnet 5.6 (default)", "Set model to `Sonnet 5.6` with high effort"):
        assert now(("10:00", old), ("10:05", _said(words))).typed == "Sonnet 5.6", words
    # what sets no model, and what only holds the words
    for other in (_said("Kept model as Sonnet 5.6"), {"type": "user", "message": {"content": "Set model to `Sonnet 5.6` please"}},
                  {"type": "user", "message": {"content": [{"type": "tool_result", "content": "Set model to `Sonnet 5.6`"}]}},
                  _said("Set model to `Sonnet 5.6`", isSidechain=True), _assistant("claude-sonnet-5-6", "low", sidechain=True)):
        assert now(("10:00", old), ("10:05", other)) == ("claude-opus-5-6", None, None), other
    assert cu.model_now(None) == cu.model_now(tmp_path / "missing.jsonl") == (None, None, None)


def test_model_now_leaves_out_what_is_older_than_the_session(tmp_path):
    """A restart can start the session on another model, so what was said before it says nothing. One record out of its
    order does not end the reading, and a long run of older ones does."""
    t = tmp_path / "c.jsonl"
    typed, old = _said("Set model to `Sonnet 5.6`"), _assistant("claude-opus-5-6", "high")
    since = dt.datetime(2026, 1, 2, 11, 0, tzinfo=dt.timezone.utc)
    t.write_text("\n".join([_stamped("10:00", old), _stamped("10:05", typed)]) + "\n")
    assert cu.model_now(t, since) == (None, None, None)
    t.write_text("\n".join([_stamped("11:01", typed), _stamped("10:05", old), _stamped("11:02", old)]) + "\n")
    assert cu.model_now(t, since)[:2] == ("claude-opus-5-6", "Sonnet 5.6")
    t.write_text("\n".join([_stamped("11:01", typed), *[_stamped("10:05", old)] * 200]) + "\n")
    assert cu.model_now(t, since) == (None, None, None)


def test_effort_now_is_the_newest_of_an_answer_and_a_typed_level(tmp_path):
    t = tmp_path / "c.jsonl"

    def now(*records, **kw):
        t.write_text("\n".join(_stamped(at, r) for at, r in records) + "\n")
        return cu.effort_now(t, **kw)

    old, new = _assistant("claude-opus-5-6", "xhigh"), _assistant("claude-opus-5-6", "high")
    typed = _said("Set effort level to high (saved as your default for new sessions): Comprehensive")
    at = dt.datetime(2026, 1, 2, 10, 5, tzinfo=dt.timezone.utc)
    assert now(("10:00", old)) == ("xhigh", None, None, None)
    assert now(("10:00", old), ("10:05", typed)) == ("high", None, "high", at)
    assert now(("10:00", old), ("10:05", typed), ("10:06", new)) == ("high", None, "high", at)
    # a level typed during a turn leaves no line, and two answers show it
    assert now(("10:00", old), ("10:05", new), ("10:06", new)) == ("high", "xhigh", None, None)
    for other in (_said("Current effort level: high (Comprehensive)"), _said("Unknown option: high"),
                  {"type": "user", "message": {"content": "Set effort level to high please"}},
                  {"type": "user", "message": {"content": [{"type": "tool_result", "content": "Set effort level to high"}]}},
                  _said("Set effort level to high (this session only)", isSidechain=True),
                  _assistant("claude-haiku-5-5", "low", sidechain=True), _assistant("<synthetic>", None)):
        assert now(("10:00", old), ("10:05", other)) == ("xhigh", None, None, None), other
    since = dt.datetime(2026, 1, 2, 10, 4, tzinfo=dt.timezone.utc)
    assert now(("10:00", old), ("10:05", new), since=since) == ("high", None, None, None)
    assert now(("10:06", typed), *[("10:00", old)] * 200, since=since) == (None, None, None, None)
    assert now(("10:06", typed), *[("10:00", old)] * 199, since=since).typed == "high"
    assert now(("10:06", typed), *([*[("10:00", old)] * 150, ("10:07", new)] * 2), since=since).typed == "high"
    assert cu.effort_now(None) == cu.effort_now(tmp_path / "missing.jsonl") == (None, None, None, None)


def test_ultracode_of_reads_the_newest_record_of_it(tmp_path):
    t = tmp_path / "c.jsonl"

    def write(*records):
        t.write_text("\n".join(json.dumps(r) for r in records) + "\n")

    enter = {"type": "attachment", "attachment": {"type": "ultra_effort_enter", "reminderType": "full"}}
    leave = {"type": "attachment", "attachment": {"type": "ultra_effort_exit"}}
    said = {"type": "user", "message": {"content": "<local-command-stdout>Set effort level to max (this "
                                                   "session only): Maximum capability · Ultracode on"
                                                   "</local-command-stdout>"}}
    off = {"type": "user", "message": {"content": "<local-command-stdout>Ultracode off</local-command-stdout>"}}
    write(enter, _json_assistant())
    assert cu.ultracode_of(t) is True
    write(enter, leave)
    assert cu.ultracode_of(t) is False, "it went off later"
    write(leave, said)
    assert cu.ultracode_of(t) is True, "turned on with /effort, before the next turn wrote its record"
    write(enter, off)
    assert cu.ultracode_of(t) is False
    write({**enter, "isSidechain": True})
    assert cu.ultracode_of(t) is None, "a subagent's record is not the chat's"
    typed = {"type": "user", "message": {"content": "please say Ultracode on"}}
    write(typed)
    assert cu.ultracode_of(t) is None, "words a person typed are not the command's output"
    assert cu.ultracode_of(None) is None and cu.ultracode_of(tmp_path / "missing.jsonl") is None


def _json_assistant():
    return {"type": "assistant", "effort": "max", "message": {"model": "claude-opus-5-5", "content": []}}


def test_resume_line_carries_ultracode():
    started = "claude -n ops --effort max"
    assert (cu.resume_line(started, "U", ultracode=True)
            == "claude -n ops --effort max --settings '{\"ultracode\":true}' --resume U")
    # `ps` prints the settings it was resumed with as one word; the next restart decides again
    resumed = 'claude -n ops --effort max --settings {"ultracode":true}'
    assert cu.resume_line(resumed, "U") == "claude -n ops --effort max --settings '{\"ultracode\":true}' --resume U", \
        "unknown: kept as it was"
    assert cu.resume_line(resumed, "U", ultracode=False) == "claude -n ops --effort max --resume U", \
        "turned off since: not given again"
    assert (cu.resume_line(resumed, "U", model="claude-opus-5-5", effort="max", ultracode=True)
            == "claude -n ops --effort max --model claude-opus-5-5 --settings '{\"ultracode\":true}' --resume U"), \
        "the ultracode settings are not a settings file: the model and effort are still given"
    # a chat with a settings file of its own keeps it and gets no second settings flag
    assert (cu.resume_line("claude --settings /s.json -n ops", "U", ultracode=True)
            == "claude --settings /s.json -n ops --resume U")


def test_resume_line_keeps_the_model_and_effort_chosen_inside_the_chat():
    started = "claude --allow-dangerously-skip-permissions -n ops --model opus --effort medium"
    assert (cu.resume_line(started, "U", model="claude-sonnet-5", effort="high")
            == "claude --allow-dangerously-skip-permissions -n ops --model claude-sonnet-5 "
               "--effort high --resume U")
    assert (cu.resume_line("claude -n ops", "U", model="claude-opus-5-5[1m]", effort="xhigh")
            == "claude -n ops --model 'claude-opus-5-5[1m]' --effort xhigh --resume U")
    assert cu.resume_line("claude -n ops --model opus", "U") == "claude -n ops --model opus --resume U"
    # a settings file names its own model, so a chat started with one keeps it
    assert (cu.resume_line("claude --settings /s.json -n ops", "U", model="local-model", effort="high")
            == "claude --settings /s.json -n ops --resume U")


def test_a_restart_keeps_the_name_the_chat_has_now():
    """A chat renamed after it started still has its old -n in its command line."""
    from claude_ops import update
    args = "claude -n old-name --remote-control old-name --model opus"
    line = update.resume_line(args, "abc", name="new-name")
    assert "-n new-name" in line and "--remote-control new-name" in line and "old-name" not in line
    assert update.resume_line("claude --model opus", "abc", name="fresh").count("-n fresh") == 1
    assert "-n old-name" in update.resume_line(args, "abc"), "no name given: the start flags stand"


def test_unfinished_background_lists_commands_with_no_notification(tmp_path):
    import json
    from claude_ops import update
    rows = [
        {"type": "assistant", "timestamp": "t1", "message": {"content": [{"type": "tool_use", "id": "toolu_A",
         "input": {"command": "watch-a.sh", "description": "watch A", "run_in_background": True}}]}},
        {"type": "assistant", "timestamp": "t2", "message": {"content": [{"type": "tool_use", "id": "toolu_B",
         "input": {"command": "build.sh", "description": "build", "run_in_background": True}}]}},
        {"type": "assistant", "timestamp": "t3", "message": {"content": [{"type": "tool_use", "id": "toolu_C",
         "input": {"command": "ls", "description": "list"}}]}},
        {"type": "user", "message": {"content": "<task-notification>\n<task-id>b1</task-id>\n"
         "<tool-use-id>toolu_B</tool-use-id>\n<status>completed</status>\n</task-notification>"}},
    ]
    f = tmp_path / "chat.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    got = update.unfinished_background(f)
    assert [t["tool_use_id"] for t in got] == ["toolu_A"]
    assert got[0]["command"] == "watch-a.sh" and got[0]["description"] == "watch A" and got[0]["at"] == "t1"
    assert update.unfinished_background(None) == [] and update.unfinished_background(tmp_path / "x") == []
    assert update.unfinished_background(f, since="t2") == [], "a command started before `since` is not listed"


def test_a_command_the_chat_stopped_is_not_unfinished(tmp_path):
    """A stopped command gets no task notification. Its stop is the stop tool's result naming the id the
    command's own result gave, and only such a result counts."""
    import json
    from claude_ops import update

    def start(use_id, at):
        return {"type": "assistant", "timestamp": at, "message": {"content": [{"type": "tool_use", "id": use_id,
                "input": {"command": f"{use_id}.sh", "description": use_id, "run_in_background": True}}]}}

    def result(use_id, text, told=None):
        row = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": use_id, "content": text}]}}
        if told is not None:
            row["toolUseResult"] = told
        return row

    rows = [
        start("toolu_A", "t1"),
        result("toolu_A", "Command running in background with ID: bA. Output is being written to: /tmp/bA",
               {"backgroundTaskId": "bA", "stdout": ""}),
        start("toolu_B", "t2"),
        result("toolu_B", "Command running in background with ID: bB. Output is being written to: /tmp/bB"),
        start("toolu_C", "t3"),
        result("toolu_C", "Command running in background with ID: bC.", {"backgroundTaskId": "bC"}),
        start("toolu_D", "t4"),
        result("toolu_D", "Command running in background with ID: bD.", {"backgroundTaskId": "bD"}),
        # stopped, read from the structured fields
        result("toolu_S1", json.dumps({"message": "Successfully stopped task: bA (toolu_A.sh)", "task_id": "bA"}),
               {"message": "Successfully stopped task: bA (toolu_A.sh)", "task_id": "bA", "task_type": "local_bash"}),
        # stopped, read from the result's words alone
        result("toolu_S2", json.dumps({"message": "Successfully stopped task: bB (toolu_B.sh)"})),
        # a stop that failed stops nothing
        result("toolu_S3", "No task found with ID: bC", {"message": "No task found with ID: bC"}),
        # another tool's output that quotes the words stops nothing, and neither does pasted text
        result("toolu_G", "chat.jsonl: Successfully stopped task: bD", {"stdout": "Successfully stopped task: bD"}),
        {"type": "user", "message": {"content": "they said: Successfully stopped task: bD"}},
    ]
    f = tmp_path / "chat.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert [t["tool_use_id"] for t in update.unfinished_background(f)] == ["toolu_C", "toolu_D"]
    assert update.background_id({}, "  Command running in background with ID: b9. Output") == "b9"
    assert update.background_id({}, "grep found: Command running in background with ID: b9") is None
    assert update.stopped_id({}, "Successfully stopped task: b7 (x)") == "b7"
    assert update.stopped_id({"message": "Successfully stopped task: b7 (x)", "task_id": "b8"}, "") == "b8"
    assert update.stopped_id({}, "not json {") is None and update.stopped_id({}, "{not json") is None


def test_last_start_is_the_newest_session_start_record(tmp_path):
    import json
    from claude_ops import update
    rows = [{"type": "attachment", "timestamp": "t1", "attachment": {"type": "hook_success", "hookName": "SessionStart:startup", "hookEvent": "SessionStart"}},
            {"type": "user", "timestamp": "t2", "message": {"content": "SessionStart is just a word here"}},
            {"type": "attachment", "timestamp": "t3", "attachment": {"type": "hook_success", "hookName": "SessionStart:resume", "hookEvent": "SessionStart"}}]
    f = tmp_path / "c.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert update.last_start(f) == "t3" and update.last_start(None) is None


def test_files_seen_is_what_the_chat_wrote_or_read_whole(tmp_path):
    a, b, c, d, e, g = (tmp_path / n for n in ("a.md", "b.md", "c.md", "d.md", "e.md", "g.md"))

    def res(at, result):
        return {"type": "user", "timestamp": at, "toolUseResult": result,
                "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "content": "x"}]}}
    rows = [
        res("2026-10-01T10:00:00.000Z", {"filePath": str(a), "oldString": "x", "newString": "y",
                                         "structuredPatch": [], "userModified": False}),
        res("2026-10-01T10:01:00.000Z", {"type": "create", "filePath": str(b), "content": "x",
                                         "structuredPatch": []}),
        res("2026-10-01T10:02:00.000Z", {"type": "text", "file": {"filePath": str(c), "content": "x",
                                         "numLines": 3, "startLine": 1, "totalLines": 3}}),
        res("2026-10-01T10:03:00.000Z", {"type": "text", "file": {"filePath": str(d), "content": "x",
                                         "numLines": 2, "startLine": 1, "totalLines": 9}}),
        res("2026-10-01T10:04:00.000Z", {"filePath": str(e), "oldString": "x", "newString": "y",
                                         "structuredPatch": [], "userModified": True}),
        res("2026-10-01T10:05:00.000Z", f"Error: String to replace not found in {g}, filePath"),
        res("2026-10-01T10:06:00.000Z", {"filePath": str(a), "edits": [], "structuredPatch": []}),
    ]
    f = tmp_path / "chat.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    seen = cu.files_seen(f)
    assert seen == {a.resolve(): "2026-10-01T10:06:00.000Z", b.resolve(): "2026-10-01T10:01:00.000Z",
                    c.resolve(): "2026-10-01T10:02:00.000Z"}, seen
    assert cu.files_seen(f, since="2026-10-01T10:01:30.000Z") == {
        a.resolve(): "2026-10-01T10:06:00.000Z", c.resolve(): "2026-10-01T10:02:00.000Z"}
    assert cu.files_seen(None) == {} and cu.files_seen(tmp_path / "missing.jsonl") == {}


def test_tools_held_is_what_the_conversation_loaded_since_its_last_compaction(tmp_path):
    def loaded(at, *tools):
        return {"type": "attachment", "timestamp": at, "attachment": {"type": "deferred_tools_record", "entries": [
            {"name": n, "description": d, "input_schema": {"type": "object", "properties": {a: {} for a in args}}}
            for n, d, args in tools]}}
    compacted = {"type": "system", "subtype": "compact_boundary", "timestamp": "t2", "content": "Conversation compacted"}
    rows = [
        loaded("t1", ("mcp__srv__ask", "before", ["a"]), ("mcp__srv__gone", "x", [])),
        compacted,
        loaded("t3", ("mcp__srv__ask", "after", ["a", "b"])),
        # a message that only names the record types is not one
        {"type": "user", "timestamp": "t4", "message": {"content": "deferred_tools_record compact_boundary"}},
        loaded("t5", ("mcp__srv__list", "list", []), ("mcp__srv__ask", "newest", ["a", "b", "c"])),
    ]
    f = tmp_path / "chat.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    held = cu.tools_held(f)
    assert held == {"mcp__srv__ask": {"description": "newest", "args": {"a", "b", "c"}},
                    "mcp__srv__list": {"description": "list", "args": set()}}, held
    f.write_text("\n".join(json.dumps(r) for r in rows + [compacted]) + "\n")
    assert cu.tools_held(f) == {}, "a compaction after the last load leaves nothing held"
    assert cu.tools_held(None) == {} and cu.tools_held(tmp_path / "missing.jsonl") == {}


WRAP = "/bin/zsh -c source /x/snapshot.sh 2>/dev/null || true && setopt NO_EXTENDED_GLOB && eval '{}' < /dev/null && pwd -P >| /tmp/claude-ab12-cwd"


def test_a_wait_loop_that_only_reads_is_a_waiter():
    assert cu.is_waiter(WRAP.format('until grep -q "ship exit" /tmp/x/ship.log; do sleep 60; done; tail -15 /tmp/x/ship.log'))
    assert cu.is_waiter(WRAP.format("until [ -f /tmp/x/READY ]; do sleep 10; done; cat /tmp/x/PORT"))
    assert cu.is_waiter(WRAP.format(
        "until grep -q \"train exit\" /tmp/x/t.log 2>/dev/null; do sleep 60; done; "
        "rtk proxy bash -c '\"'\"'grep -E \"RED|MERGED\" /tmp/x/t.log | head -12'\"'\"'"))
    assert cu.is_waiter(WRAP.format("while pgrep -x make; do sleep 5; done"))


def test_a_wait_that_then_acts_or_writes_is_not_a_waiter():
    assert not cu.is_waiter(WRAP.format("until gh pr view 1 --json state | grep -q MERGED; do sleep 60; done && ./deploy.sh"))
    assert not cu.is_waiter(WRAP.format("until [ -f x ]; do sleep 5; done; cat x > y"))
    assert not cu.is_waiter(WRAP.format("until [ -f x ]; do make; sleep 5; done"))
    assert not cu.is_waiter(WRAP.format("python3 long_job.py"))
    assert not cu.is_waiter(WRAP.format("until [ -f x ]; do sleep 5; done; rtk proxy bash -c 'rm -rf x'"))


def test_a_report_loop_after_the_wait_still_only_reads():
    # the shape a chat writes to report a train's pull requests once its log ends
    assert cu.is_waiter(WRAP.format(
        'until grep -q "train exit" /tmp/x/t.log; do sleep 60; done; tail -15 /tmp/x/t.log; '
        'for n in 11 12; do echo "$n $(gh pr view $n --json state -q .state)"; done'))
    assert cu.is_waiter(WRAP.format(
        "until [ -f x ]; do sleep 5; done; if grep -q ok x; then echo ok; else echo no; fi"))


def test_a_report_that_sets_a_variable_and_tests_it_only_reads():
    assert cu.is_waiter(WRAP.format(
        'until grep -qE "exit|^RED" /tmp/x/t.log 2>/dev/null || { L=$(ls -t /tmp/x/run-*.log 2>/dev/null | head -1); '
        '[ -n "$L" ] && grep -qE "FAIL" "$L"; }; do sleep 30; done; tail -8 /tmp/x/t.log | cut -c1-220; '
        'L=$(ls -t /tmp/x/run-*.log 2>/dev/null | head -1); [ -n "$L" ] && grep -E "FAIL" "$L"'))
    assert not cu.is_waiter(WRAP.format('until [ -f x ]; do sleep 5; done; L=$(rm -rf x)'))
    assert not cu.is_waiter(WRAP.format('until [ -f x ]; do sleep 5; done; { cat x; make; }'))


def test_a_substitution_or_loop_that_acts_is_not_a_waiter():
    assert not cu.is_waiter(WRAP.format('until [ -f x ]; do sleep 5; done; echo "$(rm -rf x)"'))
    assert not cu.is_waiter(WRAP.format("until [ -f x ]; do sleep 5; done; echo `rm x`"))
    assert not cu.is_waiter(WRAP.format("until [ -f x ]; do sleep 5; done; for n in 1 2; do gh pr merge $n; done"))
    assert not cu.is_waiter(WRAP.format('until [ -f x ]; do sleep 5; done; echo "$(cat x'))
    assert not cu.is_waiter(WRAP.format("until [ -f x ]; do sleep 5; done; gh pr close 1"))


def test_idle_looks_through_shells_that_only_wait():
    procs = {**MCP_ONLY, 103: {"ppid": 100, "comm": "/bin/zsh"}, 104: {"ppid": 103, "comm": "sleep"}}
    wait = {103: WRAP.format('until grep -q done /tmp/x.log; do sleep 60; done; tail -5 /tmp/x.log')}
    assert cu.idle(100, procs, ago(120), ago(110), NOW, commands=wait)[0]
    assert not cu.idle(100, procs, ago(120), ago(110), NOW)[0]            # no command lines: counted
    printing = {**procs, 104: {"ppid": 103, "comm": "tail"}}
    assert not cu.idle(100, printing, ago(120), ago(110), NOW, commands=wait)[0]   # past the loop
    job = {103: WRAP.format("python3 long_job.py")}
    assert not cu.idle(100, procs, ago(120), ago(110), NOW, commands=job)[0]


def test_command_lines_reads_one_ps():
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "  103 /bin/zsh -c eval 'x'\n  104 sleep 60\n", "")
    assert cu.command_lines([103, 104], run=run) == {103: "/bin/zsh -c eval 'x'", 104: "sleep 60"}
    assert calls == [["/bin/ps", "-o", "pid=,command=", "-p", "103,104"]]
    assert cu.command_lines([], run=run) == {}



def test_command_lines_unreadable_ps_leaves_every_pid_unknown():
    # a loaded machine kept ps past its limit, and a caller reading many other things in the same pass
    # must not lose them all: an empty answer is every pid unknown, as a pid missing from any answer is
    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"))

    def missing(argv, **kw):
        raise FileNotFoundError(argv[0])
    assert cu.command_lines([103, 104], run=slow) == {}
    assert cu.command_lines([103, 104], run=missing) == {}

    def other(argv, **kw):   # the near miss: an error that is not about reading ps still surfaces
        raise ValueError("not a ps failure")
    try:
        cu.command_lines([103], run=other)
    except ValueError:
        pass
    else:
        raise AssertionError("an error that is not ps failing to answer must not be swallowed")

def _err(text, error="server_error", **extra):
    return {"type": "assistant", "isApiErrorMessage": True, "error": error, "uuid": "E1",
            "timestamp": "2026-10-16T18:50:28.314Z",
            "message": {"content": [{"type": "text", "text": text}]}, **extra}


def _write(path, *records):
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


def test_a_turn_cut_by_a_lost_connection_is_a_transient_stop(tmp_path):
    lost = "API Error: Connection lost mid-response. The response above may be incomplete."
    t = _write(tmp_path / "c.jsonl", {"type": "user"}, _err(lost),
               {"type": "system", "subtype": "turn_duration"}, {"type": "last-prompt"})
    assert cu.stopped_on_api_error(t) == {"uuid": "E1", "at": "2026-10-16T18:50:28.314Z",
                                         "error": "server_error", "text": lost, "status": None}
    socket = _write(tmp_path / "s.jsonl", _err("API Error: The socket connection was closed "
                                               "unexpectedly.", error="unknown"))
    assert cu.stopped_on_api_error(socket)["error"] == "unknown"
    busy = _write(tmp_path / "b.jsonl", _err("API Error: Server is temporarily limiting requests "
                                             "(not your usage limit)", error="rate_limit"))
    assert cu.stopped_on_api_error(busy) is not None


def test_a_usage_limit_or_a_bad_request_is_not_retried(tmp_path):
    for text, error in (("You've hit your session limit · resets 9pm", "rate_limit"),
                        ("Prompt is too long", "invalid_request"),
                        ("Credit balance is too low", "billing_error"),
                        ("Login expired · Please run /login", "authentication_failed"),
                        ("API Error: Prompt is too long", "invalid_request")):
        t = _write(tmp_path / "c.jsonl", _err(text, error=error))
        assert cu.stopped_on_api_error(t) is None, text


def test_an_expired_login_is_a_login_stop_and_nothing_else_is(tmp_path):
    login = _write(tmp_path / "l.jsonl", {"type": "user"}, _err("Login expired · Please run /login",
                                                              error="authentication_failed"))
    assert cu.stopped_on_login_error(login) == {"uuid": "E1", "at": "2026-10-16T18:50:28.314Z",
                                    "error": "authentication_failed", "text": "Login expired · Please run /login",
                                    "status": None}
    assert cu.newest_api_error(login)["error"] == "authentication_failed"
    lost = _write(tmp_path / "c.jsonl", _err("API Error: Connection lost mid-response."))
    assert cu.stopped_on_login_error(lost) is None and cu.newest_api_error(lost)["error"] == "server_error"
    # signed in again: the next turn is the newest message, so it is not signed out any more
    back = _write(tmp_path / "b.jsonl", _err("Login expired · Please run /login", error="authentication_failed"),
                  {"type": "user"}, {"type": "assistant"})
    assert cu.stopped_on_login_error(back) is None and cu.newest_api_error(back) is None
    assert cu.stopped_on_login_error(None) is None


def test_a_login_error_older_than_since_is_no_answer(tmp_path):
    login = _write(tmp_path / "l.jsonl", {"type": "user"}, _err("Login expired · Please run /login",
                                                              error="authentication_failed"))
    utc = dt.timezone.utc
    assert cu.stopped_on_login_error(login, since=dt.datetime(2026, 10, 16, 19, 0, tzinfo=utc)) is None, \
        "the session restarted after the error and read its login afresh"
    assert cu.stopped_on_login_error(login, since=dt.datetime(2026, 10, 16, 18, 0, tzinfo=utc))["uuid"] == "E1"
    assert cu.stopped_on_login_error(login, since=None)["uuid"] == "E1"


def test_remote_control_active_after_a_lost_login_means_signed_in_again(tmp_path):
    ended = "Login reached its time limit · Please run /login"
    active = {"type": "system", "subtype": "bridge_status", "uuid": "S1",
              "content": "/remote-control is active · Continue here, on your phone, or at https://example.org/x"}
    stopped = _write(tmp_path / "s.jsonl", {"type": "user"}, _err(ended, error="authentication_failed"))
    assert cu.stopped_on_login_error(stopped)["text"] == ended
    # the bridge started after the error, so the login works again and the session only had no new turn
    back = _write(tmp_path / "b.jsonl", {"type": "user"}, _err(ended, error="authentication_failed"),
                  {"type": "system", "subtype": "local_command", "content": "<command-name>/remote-control"},
                  active)
    assert cu.stopped_on_login_error(back) is None
    # an active bridge from before the error does not clear it
    before = _write(tmp_path / "e.jsonl", active, {"type": "user"}, _err(ended, error="authentication_failed"))
    assert cu.stopped_on_login_error(before)["text"] == ended
    # a lost bridge after the error does not clear it either
    gone = _write(tmp_path / "g.jsonl", _err(ended, error="authentication_failed"),
                  {"type": "system", "content": "Remote Control disconnected"})
    assert cu.stopped_on_login_error(gone) is not None
    # with no uuid on the error its place is unknown, so an active record cannot clear it
    nouuid = _err(ended, error="authentication_failed")
    nouuid.pop("uuid")
    blind = _write(tmp_path / "n.jsonl", active, {"type": "user"}, nouuid)
    assert cu.stopped_on_login_error(blind)["text"] == ended
    after = _write(tmp_path / "m.jsonl", {"type": "user"}, nouuid, active)
    assert cu.stopped_on_login_error(after)["text"] == ended


def test_a_403_from_a_gateway_is_not_a_lost_login(tmp_path):
    # Claude Code files a 403 under authentication_failed and prefixes "Please run /login" even when
    # the 403 came from a proxy in front of the API (an HTML challenge page, a dropped socket), not
    # from the API's own JSON error. Such a refusal passes by itself, so it is a transient stop.
    for body in ("Attention Required! | Cloudflare",
                 "The socket connection was closed unexpectedly. For more information, pass `verbose: true`"):
        text = f"Please run /login · API Error: 403 {body}"
        t = _write(tmp_path / "g.jsonl", _err(text, error="authentication_failed", apiErrorStatus=403))
        assert cu.stopped_on_login_error(t) is None, body
        assert cu.stopped_on_api_error(t)["status"] == 403, body
        assert cu.newest_api_error(t)["error"] == "authentication_failed"
    # the API's own refusal, a JSON body, is still a lost login, as is every login stop with no status
    api = ('Please run /login · API Error: 401 {"type":"error","error":{"type":"authentication_error",'
           '"message":"OAuth token has expired."}}')
    for text, status in ((api, 401), (api.replace("401", "403", 1), 403), ("Login expired · Please run /login", None),
                         ("Invalid API key · Please run /login", None), ("Not logged in · Please run /login", None)):
        t = _write(tmp_path / "l.jsonl", _err(text, error="authentication_failed", apiErrorStatus=status))
        assert cu.stopped_on_login_error(t) is not None, text
        assert cu.stopped_on_api_error(t) is None, text


def test_anything_after_the_error_means_the_chat_moved_on(tmp_path):
    lost = _err("API Error: Connection lost mid-response.")
    assert cu.stopped_on_api_error(_write(tmp_path / "u.jsonl", lost, {"type": "user"})) is None
    assert cu.stopped_on_api_error(_write(tmp_path / "q.jsonl", lost, {"type": "queue-operation"})) is None
    assert cu.stopped_on_api_error(_write(tmp_path / "a.jsonl", lost, {"type": "assistant"})) is None
    # a subagent's record is not the conversation's own turn
    side = _write(tmp_path / "side.jsonl", lost, {"type": "assistant", "isSidechain": True})
    assert cu.stopped_on_api_error(side) is not None
    assert cu.stopped_on_api_error(None) is None
    assert cu.stopped_on_api_error(tmp_path / "missing.jsonl") is None


# a background grep a chat started and forgot, as Claude Code's shell wraps it
GREP = ("/bin/zsh -c source /tmp/snapshot.sh 2>/dev/null || true && eval 'rtk proxy bash -c '\"'\"'grep -rl x "
        "~/Projects/*/ | head -20'\"'\"'' < /dev/null && pwd -P >| /tmp/claude-cwd")
PROMPT = "done 7:24 PM\n───\n❯ \n───\n  ⏵⏵ bypass permissions on · 1 shell"


def test_shown_command_is_the_command_the_chat_ran():
    assert cu.shown_command(GREP) == "rtk proxy bash -c 'grep -rl x ~/Projects/*/ | head -20'"
    assert cu.shown_command("python3   long_job.py") == "python3 long_job.py"
    assert cu.shown_command("x" * 200, limit=10) == "x" * 9 + "…"


def test_forgotten_shells_names_an_old_shell_under_an_idle_prompt():
    procs = {**MCP_ONLY, 103: {"ppid": 100, "comm": "/bin/zsh", "started": ago(5 * 3600)},
             104: {"ppid": 103, "comm": "grep", "started": ago(5 * 3600)}}
    got = cu.forgotten_shells(100, procs, PROMPT, NOW, commands={103: GREP})
    assert got == [{"pid": 103, "age_s": 5 * 3600, "command": cu.shown_command(GREP)}]
    # still working on its turn: the shell is the turn's own command, not forgotten
    assert cu.forgotten_shells(100, procs, "⏺ Running…\n✻ Churning", NOW, commands={103: GREP}) == []
    # younger than the limit
    assert cu.forgotten_shells(100, procs, PROMPT, NOW, older_than_s=6 * 3600, commands={103: GREP}) == []
    # a shell that only waits is not forgotten: it ends by itself
    waiting = {**procs, 104: {"ppid": 103, "comm": "sleep", "started": ago(30)}}
    wait = {103: WRAP.format("until [ -f /tmp/x ]; do sleep 30; done")}
    assert cu.forgotten_shells(100, waiting, PROMPT, NOW, commands=wait) == []



def test_forgotten_shells_names_no_shell_whose_command_is_unread():
    # an hour-old helper shell under an idle prompt, and a ps that timed out: nothing is named, because
    # the line that would say it is Claude Code's own helper was never read
    procs = {**MCP_ONLY, 103: {"ppid": 100, "comm": "/bin/sh", "started": ago(2 * 3600)},
             104: {"ppid": 103, "comm": "git", "started": ago(2 * 3600)}}

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
    assert cu.forgotten_shells(100, procs, PROMPT, NOW, commands=cu.command_lines([103], run=slow)) == []
    # the near miss: the same shell with its command read is still named
    assert [f["pid"] for f in cu.forgotten_shells(100, procs, PROMPT, NOW, commands={103: GREP})] == [103]

# the shell Claude Code keeps under a chat for its own git, as ps shows it
HELPER = (cu.CLAUDE_CODE_HELPER + "sh /usr/local/bin/git -c protocol.ext.allow=never -c core.fsmonitor=false "
          "fsmonitor--daemon run")


def test_claude_codes_own_helper_is_not_the_chats_command():
    procs = {**MCP_ONLY, 103: {"ppid": 100, "comm": "/bin/sh", "started": ago(5 * 3600)},
             104: {"ppid": 103, "comm": "git", "started": ago(5 * 3600)}}
    assert cu.own_helpers([103], {103: HELPER}) == [103]
    assert cu.idle(100, procs, ago(120), ago(110), NOW, commands={103: HELPER})[0]
    assert cu.forgotten_shells(100, procs, PROMPT, NOW, commands={103: HELPER}) == []
    # the near miss: the chat running git itself is a command, through its own shell
    mine = {103: "/bin/zsh -c source /tmp/snapshot.sh 2>/dev/null || true && eval 'git -c protocol.ext.allow=never "
                 "fetch origin' < /dev/null && pwd -P >| /tmp/claude-cwd"}
    assert cu.own_helpers([103], mine) == []
    assert not cu.idle(100, procs, ago(120), ago(110), NOW, commands=mine)[0]
    assert [f["pid"] for f in cu.forgotten_shells(100, procs, PROMPT, NOW, commands=mine)] == [103]
    # and with no command lines nothing is known, so the shell still counts
    assert not cu.idle(100, procs, ago(120), ago(110), NOW)[0]


def test_idle_names_the_shell_it_waits_for():
    procs = {**MCP_ONLY, 103: {"ppid": 100, "comm": "/bin/zsh", "started": ago(4 * 3600 + 47 * 60)}}
    ok, why = cu.idle(100, procs, ago(120), ago(110), NOW)
    assert not ok and why == "it is running a command (pid 103, for 4h47m)"
    assert cu.idle(100, WITH_CMD, ago(120), ago(110), NOW)[1] == "it is running a command"


# ----------------------------------------------------------------------------- unreachable questions

LOGGED_OUT = "⏺ Login expired · Please run /login\n"
RC_GONE = "⏺ Remote Control disconnected — OAuth token unavailable — run /login to restore Remote Control\n"
RC_BACK = "  /remote-control is active · Continue here, on your phone, or at https://example.org/x\n"
ASKING_SCREEN = "❯ 1. Digest them (Recommended)\n  2. Push them too\nEnter to select · Esc to cancel\n"


def test_signed_out_reads_the_newest_word_on_the_screen():
    assert cu.signed_out("work\n" + LOGGED_OUT + "❯ ") == "⏺ Login expired · Please run /login"
    assert "OAuth token unavailable" in cu.signed_out(RC_GONE + ASKING_SCREEN)
    assert cu.signed_out("⏺ Unknown command: /remote-control\n❯ ") is not None
    # Remote Control came back after the loss: the newest word wins
    assert cu.signed_out(RC_GONE + RC_BACK + "❯ ") is None
    assert cu.signed_out("all fine\n❯ ") is None and cu.signed_out(None) is None


def test_a_question_is_unreachable_only_when_signed_out_and_nobody_is_there():
    screen = RC_GONE + ASKING_SCREEN
    assert cu.question_unreachable(screen, 3600)
    assert not cu.question_unreachable(screen, 60), "somebody used the computer a minute ago"
    assert not cu.question_unreachable(screen, None), "unknown input time: somebody may be there"
    assert not cu.question_unreachable(ASKING_SCREEN, 3600), "a phone still reaches it"


def test_a_signed_out_screen_with_no_question_open_is_not_an_unreachable_question():
    assert not cu.question_unreachable(LOGGED_OUT + "❯ ", 3600), "nothing is asked, so nothing is stuck"
    assert not cu.question_unreachable(RC_GONE + "❯ ", 3600)
    assert cu.question_unreachable(LOGGED_OUT + ASKING_SCREEN, 3600), "an open question is still found"
    assert not cu.question_unreachable("work\n❯ ", 3600), "a good login stays false"


def test_ready_lets_an_unreachable_question_go_and_nothing_else(tmp_path, monkeypatch):
    projects, _ = _chat_dir(tmp_path)
    monkeypatch.setattr(cu, "last_activity", lambda p: ago(900))
    screen = RC_GONE + ASKING_SCREEN
    ok, why = cu.ready(100, MCP_ONLY, "C1", screen, ago(3600), NOW, projects=projects)
    assert not ok and "question" in why, "a question holds a restart by default"
    ok, why = cu.ready(100, MCP_ONLY, "C1", screen, ago(3600), NOW, projects=projects, question_blocks=False)
    assert ok and "nobody can answer" in why, why
    # the rest still holds it: a command running, or a turn that wrote a moment ago
    assert not cu.ready(100, WITH_CMD, "C1", screen, ago(3600), NOW, projects=projects,
                        question_blocks=False)[0]
    monkeypatch.setattr(cu, "last_activity", lambda p: ago(30))
    assert not cu.ready(100, MCP_ONLY, "C1", screen, ago(3600), NOW, projects=projects,
                        question_blocks=False)[0]


# ----------------------------------------------------------------------------- stopping a forgotten shell

STARTED = ago(3 * 86400)
SHELL_TABLE = {**MCP_ONLY, 103: {"ppid": 100, "comm": "/bin/zsh", "started": STARTED},
               104: {"ppid": 103, "comm": "grep", "started": STARTED},
               105: {"ppid": 104, "comm": "head", "started": STARTED}}


def _signals():
    sent = []
    return sent, (lambda pid, sig: sent.append((pid, sig)))


def test_a_restart_ends_the_chats_docker_clients_with_it():
    table = {100: {"ppid": 1, "comm": "claude"}, 200: {"ppid": 100, "comm": "docker"},
             201: {"ppid": 100, "comm": "node"}, 300: {"ppid": 201, "comm": "docker"},
             400: {"ppid": 1, "comm": "docker"}}
    assert cu.docker_clients(100, table) == [200, 300]
    killed = []
    clients = cu.end_chat_process(100, table, kill=lambda p, sig: killed.append((p, sig)))
    # the clients first, then the chat; a docker process not under the chat, and the chat's other
    # children, are left to end as they did before
    assert clients == [200, 300]
    assert killed == [(200, signal.SIGTERM), (300, signal.SIGTERM), (100, signal.SIGTERM)]
    src = (pathlib.Path(cu.__file__)).read_text()
    assert "os.kill(int(pid), signal.SIGTERM)" not in src and src.count("end_chat_process(int(pid))") == 3, \
        "every restart path ends the chat through end_chat_process"


def test_stop_shell_stops_the_shell_and_everything_under_it():
    sent, kill = _signals()
    ok, said = cu.stop_shell(103, SHELL_TABLE, started=STARTED, parent=100, kill=kill,
                             sleep=lambda s: None, refresh=lambda: dict(MCP_ONLY))
    assert ok and "pid 103 and 2 process(es)" in said, said
    assert sent == [(104, cu.signal.SIGTERM), (105, cu.signal.SIGTERM), (103, cu.signal.SIGTERM)], \
        "what runs under the shell goes first, so the shell does not start anything new"
    # what ignored SIGTERM gets SIGKILL, and only when it is still the same process
    sent, kill = _signals()
    still = {**MCP_ONLY, 104: SHELL_TABLE[104], 105: {**SHELL_TABLE[105], "started": NOW}}
    ok, said = cu.stop_shell(103, SHELL_TABLE, started=STARTED, kill=kill, sleep=lambda s: None,
                             refresh=lambda: still)
    assert ok and "1 of them only with SIGKILL" in said, said
    assert sent[-1] == (104, cu.signal.SIGKILL) and (105, cu.signal.SIGKILL) not in sent


def test_stop_shell_never_touches_a_pid_another_program_took():
    sent, kill = _signals()
    ok, said = cu.stop_shell(103, SHELL_TABLE, started=ago(60), kill=kill, sleep=lambda s: None)
    assert not ok and "another process" in said and sent == []
    ok, said = cu.stop_shell(103, SHELL_TABLE, started=STARTED, parent=999, kill=kill, sleep=lambda s: None)
    assert not ok and "no longer under process 999" in said and sent == []
    ok, said = cu.stop_shell(777, SHELL_TABLE, started=STARTED, kill=kill, sleep=lambda s: None)
    assert ok and "already ended" in said and sent == []


def test_a_cancelled_question_left_on_screen_is_not_a_question():
    # Esc on a question leaves its echo above the input line; the input line below it is empty
    echo = ("⏺ User declined to answer questions\n"
            "  ⎿  · Where do you want to start? (The parser / The tests / All of it)\n"
            "✻ Brewed for 2m 35s · done 10:11 PM\n"
            "───────────\n❯ \n───────────\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n")
    assert cu.empty_prompt(echo) == (True, "its input line is empty")
    prose = "⏺ The fix is ready.\n  Do you want me to ship it?\n───\n❯ \n───\n"
    assert cu.empty_prompt(prose)[0], "Claude's own prose asking the person something is not a dialog"
    # a live dialog takes the input line's place: still a question
    assert cu.empty_prompt(ASKING_SCREEN) == (False, cu.ASKING)
    permission = ("Do you want to make this edit to app.py?\n❯ 1. Yes\n  2. Yes, allow all edits\n"
                  "  3. No, and tell Claude what to do differently (esc)\n")
    assert cu.empty_prompt(permission) == (False, cu.ASKING)
    trust = "❯ 1. Yes, I trust this folder\n  2. No, exit\nEnter to confirm · Esc to cancel\n"
    assert cu.empty_prompt(trust) == (False, cu.ASKING)
    assert cu.empty_prompt("⏺ done\n───\n❯ half a message\n───\n") == (False, cu.TYPED)


def test_remote_control_state_reads_the_newest_system_record(tmp_path):
    t = tmp_path / "chat.jsonl"
    active = {"type": "system", "subtype": "bridge_status",
              "content": "/remote-control is active · Continue here, on your phone"}
    lost = {"type": "system", "subtype": "informational", "level": "warning",
            "content": "Remote Control disconnected — OAuth token unavailable — run /login"}
    off = {"type": "system", "subtype": "bridge_status", "content": "/remote-control is off"}
    refused = {"type": "system", "subtype": "local_command",
               "content": "<local-command-stdout>/remote-control requires a claude.ai subscription."
                          "</local-command-stdout>"}
    # the session's own text and its tool output quote the words and do not count
    quoted = {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "its newest status line is '/remote-control is active'"}]}}
    grepped = {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "Remote Control disconnected — OAuth token unavailable"}]}}
    rows = lambda *ds: "".join(json.dumps(d) + "\n" for d in ds)  # noqa: E731
    t.write_text(rows(active, lost, quoted))
    assert cu.remote_control_state(t) == "disconnected"
    t.write_text(rows(lost, active, grepped))
    assert cu.remote_control_state(t) == "active"
    t.write_text(rows(active, off))
    assert cu.remote_control_state(t) == "off"
    t.write_text(rows(refused))
    assert cu.remote_control_state(t) == "unavailable"
    t.write_text(rows(quoted, grepped))
    assert cu.remote_control_state(t) is None
    assert cu.remote_control_state(None) is None
    assert cu.remote_control_state(tmp_path / "missing.jsonl") is None
    # a record older than the scan limit is not read, so the state is unknown, not stale
    t.write_text(rows(active, {"type": "user", "message": {"content": "x" * 5000}}))
    assert cu.remote_control_state(t, limit=4000) is None
    assert cu.remote_control_state(t, limit=1 << 20) == "active"


def test_line_end_is_after_the_last_complete_line(tmp_path):
    t = tmp_path / "f.txt"
    for text, at in (("a\nbb\nccc", 5), ("a\nbb\n", 5), ("", 0), ("no newline", 0), ("a\n" + "x" * 200_000, 2)):
        t.write_text(text)
        assert cu.line_end(t) == at, text[:20]
    assert cu.line_end(tmp_path / "missing") is None


def test_remote_control_state_since_a_known_byte(tmp_path):
    t = tmp_path / "chat.jsonl"
    active = {"type": "system", "subtype": "bridge_status", "content": "/remote-control is active",
              "timestamp": "2026-01-05T12:00:00Z"}
    lost = {"type": "system", "subtype": "informational", "content": "Remote Control disconnected",
            "timestamp": "2026-01-05T13:00:00Z"}
    said = {"type": "user", "message": {"content": "x" * 3000}, "timestamp": "2026-01-05T12:30:00Z"}
    lines = lambda *ds: "".join(json.dumps(d) + "\n" for d in ds)  # noqa: E731

    def append(text):
        with t.open("a") as f:
            f.write(text)

    # the last record about it is further back than the limit, and the caller read the state in between
    t.write_text(lines(active, said, said))
    short, mark = t.stat().st_size - 20, cu.line_end(t)
    assert cu.remote_control_state(t, limit=short) is None
    assert cu.remote_control_state(t, limit=short, since_byte=mark) == cu.UNCHANGED
    append(lines(said))
    assert cu.remote_control_state(t, limit=short, since_byte=mark) == cu.UNCHANGED
    append(lines(lost))
    assert cu.remote_control_state(t, limit=short, since_byte=mark) == "disconnected"
    # a record that carries an earlier time and was written later hides nothing
    t.write_text(lines(active, said))
    mark = cu.line_end(t)
    append(lines(lost, {**said, "timestamp": "2026-01-05T08:00:00Z"}))
    assert cu.remote_control_state(t, since_byte=mark) == "disconnected"
    # a line half written when the mark was taken is read whole afterwards
    whole = lines(lost)
    t.write_text(lines(active) + whole[:30])
    mark = cu.line_end(t)
    append(whole[30:])
    assert cu.remote_control_state(t, since_byte=mark) == "disconnected"
    # more was written than the limit reads, and the part read says nothing: what stands before it is unknown
    t.write_text(lines(active))
    mark = cu.line_end(t)
    append(lines(said, said))
    assert cu.remote_control_state(t, limit=3200, since_byte=mark) is None
    # a mark that no longer fits the file is read as if none were given
    t.write_text(lines(active))
    for stale in (10**6, 5):
        assert cu.remote_control_state(t, since_byte=stale) == "active"
    assert cu.remote_control_state(t, since_byte=0) == "active"
    assert cu.remote_control_state(tmp_path / "missing", since_byte=3) is None


def test_lines_from_end_stops_at_the_limit(tmp_path):
    t = tmp_path / "f.txt"
    t.write_text("first\nsecond\nthird\n")
    assert list(cu._lines_from_end(t)) == ["third", "second", "first"]
    assert list(cu._lines_from_end(t, block=4)) == ["third", "second", "first"]
    # only whole lines inside the last `limit` bytes; the one the edge cuts is dropped
    assert list(cu._lines_from_end(t, limit=9)) == ["third"]
    assert list(cu._lines_from_end(t, limit=100)) == ["third", "second", "first"]


SIGNED_OUT_SCREEN = (
    "  Handover\n  Item: 0d0e0f10-1111-4222-8333-444455556666\n  Ask: please look at the tests\n"
    "⏺ Login expired · Please run /login\n"
    "✻ Churned for 0s · done 8:56 AM\n"
    "────────────────────────────────────────\n❯ \n────────────────────────────────────────\n"
    "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n")


def test_signed_out_reads_the_words_only_as_the_start_of_a_line():
    assert cu.signed_out(SIGNED_OUT_SCREEN) == "⏺ Login expired · Please run /login"
    lost = SIGNED_OUT_SCREEN.replace("⏺ Login expired · Please run /login",
                                     "⏺ Remote Control disconnected — OAuth token unavailable — run /login")
    assert cu.signed_out(lost).startswith("⏺ Remote Control disconnected")
    refused = "⏺ /remote-control requires a claude.ai subscription. Run /login to sign in.\n❯ \n"
    assert cu.signed_out(refused) is not None
    # a chat at its prompt after real work is not signed out
    assert cu.signed_out("⏺ Done, the tests pass.\n❯ \n  ⏵⏵ accept edits on") is None
    # the words further in a line are a conversation about the outage, or a search for the words
    talk = ("⏺ Yesterday every chat read \"Login expired\" and lost Remote Control.\n"
            "  ⎿  $ grep -c 'Login expired\\|Remote Control disconnected' pane.txt\n"
            "  - Remote Control disconnected was the second line on every screen\n❯ \n")
    assert cu.signed_out(talk) is None
    # and a line that quotes the active words mid-way does not clear a real loss above it
    assert cu.signed_out(LOGGED_OUT + "⏺ it should say '/remote-control is active' once back\n❯ \n") is not None


def test_login_lost_is_the_login_not_every_remote_control_drop():
    assert cu.login_lost(SIGNED_OUT_SCREEN) == "⏺ Login expired · Please run /login"
    assert "OAuth token unavailable" in cu.login_lost(RC_GONE + "❯ \n")
    # Remote Control lost for another reason: the login still works and the session takes messages
    changed = ("⏺ Remote Control disconnected — signed-in claude.ai account or organization changed on "
               "this machine — run /remote-control to start a session for the current account\n❯ \n")
    assert cu.login_lost(changed) is None and cu.signed_out(changed) is not None
    assert cu.login_lost("⏺ Unknown command: /remote-control\n❯ \n") is None
    # back on a working login, the loss above is history
    assert cu.login_lost(LOGGED_OUT + RC_BACK + "❯ \n") is None
    # newer Claude Code versions word the same stop differently
    ended = "⏺ Login reached its time limit · Please run /login"
    assert cu.login_lost(ended + "\n❯ \n") == ended and cu.signed_out(ended + "\n❯ \n") == ended
    assert cu.login_lost(ended + "\n" + RC_BACK + "❯ \n") is None
    assert cu.login_lost("all fine\n❯ \n") is None and cu.login_lost(None) is None


def test_a_turn_the_usage_limit_stopped_waits_for_its_reset_and_is_no_question():
    # what Claude Code shows when the account's usage limit stopped a turn that goes on by itself
    limited = ("  ⎿  You've hit your session limit · resets 1:30am\n"
               "⏺ Usage limit reached · continuing automatically at 1:30am · esc to cancel\n"
               "✻ Brewed for 6s · done 11:10 PM\n"
               "───────────\n❯ \n───────────\n"
               "  ⚠ Usage limit reached · limit resets 1:30am\n"
               "    Continuing automatically at 1:30am · esc to cancel · /usage-credits to continue now\n"
               "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n")
    ok, why = cu.empty_prompt(limited)
    assert not ok and why.startswith(cu.LIMITED) and "1:30am" in why, why
    assert why != cu.ASKING, "a notice under the input line is not a question"
    # after it continued, the stopped turn's own message stays above the input line: not a wait
    continued = ("⏺ Usage limit reached · continuing automatically at 1:30am · esc to cancel\n"
                 "⏺ Done.\n───────────\n❯ \n───────────\n  ⏵⏵ bypass permissions on\n")
    assert cu.empty_prompt(continued) == (True, "its input line is empty")


def test_ready_names_the_wait_for_the_limit_and_does_not_restart(tmp_path, monkeypatch):
    projects, _ = _chat_dir(tmp_path)
    monkeypatch.setattr(cu, "last_activity", lambda p: ago(900))
    screen = ("⏺ Usage limit reached · continuing automatically at 1:30am · esc to cancel\n"
              "───\n❯ \n───\n  ⚠ Usage limit reached · limit resets 1:30am\n"
              "    Continuing automatically at 1:30am · esc to cancel\n")
    for blocks in (True, False):
        ok, why = cu.ready(100, MCP_ONLY, "C1", screen, ago(3600), NOW, projects=projects,
                           question_blocks=blocks)
        assert not ok and why.startswith(cu.LIMITED), why


def test_command_lines_runs_ps_with_the_given_env():
    seen = {}

    def run(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, "7 sleep 1\n", "")
    assert cu.command_lines([7], run=run, env={"PATH": "/bin"}) == {7: "sleep 1"}
    assert seen.get("env") == {"PATH": "/bin"}
    assert cu.empty_prompt(None) == (False, cu.UNREAD)


def test_tools_called_reads_back_to_since_and_only_real_calls(tmp_path):
    def call(at, *names, text=""):
        blocks = [{"type": "tool_use", "id": f"t{i}", "name": n, "input": {}} for i, n in enumerate(names)]
        if text:
            blocks.append({"type": "text", "text": text})
        return {"type": "assistant", "timestamp": at, "message": {"role": "assistant", "content": blocks}}
    rows = [
        call("2026-01-02T09:00:00.000Z", "mcp__srv__old"),
        {"type": "user", "timestamp": "2026-01-02T09:30:00.000Z", "message": {"content": "hello"}},
        call("2026-01-02T10:00:00.000Z", "mcp__srv__ask", "Bash"),
        # a shell command that only names a tool is not a call of it
        call("2026-01-02T10:05:00.000Z", "Bash", text='run "mcp__srv__named" by hand'),
        call("2026-01-02T10:10:00.000Z", "mcp__other__list"),
        call("2026-01-02T10:20:00.000Z", "mcp__srv__list"),
    ]
    f = tmp_path / "chat.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    assert cu.tools_called(f, "2026-01-02T09:45:00Z", prefix="mcp__srv__") == {"mcp__srv__ask", "mcp__srv__list"}
    assert cu.tools_called(f, dt.datetime(2026, 1, 2, 10, 15), prefix="mcp__srv__") == {"mcp__srv__list"}, \
        "a naive time is taken as UTC"
    assert cu.tools_called(f, prefix="mcp__srv__") == {"mcp__srv__old", "mcp__srv__ask", "mcp__srv__list"}
    assert cu.tools_called(f, "2026-01-02T10:00:00Z") == {"mcp__srv__ask", "Bash", "mcp__other__list",
                                                          "mcp__srv__list"}, "with no prefix, every tool"
    assert cu.tools_called(f, "2026-01-03T00:00:00Z", prefix="mcp__srv__") == set()
    assert cu.tools_called(None) is None and cu.tools_called(tmp_path / "missing.jsonl") is None


def test_tools_called_reads_no_further_than_its_limit(tmp_path):
    big = {"type": "user", "timestamp": "2026-01-02T10:30:00.000Z", "message": {"content": "x" * 4000}}
    early = {"type": "assistant", "timestamp": "2026-01-02T10:00:00.000Z",
             "message": {"content": [{"type": "tool_use", "id": "a", "name": "mcp__srv__ask", "input": {}}]}}
    f = tmp_path / "chat.jsonl"
    f.write_text(json.dumps(early) + "\n" + json.dumps(big) + "\n")
    assert cu.tools_called(f, prefix="mcp__srv__") == {"mcp__srv__ask"}
    assert cu.tools_called(f, prefix="mcp__srv__", limit=4200) == set(), "a call before the window is not found"


SERVER = '''
import json

TIMEOUT = 60


def _call(path):
    return {"path": path, "timeout": TIMEOUT}


def build():
    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("demo")

    @mcp.tool()
    def ask(question: str) -> str:
        """Ask the service a question."""
        return json.dumps(_call("/ask?q=" + question))

    @mcp.tool()
    def status() -> str:
        """The service's state."""
        return json.dumps(_call("/status"))

    return mcp
'''


def test_tool_digests_name_the_tools_whose_code_changed():
    before = cu.tool_digests(SERVER)
    assert set(before) == {"ask", "status", ""}
    assert cu.tool_digests(SERVER.replace("return json.dumps(_call(\"/status\"))",
                                          "# a comment changes nothing\n        return json.dumps(_call(\"/status\"))")) == before
    one = cu.tool_digests(SERVER.replace('"""The service\'s state."""', '"""The service\'s state, now."""'))
    assert [k for k in before if before[k] != one[k]] == ["status"], "a new description changes that tool only"
    arg = cu.tool_digests(SERVER.replace("def ask(question: str)", "def ask(question: str, short: bool = False)"))
    assert [k for k in before if before[k] != arg[k]] == ["ask"], "a new argument changes that tool only"
    shared = cu.tool_digests(SERVER.replace("TIMEOUT = 60", "TIMEOUT = 90"))
    assert [k for k in before if before[k] != shared[k]] == [""], "shared code changes the shared digest"
    helper = cu.tool_digests(SERVER.replace('return {"path": path, "timeout": TIMEOUT}',
                                            'return {"path": path, "timeout": TIMEOUT, "retries": 2}'))
    assert [k for k in before if before[k] != helper[k]] == [""], \
        "a changed helper body changes the shared digest and no tool's"
    body = cu.tool_digests(SERVER.replace('json.dumps(_call("/ask?q=" + question))',
                                          'json.dumps(_call("/ask?question=" + question))'))
    assert [k for k in before if before[k] != body[k]] == ["ask"], \
        "a changed tool body leaves the shared digest alone"
    added = cu.tool_digests(SERVER.replace("    return mcp", "    @mcp.tool()\n    def ping() -> str:\n"
                                                             "        return \"pong\"\n\n    return mcp"))
    assert set(added) - set(before) == {"ping"} and all(added[k] == before[k] for k in before), \
        "a new tool is a new name, and the others keep their digests"
    assert cu.tool_digests("def broken(:\n") == {}


def test_code_only_tool_digests_ignore_every_description():
    before = cu.tool_digests(SERVER, code_only=True)
    assert set(before) == {"ask", "status", ""}
    assert before != cu.tool_digests(SERVER), "the two readings are different digests"
    told = cu.tool_digests(SERVER.replace('"""The service\'s state."""', '"""The service\'s state, now."""'),
                           code_only=True)
    assert told == before, "a new description changes no code-only digest"
    helper = SERVER.replace("def _call(path):\n", 'def _call(path):\n    """Call the service."""\n')
    assert cu.tool_digests(helper, code_only=True) == before, "nor does a helper's docstring"
    module = '"""A demo server."""\n' + SERVER
    assert cu.tool_digests(module, code_only=True) == before, "nor the module's"
    bare = SERVER.replace('        """The service\'s state."""\n        return json.dumps(_call("/status"))\n',
                          '        """The service\'s state."""\n')
    assert cu.tool_digests(bare, code_only=True)["status"] != before["status"], \
        "a tool left with only its docstring is a changed tool, read as a pass"
    arg = cu.tool_digests(SERVER.replace("def ask(question: str)", "def ask(question: str, short: bool = False)"),
                          code_only=True)
    assert [k for k in before if before[k] != arg[k]] == ["ask"], "a new argument still changes that tool"
    code = cu.tool_digests(SERVER.replace('_call("/status")', '_call("/state")'), code_only=True)
    assert [k for k in before if before[k] != code[k]] == ["status"], "a changed line still changes that tool"
    shared = cu.tool_digests(SERVER.replace("TIMEOUT = 60", "TIMEOUT = 90"), code_only=True)
    assert [k for k in before if before[k] != shared[k]] == [""], "shared code still changes the shared digest"


def _rows(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


def _answer(at, read, write=0, fresh=2, **more):
    return {"type": "assistant", "timestamp": at, "message": {"usage": {
        "input_tokens": fresh, "cache_read_input_tokens": read, "cache_creation_input_tokens": write, "output_tokens": 900}}, **more}


BOUNDARY = {"type": "system", "subtype": "compact_boundary", "timestamp": "2030-01-01T10:00:00Z",
            "compactMetadata": {"trigger": "manual", "preTokens": 500000, "postTokens": 30000, "durationMs": 90500}}


def test_prompt_size_is_the_newest_response_and_leaves_out_a_subagent(tmp_path):
    t = _rows(tmp_path / "t.jsonl", [_answer("2030-01-01T09:00:00Z", 100), _answer("2030-01-01T09:01:00Z", 400000, 1000),
                                     _answer("2030-01-01T09:02:00Z", 5, isSidechain=True),
                                     {"type": "user", "timestamp": "2030-01-01T09:03:00Z"}])
    assert cu.prompt_size(t) == {"tokens": 401002, "at": "2030-01-01T09:01:00Z", "boundary": None, "after_boundary": None}


def test_prompt_size_after_a_compaction_is_unknown_until_it_answers(tmp_path):
    t = _rows(tmp_path / "t.jsonl", [_answer("2030-01-01T09:00:00Z", 500000), BOUNDARY,
                                     {"type": "user", "isCompactSummary": True, "timestamp": "2030-01-01T10:00:00Z"}])
    got = cu.prompt_size(t)
    assert (got["tokens"], got["at"], got["after_boundary"]) == (None, None, None)
    assert got["boundary"] == {"at": "2030-01-01T10:00:00Z", "trigger": "manual", "pre": 500000, "post": 30000, "seconds": 90.5}


def test_prompt_size_gives_the_first_prompt_after_the_compaction(tmp_path):
    t = _rows(tmp_path / "t.jsonl", [_answer("2030-01-01T09:00:00Z", 500000), BOUNDARY,
                                     _answer("2030-01-01T10:01:00Z", 20000, 140000),
                                     _answer("2030-01-01T10:02:00Z", 170000, 500)])
    got = cu.prompt_size(t)
    assert (got["tokens"], got["after_boundary"]) == (170502, 160002)


def test_prompt_size_leaves_out_an_old_answer_written_after_the_compaction(tmp_path):
    t = _rows(tmp_path / "t.jsonl", [_answer("2030-01-01T09:00:00Z", 500000), BOUNDARY,
                                     _answer("2030-01-01T09:30:00Z", 320000),
                                     _answer("2030-01-01T10:01:00Z", 20000, 116000),
                                     _answer("2030-01-01T10:02:00Z", 280000)])
    got = cu.prompt_size(t)
    assert (got["tokens"], got["at"], got["after_boundary"]) == (280002, "2030-01-01T10:02:00Z", 136002)


def test_prompt_size_is_unknown_when_only_old_answers_follow_the_compaction(tmp_path):
    t = _rows(tmp_path / "t.jsonl", [_answer("2030-01-01T09:00:00Z", 500000), BOUNDARY,
                                     _answer("2030-01-01T09:30:00Z", 320000)])
    got = cu.prompt_size(t)
    assert (got["tokens"], got["at"], got["after_boundary"]) == (None, None, None)
    assert got["boundary"] is not None


def test_prompt_size_counts_an_answer_stamped_with_the_compaction_time(tmp_path):
    t = _rows(tmp_path / "t.jsonl", [_answer("2030-01-01T09:00:00Z", 500000), BOUNDARY,
                                     _answer("2030-01-01T10:00:00Z", 50000)])
    got = cu.prompt_size(t)
    assert (got["tokens"], got["at"], got["after_boundary"]) == (50002, "2030-01-01T10:00:00Z", 50002)


@pytest.mark.parametrize("bad", [None, "", "no time", 1893456000, "0001-01-01T00:00:00+05:00"])
def test_prompt_size_counts_an_answer_whose_time_or_the_compactions_cannot_be_read(tmp_path, bad):
    answer = _rows(tmp_path / "answer.jsonl", [BOUNDARY, _answer(bad, 50000)])
    assert cu.prompt_size(answer)["after_boundary"] == 50002
    boundary = _rows(tmp_path / "boundary.jsonl", [{**BOUNDARY, "timestamp": bad}, _answer("2030-01-01T09:30:00Z", 50000)])
    assert cu.prompt_size(boundary)["after_boundary"] == 50002


def test_prompt_size_skips_a_response_nothing_paid_for_and_says_when_it_cannot_read(tmp_path):
    t = _rows(tmp_path / "t.jsonl", [_answer("2030-01-01T09:00:00Z", 1000), _answer("2030-01-01T09:01:00Z", 0, fresh=0)])
    assert cu.prompt_size(t)["tokens"] == 1002
    assert cu.prompt_size(None) is None
    assert cu.prompt_size(tmp_path / "gone.jsonl") is None


def test_prompt_size_of_a_conversation_with_no_response_knows_nothing(tmp_path):
    t = _rows(tmp_path / "t.jsonl", [{"type": "user", "timestamp": "2030-01-01T09:00:00Z"}])
    assert cu.prompt_size(t) == {"tokens": None, "at": None, "boundary": None, "after_boundary": None}


SPINNING = """
\u273b Worked for 2s
\u276f /compact
\u2733 Compacting conversation\u2026 (4s \u00b7 \u2193 295 tokens)
  \u23bf  Tip: Use /config to change your default permission mode
\u2500\u2500\u2500\u2500
\u276f
\u2500\u2500\u2500\u2500
  \u23f5\u23f5 auto mode on \u00b7 esc to interrupt
"""


def test_compacting_is_read_from_the_lines_above_the_input_line():
    assert cu.compacting(SPINNING)
    assert cu.compacting(SPINNING.replace("\u2733", "\u00b7"))
    assert cu.empty_prompt(SPINNING)[0]            # why it needs its own reader
    assert not cu.compacting("\u276f /compact\n  \u23bf  Compacted (ctrl+o to see full summary)\n\u276f\n")
    assert not cu.compacting(None)
    assert not cu.compacting("Compacting conversation\u2026 (4s)\n")       # no input line under it
    far = "Compacting conversation is what the design calls it\n" + "text\n" * 8 + "\u276f\n"
    assert not cu.compacting(far)
    assert not cu.compacting("  we talked about Compacting conversation here today\n\u276f\n")


def test_ready_says_no_while_a_session_compacts(monkeypatch):
    now = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(cu, "last_activity", lambda *a, **k: now - dt.timedelta(minutes=5))
    monkeypatch.setattr(cu, "transcript_of", lambda *a, **k: None)
    monkeypatch.setattr(cu, "background_agent", lambda *a, **k: None)
    ended = now - dt.timedelta(minutes=5)
    assert cu.ready(1, {1: {"ppid": 0}}, "x", SPINNING, ended, now, commands={}) == (False, cu.COMPACTS)
    assert cu.ready(1, {1: {"ppid": 0}}, "x", "\u2500\u2500\u2500\n\u276f\n\u2500\u2500\u2500\n", ended, now, commands={})[0]


def test_the_remote_control_menu_is_seen_whatever_its_escape_word():
    """The menu's last line is read loosely, so a third renaming of its hint is still the menu. A
    running turn's "esc to interrupt" is never the hint, and the menu's words in the conversation,
    above an input box, are never the menu, so a busy session is never sent an Escape."""
    assert cu.rc_menu(RC_MENU_SCREEN.replace("Esc to continue", "Esc to dismiss"))
    assert cu.rc_menu(RC_MENU_SCREEN.replace("Enter to select · Esc to continue", "Esc to go back"))
    # a busy session whose conversation mentions the menu, with the running turn's hint as the last line
    busy = ("⏺ The menu offers Disconnect this session and Show QR code.\n✢ Working… (13s)\n───\n❯ \n───\n"
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt")
    assert not cu.rc_menu(busy)
    # the same words above an input box, with any other last line, are text in the conversation
    talk = ("⏺ It offers Disconnect this session.\n───\n❯ \n───\n  ⏵⏵ accept edits on · esc to undo")
    assert not cu.rc_menu(talk)
    # another menu with an escape hint and no Disconnect line is not this one
    assert not cu.rc_menu("Pick one\n❯ First\n  Second\nEnter to select · Esc to close")
def test_dialog_names_what_holds_the_screen_and_presses_nothing():
    """Each dialog that takes the place of the input line is named, the rating question above the input
    line is named too, and a busy or idle session with its input line on screen holds none."""
    assert cu.dialog(RC_MENU_SCREEN) == "remote_control_menu"
    assert cu.dialog(RC_MENU_SCREEN.replace("Enter to select · Esc to continue", "Esc to close")) == \
        "remote_control_menu"
    trust = ("Do you trust the files in this folder?\n\n/home/user/project\n\n"
             "❯ 1. Yes, I trust this folder\n  2. No, exit\n\nEnter to confirm · Esc to cancel")
    assert cu.dialog(trust) == "trust_folder"
    leaving = "You have 1 unsent feedback draft.\n\nEnter to review & send, Esc to discard and exit"
    assert cu.dialog(leaving) == "exit_feedback"
    allow = ("Bash command\n  rm -rf build\nDo you want to proceed?\n❯ 1. Yes\n  2. No\n\n"
             "Esc to cancel")
    assert cu.dialog(allow) == "permission"
    pick = "Which branch?\n❯ 1. main\n  2. develop\nEnter to select · ↑/↓ to navigate · Esc to cancel"
    assert cu.dialog(pick) == "question"
    unknown = "Something new\n❯ 1. Keep\n  2. Drop\nPress enter to go on"
    assert cu.dialog(unknown) == "other: Press enter to go on"
    survey = ("⏺ Done.\n\n● How is Claude doing this session? (optional)\n  1: Bad    2: Fine   3: Good   "
              "0: Dismiss\n───\n❯ \n───\n  ⏵⏵ accept edits on")
    assert cu.dialog(survey) == "survey"
    # a session busy with a turn keeps its input line below the spinner: no dialog
    busy = ("⏺ Running the tests\n✢ Working… (13s · esc to interrupt)\n───\n❯ \n───\n"
            "  ⏵⏵ accept edits on · esc to interrupt")
    assert cu.dialog(busy) is None
    idle = "⏺ Done, the tests pass.\n───\n❯ \n───\n  ⏵⏵ accept edits on"
    assert cu.dialog(idle) is None
    # words of a dialog in the conversation, with the input line below them, are no dialog
    talk = "⏺ It asked: Do you want to proceed? Enter to select.\n───\n❯ \n───\n  ⏵⏵ accept edits on"
    assert cu.dialog(talk) is None
    assert cu.dialog(None) is None and cu.dialog("") is None


def _framed(tasks: int, box: str = "❯", label: str | None = None,
            task_text: str = "running", reported: int | None = None) -> str:
    """A screen with the input box framed by two rules and `tasks` task lines below the lower one.

    Claude Code lists one line per background task under the box, so the box's distance from the
    bottom grows with the work in flight. The rules are as wide as a real pane's, because the top
    one carries a label set inside it and a label is only a small share of that width. A screen can
    report more tasks than it has room to list, which `reported` sets apart from the lines drawn.
    """
    width = 234
    top = "─" * width if label is None else (
        "─" * 8 + f" {label} " + "─" * (width - 10 - len(label)))
    out = ["Some earlier output", "more output", top, box, "─" * width,
           f"  ⏵⏵ bypass permissions on · {reported or tasks} background tasks"]
    out += [f"  └ task {i} {task_text}" for i in range(tasks)]
    return "\n".join(out)


def test_the_box_is_found_under_any_number_of_task_lines():
    """(1) (2) (3) The box is read wherever the task list puts it."""
    for tasks in (0, 5, 14):
        ok, why = cu.empty_prompt(_framed(tasks))
        assert ok, f"{tasks} tasks: {why}"


def test_the_box_is_found_nine_lines_from_the_bottom():
    """(4) The live case a fixed eight-line window missed."""
    # a real screen reports more tasks than it has room to list: 14 reported, 6 lines drawn,
    # which with the lower rule and the status line puts the box exactly 9 lines up
    screen = _framed(6, reported=14)
    lines = [ln for ln in screen.splitlines() if ln.strip()]
    box = [i for i, ln in enumerate(lines) if ln.strip().startswith("❯")][-1]
    assert len(lines) - box == 9, f"this shape must put the box 9 lines up, not {len(lines) - box}"
    assert cu.empty_prompt(screen)[0]


def test_a_half_typed_box_under_a_task_list_is_refused_as_typed():
    """(5) A message joined to half-typed text would send both."""
    assert cu.empty_prompt(_framed(14, box="❯ git stat")) == (False, cu.TYPED)


def test_a_top_rule_carrying_a_session_name_is_still_a_rule():
    """(6) The top rule has a label set inside it, so a rule-characters-only test misses it."""
    assert cu.empty_prompt(_framed(14, label="some-session"))[0]
    assert cu.empty_prompt(_framed(0, label="a-much-longer-session-name"))[0]


def test_a_prompt_character_with_a_rule_on_one_side_only_is_not_the_box():
    """(7) Prose and an answered question's echo have a rule on one side at most."""
    prose = "\n".join(["I ran ❯ git status for you", "and here is what it said",
                       "─" * 40, "  ⏵⏵ bypass permissions on · 2 background tasks"])
    lines = [ln.strip() for ln in prose.splitlines() if ln.strip()]
    assert cu._input_box(lines) is None
    assert not cu.empty_prompt(prose)[0]


def test_a_task_label_holding_a_dialog_s_words_is_not_a_question():
    """(8) Below the lower rule a task's label is free text, and nothing is being asked."""
    screen = _framed(3, task_text="waiting for the user to press enter")
    ok, why = cu.empty_prompt(screen)
    assert ok, why
    assert cu.dialog(screen) is None


def test_a_question_s_option_line_is_not_the_box_even_when_framed():
    """(9) A question draws its options with the same character the input line uses.

    A real screen can frame them, so the frame alone cannot tell them apart, and OPTION is what
    does. Sending here would answer the question with whatever was sent.
    """
    framed_option = _framed(2, box="❯ 1. Yes")
    assert cu._input_box([ln.strip() for ln in framed_option.splitlines() if ln.strip()]) is None
    assert not cu.empty_prompt(framed_option)[0]


def test_the_refusal_says_which_frame_was_missing_without_quoting_the_screen():
    """(10) The reason names line kinds and counts, so no session's own words travel with it."""
    # shape (7) itself, a line that STARTS with the prompt character and has a rule below only
    echoed = "\n".join(["an answered question left this behind", "❯ some words of its own",
                        "─" * 40, "  tasks below", "  └ task 0 running",
                        "  └ task 1 running"])
    ok, why = cu.empty_prompt(echoed)
    assert not ok
    assert "a rule below and none above" in why, why
    assert "3 line(s) below the last rule" in why, why
    for word in ("some words of its own", "an answered question"):
        assert word not in why, why
    # a prompt character inside a line is no input line at all, and the reason says so
    mid = "\n".join(["I ran ❯ git status for you", "─" * 40, "  └ task 0 running"])
    assert "no input line" in cu.empty_prompt(mid)[1]




def test_the_status_area_is_counted_by_position_not_by_its_glyphs():
    """The real screen's task lines carry no box-drawing branch, so a glyph count reads zero.

    It draws a filled circle for the first entry and an open one for the rest, and the filled
    circle also begins Claude's own messages higher up the screen, so neither glyph marks the
    status area. Its position does: everything below the last rule.
    """
    screen = "\n".join([
        "⏺ a message of Claude's own, far above the box",
        "  some output under it",
        "─" * 234,                     # the top rule, but no input line at all
        "  ⏵⏵ bypass permissions on · 14 background tasks · ↓ to manage",
        "⏺ main",
        "◯ general-purpose  waiting on something",
        "◯ general-purpose  waiting on another thing",
        "◯ general-purpose  and a third",
        "◯ general-purpose  and a fourth",
    ])
    ok, why = cu.empty_prompt(screen)
    assert not ok
    # six lines sit below that rule: the status line, the filled entry and four open ones
    assert "6 line(s) below the last rule" in why, why
    assert "no input line" in why, why
    # and nothing of the screen's own text is repeated
    for word in ("general-purpose", "a message of Claude's own", "waiting on"):
        assert word not in why, why


def test_a_screen_with_no_rule_at_all_says_so():
    """With no rule anywhere there is no status area to count, which the reason states."""
    ok, why = cu.empty_prompt("just some output\nand another line\n")
    assert not ok
    assert "no rule anywhere" in why, why


def _session_file(folder, pid, **data):
    (folder / f"{pid}.json").write_text(json.dumps({"pid": pid, **data}))


def test_turns_reads_each_running_process_status(tmp_path):
    _session_file(tmp_path, 101, name="build", status="idle")
    _session_file(tmp_path, 102, name="docs", status="busy")
    _session_file(tmp_path, 103, name="gone", status="busy")          # its process has ended
    (tmp_path / "104.json").write_text("{not json")                    # running, unreadable
    (tmp_path / "105.abc.key").write_text("x")                         # not a session file
    got = cu.turns(folder=tmp_path, alive=lambda pid: pid != 103)
    assert got == [{"pid": 101, "name": "build", "status": "idle"},
                   {"pid": 102, "name": "docs", "status": "busy"},
                   {"pid": 104, "name": None, "status": None}]


def test_quiet_only_when_every_running_process_is_idle(tmp_path):
    _session_file(tmp_path, 101, name="build", status="idle")
    _session_file(tmp_path, 103, name="gone", status="busy")
    filed = {101: "claude -n build"}
    ok, why = cu.quiet(folder=tmp_path, alive=lambda pid: pid != 103, running=lambda: filed)
    assert ok and why == "all 1 Claude Code sessions are idle"
    _session_file(tmp_path, 102, name="docs", status="shell")
    (tmp_path / "104.json").write_text("{}")
    ok, why = cu.quiet(folder=tmp_path, alive=lambda pid: pid != 103, running=lambda: filed)
    assert not ok and why == "2 of 3 Claude Code sessions are not idle: docs (shell), pid 104 (unknown)"


def test_a_claude_process_with_no_session_file_is_not_quiet(tmp_path):
    """A running claude with no file of its own has no reading, so it counts as working; the browser
    extension's message host is not a session and is left out; an unreadable process list is never quiet."""
    _session_file(tmp_path, 101, name="build", status="idle")
    procs = {101: "claude -n build", 205: "claude --resume abc -n helper --model x",
             919: "/usr/local/bin/claude --chrome-native-host"}
    ok, why = cu.quiet(folder=tmp_path, alive=lambda pid: True, running=lambda: procs)
    assert not ok and why == "1 of 2 Claude Code sessions are not idle: helper (no session file)", why
    del procs[205]
    ok, why = cu.quiet(folder=tmp_path, alive=lambda pid: True, running=lambda: procs)
    assert ok and why == "all 1 Claude Code sessions are idle", why
    ok, why = cu.quiet(folder=tmp_path, alive=lambda pid: True, running=lambda: None)
    assert not ok and why == "the running claude processes could not be listed"


def test_running_claude_lists_only_claude_programs(monkeypatch):
    listing = ("  10 /usr/local/bin/claude /usr/local/bin/claude -n build\n"
               "  11 node node /x/claude-thing.js\n"
               "  12 claude claude\n"
               "  13 /bin/zsh zsh -c claude -n fake\n")
    row = cu.proclist.Process(1, 1, cu.os.getuid(), 0.0, False, "")
    monkeypatch.setattr(cu.proclist, "snapshot", lambda: {
        10: (row, ["/usr/local/bin/claude", "-n", "build"]), 11: (row, ["node", "/x/claude-thing.js"]),
        12: (row, ["claude"]), 13: (row, ["zsh", "-c", "claude -n fake"]), 14: (row, None)})
    assert cu.running_claude() == {10: "/usr/local/bin/claude -n build", 12: "claude"}
    monkeypatch.setattr(cu.proclist, "snapshot", lambda: None)       # where the kernel gives no list, one ps
    monkeypatch.setattr(cu.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, listing, ""))
    assert cu.running_claude() == {10: "/usr/local/bin/claude -n build", 12: "claude"}
    monkeypatch.setattr(cu.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "x"))
    assert cu.running_claude() is None


def test_quiet_reads_this_machine():
    ok, why = cu.quiet()
    assert isinstance(ok, bool) and ("Claude Code sessions" in why or "could not be listed" in why)
    assert isinstance(cu.running_claude(), dict)
