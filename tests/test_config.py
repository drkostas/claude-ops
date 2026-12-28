"""Versions, processes and fingerprints of what Claude Code loads."""
import json
import subprocess

import pytest

from claude_ops import config as cc


def test_versions():
    assert cc.version_of_binary("/Users/x/.local/share/claude/versions/2.1.294") == "2.1.294"
    assert cc.version_of_binary("/usr/bin/node") is None
    assert cc.version_of_binary(None) is None


def test_versions_in_the_bundle_layout():
    bundle = "/Users/x/.local/share/claude/versions/bundles/2.1.351@f4f43b9b4fde.b77e3ba6"
    assert cc.version_of_binary(bundle + "/claude.app/Contents/MacOS/claude") == "2.1.351"
    assert cc.version_of_binary(bundle) == "2.1.351"
    assert cc.version_of_binary("/Users/x/.local/share/claude/versions/bundles/2.1.347") == "2.1.347"
    # near misses: the folders themselves, and another program inside a bundle, carry no version
    assert cc.version_of_binary("/Users/x/.local/share/claude/versions/bundles") is None
    assert cc.version_of_binary(bundle + "/claude.app/Contents/MacOS/helper") is None


def test_installed_version_follows_the_launcher_into_a_bundle(tmp_path):
    target = tmp_path / "claude/versions/bundles/2.1.351@abc.def/claude.app/Contents/MacOS/claude"
    target.parent.mkdir(parents=True)
    target.write_text("")
    launcher = tmp_path / "claude-launcher"
    launcher.symlink_to(target)
    assert cc.installed_version(launcher) == "2.1.351"


def test_ps_is_parsed_with_its_five_word_start_time():
    ps = cc.parse_ps("  100     1 Thu Oct  9 12:00:00 2026 claude\n"
                     "  101   100 Thu Oct  9 12:00:01 2026 /bin/zsh\nbroken line\n")
    assert ps[100]["comm"] == "claude" and ps[101]["ppid"] == 100 and set(ps) == {100, 101}
    assert cc.is_claude(ps[100]) and not cc.is_claude(ps[101]) and not cc.is_claude(None)


def test_fingerprints(tmp_path):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text('{"mcpServers": {"x": 1, "y": 2}, "numStartups": 5}')
    b.write_text('{"numStartups": 9, "mcpServers": {"y": 2, "x": 1}}')
    assert cc.digest_json(a, "mcpServers") == cc.digest_json(b, "mcpServers")
    assert cc.digest_json(a) != cc.digest_json(b)
    assert cc.digest_json(tmp_path / "missing.json") is None
    assert cc.digest_files([tmp_path / "missing"]) is None
    assert cc.digest_files([a]) != cc.digest_files([a, b])


def test_settings_digest_leaves_out_what_a_running_session_reloads(tmp_path):
    s = tmp_path / "settings.json"
    base = {"model": "opus", "env": {"A": "1"}, "statusLine": {"type": "command", "command": "x"},
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]},
            "permissions": {"allow": ["Bash(ls:*)"], "deny": []}}

    def digest(**change):
        s.write_text(json.dumps({**base, **change}))
        return cc.settings_digest(s)

    first = digest()
    assert first is not None and first == digest()
    # a session picks these up while it runs, so they need no restart
    assert digest(hooks={"PreToolUse": [{"matcher": "Bash|mcp__x__.*", "hooks": []}]}) == first
    assert digest(permissions={"allow": ["Bash(ls:*)", "Read"], "deny": []}) == first
    assert digest(hooks={}, permissions={}) == first
    # these are read once at start, or not known to be reloaded, so a change still counts
    assert digest(model="sonnet") != first
    assert digest(env={"A": "2"}) != first
    assert digest(statusLine={"type": "command", "command": "y"}) != first
    assert digest(effortLevel="high") != first
    # a removed blockReadsOutsideWorkingDirectories stays in force until the session restarts
    blocked = digest(permissions={"allow": [], "blockReadsOutsideWorkingDirectories": True})
    assert blocked != first and digest(permissions={"allow": []}) != blocked
    assert cc.settings_digest(tmp_path / "missing.json") is None
    s.write_text("[1, 2]")
    assert cc.settings_digest(s) == cc.digest_json(s)


def test_a_start_only_setting_is_no_reason_to_restart(tmp_path):
    s = tmp_path / "settings.json"
    base = {"model": "opus", "remoteControlAtStartup": False}

    def both(**change):
        s.write_text(json.dumps({**base, **change}))
        return cc.restart_digest(s), cc.start_only_digest(s)

    restart, start = both()
    # turning Remote Control on at start does nothing to a running session
    assert both(remoteControlAtStartup=True)[0] == restart
    assert both(remoteControlAtStartup=True)[1] != start
    # the length of the skill list is taken up at the next compaction, with no restart
    assert both(skillListingMaxDescChars=120)[0] == restart
    assert both(skillListingMaxDescChars=120)[1] != start
    # and a near miss: the budget of the same list is not known to be read again
    assert both(skillListingBudgetFraction=0.02)[0] != restart
    # a setting a session reads at start still counts, and leaves the start-only part alone
    assert both(model="sonnet") == (both(model="sonnet")[0], start) and both(model="sonnet")[0] != restart
    # the plain fingerprint keeps every key, as before
    s.write_text(json.dumps(base))
    plain = cc.settings_digest(s)
    s.write_text(json.dumps({**base, "remoteControlAtStartup": True}))
    assert cc.settings_digest(s) != plain
    assert cc.restart_digest(tmp_path / "missing.json") is None
    assert cc.start_only_digest(tmp_path / "missing.json") is None


