"""The flows that point a session to the right way."""
import json

import pytest

from claude_ops.hooks import flows, route_flows


def outcome(name, tool, tool_input=None, settings=None, **payload):
    specs = {"flows": {"a": {"function": f"claude_ops.hooks.route_flows:{name}", "settings": settings or {},
                             "events": ["PreToolUse", "PostToolUse"]}}}
    payload = {"tool_name": tool, "tool_input": tool_input or {}, **payload}
    return flows.outcome(specs, "a", payload)[0]


@pytest.mark.parametrize("query, want", [
    ("select:mcp__mail__search", "held"), ("select:mcp__mail__search,mcp__notes__add", "held"),
    ("select:mcp__notes__add", "passed"), ("send a mail", "none"), ("select:Read", "none")])
def test_a_search_for_a_parked_server_is_named(tmp_path, query, want):
    parked = tmp_path / "parked.json"
    parked.write_text(json.dumps({"mcpServers": {"mail": {}}}))
    assert outcome("parked_server", "ToolSearch", {"query": query}, {"file": str(parked)}) == want


@pytest.mark.parametrize("answer, want", [
    ({"same_file": {"open": 3}}, "held"), ([{"type": "text", "text": '{"same_file": {"open": 2}}'}], "held"),
    ('{"same_file": {"open": 1}}', "passed"), ({"ok": True}, "none"), ("no json", "none"), (None, "none")])
def test_a_repeated_raise_is_counted(answer, want):
    got = outcome("repeated", "mcp__notes__add", settings={"key": "same_file.open"},
                  hook_event_name="PostToolUse", tool_response=answer)
    assert got == want


@pytest.mark.parametrize("newest, want", [
    (["1a2b the nightly backup fails", "3c4d nightly backup still fails"], "held"),
    (["1a2b the nightly backup fails", "3c4d a wake named a closed request"], "passed"),
    (["1a2b the login page is slow", "3c4d colours of the header"], "passed"),
    (["1a2b The nightly backup fails again", "3c4d the nightly backup fails again"], "held"),
    (["1a2b what fails when this runs again", "3c4d this fails again when that does"], "passed")])
def test_only_earlier_raises_with_a_like_subject_count(newest, want):
    got = outcome("repeated", "mcp__notes__add", {"subject": "The nightly backup fails again"}, {"key": "same.newest", "alike": "subject"},
                  hook_event_name="PostToolUse", tool_response={"same": {"newest": newest}})
    assert got == want


def test_the_record_is_asked_before_the_first_look_for_a_fault(tmp_path):
    talk = tmp_path / "talk.jsonl"
    talk.write_text('{"name":"Bash"}\n')
    settings = {"commands": r"\blaunchctl list\b", "tool": "mcp__record__whats_wrong"}
    look = lambda command: outcome("ask_first", "Bash", {"command": command}, settings, transcript_path=str(talk))
    assert look("launchctl list | grep x") == "held"
    for harmless in ("echo launchctl list", "man launchctl list", "git log --grep 'launchctl list'"):
        assert look(harmless) == "none", harmless
    assert look("cd /tmp && sudo launchctl   list") == "held"
    talk.write_text("x" * ((1 << 20) - 5) + '"name":"mcp__record__whats_wrong"\n')
    assert look("launchctl list") == "passed"


def test_a_conversation_that_cannot_be_read_holds_nothing(tmp_path):
    settings = {"commands": "look", "tool": "t"}
    got = outcome("ask_first", "Bash", {"command": "look"}, settings, transcript_path=str(tmp_path / "none"))
    assert got == "broken"
    assert route_flows.ask_first


FAULTS = ["service://launchd/dev.example.sync\tservice is down", "node://box\tport 8787 does not answer",
          "node://box\tdisk is 80% full", "service://backup/zebra-store\tbackup took 3000 hours",
          "repository://github/example/site\tchecks are red"]


@pytest.mark.parametrize("command, want", [
    ("launchctl print gui/501/dev.example.sync", "held"), ("launchctl list | grep dev.example.sync", "held"),
    ("lsof -nP -iTCP:8787", "held"), ("lsof -ti:8787", "held"), ("lsof -i :8787", "held"),
    ("lsof -nP -iTCP:878", "passed"), ("ps aux | grep other-thing", "passed"), ("ps aux | grep -v grep", "none"),
    ("lsof -p 8787", "none"), ("lsof -i TCP:8787", "held"), ("lsof -nPiTCP@localhost:8787", "held"),
    ("lsof -i:443,8787", "held"), ("lsof -i:80", "passed"), ("ps aux | grep -A 3000 other-thing", "passed"),
    ("ps aux | grep -E 'dev.example.sync|other-thing'", "held"), ("ps aux | grep '[z]ebra-store'", "held"),
    ("ps aux | grep service", "none"), ("ps aux | grep 'dev\\.example\\.sync'", "held"), ("pgrep -f /opt/x/zebra-store", "held"),
    ("launchctl list | grep /tmp/dev.example.sync.plist", "held"), ("ps aux | grep 'dev.*sync'", "none"),
    ("pgrep -f /opt/zebra-store/run", "none"), ("ps aux | grep 'zebra-stor[a-z]'", "none"), ("ps aux | grep 'zebra\\d+'", "none"), ("grep zebra-store notes.txt; lsof -p 1", "none"),
    ("ps aux | grep -v grep | grep zebra-store", "held"), ("pgrep -fl zebra-store && ps -p 1", "held"), ("launchctl print system", "none"), ("ps aux | grep '^zebra-store$'", "held"),
    ("ps aux | grep -E '(zebra-store|other-thing)'", "held"), ("launchctl print gui/501/dev.example.sync.plist", "held"), ("launchctl list", "none"), ("echo lsof -i:8787", "none")])
def test_a_known_fault_about_what_is_looked_at_is_shown(command, want, tmp_path):
    listing = tmp_path / "faults"
    listing.write_text("\n".join(FAULTS) + "\n")
    settings = {"commands": r"launchctl (?:list|print)|ps |lsof |pgrep ", "list": ["cat", str(listing)]}
    assert outcome("known_faults", "Bash", {"command": command}, settings) == want


def test_a_list_of_faults_that_is_not_given_holds_nothing():
    settings = {"commands": "lsof ", "list": ["false"]}
    assert outcome("known_faults", "Bash", {"command": "lsof -i:8787"}, settings) == "broken"


def test_a_word_of_the_machine_itself_names_nothing(tmp_path):
    listing = tmp_path / "faults"
    listing.write_text("\n".join(FAULTS) + "\n")
    settings = {"commands": "ps ", "list": ["cat", str(listing)], "ignore": ["Zebra-Store"]}
    assert outcome("known_faults", "Bash", {"command": "ps aux | grep zebra-store"}, settings) == "none"