def test_instruction_files_follow_at_imports(tmp_path):
    md = tmp_path / "CLAUDE.md"
    md.write_text("intro\n@RTK.md\n@tools.md\nnot @an import\n")
    assert [p.name for p in cc.instruction_files(md)] == ["CLAUDE.md", "RTK.md", "tools.md"]
    assert cc.instruction_files(tmp_path / "none.md") == [tmp_path / "none.md"]


def test_project_claude_mds_walk_up_and_skip_the_global_one(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "CLAUDE.md").write_text("top")
    (tmp_path / "a" / "b" / "CLAUDE.md").write_text("leaf")
    got = cc.project_claude_mds(tmp_path / "a" / "b", global_md=tmp_path / "CLAUDE.md")
    assert got == [tmp_path / "a" / "b" / "CLAUDE.md"]


@pytest.mark.usefixtures("ps_only")
def test_processes_and_running_version_carry_the_env(monkeypatch):
    seen = []

    def fake(argv, **k):
        seen.append(k.get("env"))
        out = ("  100     1 Thu Oct  9 12:00:00 2026 claude\n" if argv[0] == "/bin/ps"
               else "p100\nn/Users/x/.local/share/claude/versions/2.1.294\n")
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(subprocess, "run", fake)
    env = {"PATH": "/usr/bin:/bin"}
    assert 100 in cc.processes(env=env)
    assert cc.running_version(100, env=env) == "2.1.294"
    assert seen == [env, env]


def test_running_version_asks_the_kernel_and_starts_no_program(monkeypatch):
    started = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: started.append(argv) or
                        subprocess.CompletedProcess(argv, 0, "p9\nn/Users/x/.local/share/claude/versions/2.1.290\n", ""))
    binary = "/Users/x/.local/share/claude/versions/bundles/2.1.351@0a1b/claude.app/Contents/MacOS/claude"
    monkeypatch.setattr(cc.proclist, "path", {7: binary, 8: "/usr/bin/vim"}.get)
    assert cc.running_version(7) == "2.1.351"
    assert cc.running_version(8) is None
    assert started == []
    # a process the kernel does not name, such as one whose binary an update deleted, is still asked of lsof
    assert cc.running_version(9) == "2.1.290"
    assert len(started) == 1


@pytest.mark.usefixtures("ps_only")
def test_an_unread_ps_is_none_never_an_empty_table(monkeypatch):
    def slow(argv, **k):
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(subprocess, "run", slow)
    assert cc.processes_read() is None
    assert cc.processes() == {}

    def failed(argv, **k):
        return subprocess.CompletedProcess(argv, 1, "", "ps: cannot read")

    monkeypatch.setattr(subprocess, "run", failed)
    assert cc.processes_read() is None


@pytest.mark.usefixtures("ps_only")
def test_a_read_table_without_a_pid_is_a_table(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 0, "  100     1 Thu Oct  9 12:00:00 2026 claude\n", ""))
    got = cc.processes_read()
    assert got is not None and 100 in got and 200 not in got
    assert cc.processes() == got


def test_descendants_are_every_process_under_one():
    procs = {1: {"ppid": 0, "comm": "launchd"}, 10: {"ppid": 1, "comm": "claude"},
             11: {"ppid": 10, "comm": "node"}, 12: {"ppid": 11, "comm": "Google Chrome for Testing"},
             13: {"ppid": 12, "comm": "Google Chrome Helper"}, 20: {"ppid": 1, "comm": "Brave Browser"}}
    assert cc.descendants(10, procs) == {11, 12, 13}
    assert cc.descendants(13, procs) == set()
    looped = {5: {"ppid": 6, "comm": "a"}, 6: {"ppid": 5, "comm": "b"}}
    assert cc.descendants(5, looped) == {5, 6}          # a parent loop ends instead of hanging


def test_login_digest_follows_the_account_and_nothing_else(tmp_path):
    f = tmp_path / "claude.json"
    def write(**account):
        f.write_text(json.dumps({"mcpServers": {}, "oauthAccount": account}))
        return cc.login_digest(f)
    one = write(accountUuid="a-1", organizationUuid="o-1", profileFetchedAt="2026-01-01")
    same = write(accountUuid="a-1", organizationUuid="o-1", profileFetchedAt="2026-02-02", seatTier="x")
    other = write(accountUuid="a-2", organizationUuid="o-2")
    assert one and one == same and other != one
    f.write_text(json.dumps({"mcpServers": {}}))
    assert cc.login_digest(f) is None
    assert cc.login_digest(tmp_path / "missing.json") is None


def test_resume_dialog_dismissed_reads_the_key_and_an_unreadable_file_is_unknown(tmp_path):
    f = tmp_path / "claude.json"
    f.write_text(json.dumps({"mcpServers": {}, "resumeReturnDismissed": True}))
    assert cc.resume_dialog_dismissed(f) is True
    for value in (False, "true", 1, None):
        f.write_text(json.dumps({"resumeReturnDismissed": value}))
        assert cc.resume_dialog_dismissed(f) is False, value
    f.write_text(json.dumps({"mcpServers": {}}))
    assert cc.resume_dialog_dismissed(f) is False
    f.write_text("{not json")
    assert cc.resume_dialog_dismissed(f) is None
    f.write_text("[]")
    assert cc.resume_dialog_dismissed(f) is None
    assert cc.resume_dialog_dismissed(tmp_path / "missing.json") is None


def test_mcp_server_shapes_hold_fingerprints_and_a_package_never_the_arguments(tmp_path):
    p = tmp_path / "claude.json"
    token = "tok-" + "0123456789"
    p.write_text(json.dumps({"mcpServers": {
        "app": {"command": "python3", "args": ["-P", "-m", "app.server"], "env": {"API_TOKEN": token}},
        "web": {"command": "npx", "args": ["-y", "some-server", "--access-token", token]},
    }}))
    shapes = cc.mcp_server_shapes(p)
    assert set(shapes) == {"app", "web"}
    assert shapes["app"]["module"] == "app" and shapes["web"]["module"] is None
    assert shapes["app"]["digest"] != shapes["app"]["without_p"]
    assert shapes["web"]["digest"] == shapes["web"]["without_p"]
    assert token not in json.dumps(shapes)
    assert cc.mcp_server_shapes(tmp_path / "missing.json") is None


def test_an_mcp_change_counts_only_for_a_session_it_changes_something_for(tmp_path):
    p = tmp_path / "claude.json"
    spec = {"command": "python3", "args": ["-m", "app.server"], "env": {"PYTHONPATH": "/srv/app"}}
    p.write_text(json.dumps({"mcpServers": {"app": spec}}))
    then = cc.mcp_server_shapes(p)["app"]
    p.write_text(json.dumps({"mcpServers": {"app": {**spec, "args": ["-P", "-m", "app.server"]}}}))
    now = cc.mcp_server_shapes(p)["app"]
    shadowing, plain = tmp_path / "checkout", tmp_path / "elsewhere"
    (shadowing / "app").mkdir(parents=True)
    plain.mkdir()
    # -P only matters where the working folder holds the package the server imports
    assert "-P" in cc.mcp_change_affects(then, now, shadowing)
    assert cc.mcp_change_affects(then, now, plain) is None
    assert cc.mcp_change_affects(then, now, None) is None
    # a server the session never loaded changes nothing for it, and one removed since does
    assert cc.mcp_change_affects(None, now, shadowing) is None
    assert cc.mcp_change_affects(then, None, plain) == "a server it runs was removed"
    # any other change of a server it runs counts, wherever it works
    p.write_text(json.dumps({"mcpServers": {"app": {**spec, "command": "python3.14"}}}))
    other = cc.mcp_server_shapes(p)["app"]
    assert cc.mcp_change_affects(then, other, plain) == "a server it runs is defined differently"
    assert cc.mcp_change_affects(then, then, shadowing) is None


@pytest.mark.usefixtures("ps_only")
def test_resume_ids_reads_the_session_id_a_claude_was_resumed_with(monkeypatch):
    sid = "0d0e0f10-1111-4222-8333-444455556666"
    seen = []

    def fake(argv, **k):
        seen.append((argv, k.get("env")))
        out = (f"  100 claude --mcp-config /x.json --resume {sid} -n build --model m\n"
               "  101 claude -n fresh\n"
               "  102 claude --resume my-title -n titled\n"
               f"  103 claude --resume={sid}\n"
               f"  104 /bin/zsh -c echo --resume {sid}x\n")
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(subprocess, "run", fake)
    env = {"PATH": "/usr/bin:/bin"}
    got = cc.resume_ids([104, 100, 101, 102, 103, 100], env=env)
    # a fresh start, a resume by title and an id that is not a whole session id are left out
    assert got == {100: sid, 103: sid}
    assert seen == [(["/bin/ps", "-o", "pid=,args=", "-p", "100,101,102,103,104"], env)]
    assert cc.resume_ids([]) == {}


@pytest.mark.usefixtures("ps_only")
def test_resume_ids_tells_none_running_from_an_unread_ps(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(argv, 1, "", ""))
    assert cc.resume_ids([99990]) == {}            # none of them runs: an answer

    monkeypatch.setattr(subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(argv, 1, "", "ps: bad"))
    assert cc.resume_ids([99990]) is None          # ps complained: cannot tell

    def slow(argv, **k):
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(subprocess, "run", slow)
    assert cc.resume_ids([100]) is None
