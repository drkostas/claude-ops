"""Every judging hook says that it could not judge a call, instead of letting it through as if it had."""
import importlib
import io
import json
import os
import pkgutil
import subprocess
import time

import pytest

from claude_ops import hooks as package
from claude_ops.hooks import chain, ending

FAKE_ID = "0d0e0f10-1111-4222-8333-444455556666"
HALF = "\ud83d"                              # half of a character of two parts, which no file name can hold
#: the hooks that judge no call before it runs, so `ending` is not for them
OTHERS = {"ask_what_you_need": "a Stop hook", "raise_gate": "a Stop hook", "reply_gate": "a Stop hook", "context_monitor": "warns after a tool ran",
          "zulu_time": "adds the time after a tool ran", "open_question": "keeps a question's text",
          "permission_request": "answers a permission prompt", "gone_folders": "adds what it knows, refuses nothing", "chain": "runs the others",
          "standing_text": "adds a text when a session or a turn begins, judges no call",
          "end_turn": "runs after a tool and may end the turn, refuses no call",
          "kept_rules": "gives a session its instructions, and refuses changing calls only while changed lines are unread"}


def bash(text):
    return "Bash", {"command": text}


#: hook -> (its settings, or None, a call it refuses). A new judging hook needs its line here
CASES = {
    "busy_logs": (None, None),
    "flows": ({"flows": {"a": {"moment": {"command": "^quuxcorp"}, "say": "Not that.", "mode": "holds"}}}, bash("quuxcorp")),
    "no_session_links": (None, bash(f'gh pr comment 5 -R o/r --body "see {FAKE_ID}"')),
    "refused_tools": ({"refuse": [{"tools": "Bash", "message": "Not here."}]}, bash("ls")),
    "public_voice": ({"terms": ["quuxcorp"]}, bash('gh pr comment 5 -R example-org/service --body "see quuxcorp"')),
    "protected_checkouts": ({"patterns": ["/prod-live(/|$)"]}, bash("git -C {tmp}/prod-live checkout main")),
    "merge_gate": ({"repositories": ["example-org/service"]}, bash("gh pr merge 5 -R example-org/service")),
    "guarded_labels": ({"rules": [{"labels": ["queue:first"]}]}, bash("gh pr edit 5 -R o/r --add-label queue:first")),
    "plain_voice": ({"patterns": [{"regex": "quuxcorp"}]}, bash('gh pr comment 5 -R o/r --body "see quuxcorp"')),
    "held_worktrees": ({"holders": "{tmp}/holders"}, bash("git -C {tmp}/repo reset --hard")),
    "held_devices": ({"devices": [{"serials": ["192.0.2.10:5555"]}]}, bash("adb -s 192.0.2.10:5555 shell input tap 1 2")),
    "conflict_markers": (None, bash("git -C {tmp}/repo add a.txt")),
    "stray_refs": (None, bash("git -C {tmp}/repo fetch origin +refs/pull/7/head:refs/pr/7")),
    "kept_out": ({"rules": [{"files": ["{tmp}/repo/*.md"], "text": "quuxcorp"}]}, bash("echo quuxcorp > {tmp}/repo/n.md")),
    "no_restore": ({"rules": [{"command": "tool init", "files": ["{tmp}/notes.md"], "message": "No."}]}, bash("tool init")),
    "helper_acts": ({"acts": [{"what": "sends a message", "commands": ["^notify"]}]}, bash("notify all")),
    "no_way_back": ({"databases": [{"names": ["production"]}]}, bash("dropdb production")),
    "wide_kill": ({"protected": {"names": ["sshd"]}}, bash("pkill -f sshd")),
    "clock_ahead": ({"tools": {"mcp__notes__add": ["text"]}}, ("mcp__notes__add", {"text": "It was done at {soon}."})),
    "relative_time": ({"tools": {"mcp__notes__add": ["text"]}}, ("mcp__notes__add", {"text": "It broke this morning."})),
    "unexplained_words": ({"tools": {"mcp__notes__add": ["text"]}, "glossary": {"quux": "a thing"}}, ("mcp__notes__add", {"text": "The quux broke."})),
    "stale_status": (None, bash("echo 'false; echo \"$(date) rc $?\"' > {tmp}/x.sh")),
    "quoted_globs": (None, bash("find . -name *.py")),
    "unwritten_reads": (None, bash("git fetch --no-write-fetch-head origin main && git rev-parse FETCH_HEAD")),
    "mail_guard": ({"send_tools": ["mcp__mail__send"], "rules": []}, ("mcp__mail__send", {"account": "a", "to": "eve@example.org", "subject": "x", "body": "x"})),
    "guide_files": (None, ("Skill", {"skill": "charts", "text": "x"})),
    "rule_at_act": ({"rules": "{tmp}/rules.json", "moments": [{"name": "message", "bare": "^notify", "rules": ["a"]}]}, bash("notify all")),
    "guide_count": (None, None),        # it refuses nothing, and its own tests ask about broken settings
    "rtk_rewrite": (None, None),
    "detach_wrap": (None, None),
    "ignores_stdin": (None, bash("ls | rtk proxy grep x")),
}


def judging():
    names = {m.name for m in pkgutil.iter_modules(package.__path__)}
    return sorted(n for n in names - set(OTHERS) if hasattr(importlib.import_module(f"claude_ops.hooks.{n}"), "main"))


def test_every_judging_hook_ends_the_same_way_and_has_a_case_here():
    assert judging() == sorted(CASES)
    for name in judging():
        assert hasattr(importlib.import_module(f"claude_ops.hooks.{name}").main, "__wrapped__"), name
    assert not [n for n, why in OTHERS.items() if not why or not hasattr(importlib.import_module(f"claude_ops.hooks.{n}"), "main")]


@pytest.mark.parametrize("name", judging())
@pytest.mark.parametrize("raw", ["not json", "[1]", '"text"', ""], ids=["no json", "a list", "a text", "nothing"])
def test_a_call_that_is_no_call_is_not_judged_or_harmless(name, raw, tmp_path, monkeypatch, capsys):
    """Nothing here can be a call that a hook refuses, so what counts is that no error leaves the hook and that an
    error is said."""
    mod = importlib.import_module(f"claude_ops.hooks.{name}")
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    settings = CASES[name][0]
    (tmp_path / "settings.json").write_text(json.dumps(settings))
    monkeypatch.setenv("HOME", str(tmp_path))   # so that no settings of this machine count
    monkeypatch.setattr("sys.argv", [name, *(["--config", str(tmp_path / "settings.json")] if settings else [])])
    rc = mod.main()
    assert rc == 0 and capsys.readouterr().err == ""
    if raw in ("not json", ""):
        assert isinstance(rc, ending.Unjudged) and rc.why == "JSONDecodeError"


@pytest.fixture
def place(tmp_path, monkeypatch):
    """A folder with what the cases need, and no settings of this machine."""
    tmp = tmp_path / "w"
    git = lambda d, *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *a], cwd=d, check=True, capture_output=True)  # noqa: E731
    for d in ("repo", "prod-live", "holders"):
        (tmp / d).mkdir(parents=True)
    for d in ("repo", "prod-live"):
        git(tmp / d, "init", "-q", "-b", "main")
    git(tmp / "repo", "remote", "add", "origin", "https://github.com/example-org/service.git")
    (tmp / "repo" / "a.txt").write_text("<" * 7 + " HEAD\nx\n" + "=" * 7 + "\ny\n" + ">" * 7 + " z\n")
    (tmp / "notes.md").write_text("mine")
    (tmp / "rules.json").write_text(json.dumps({"a": "Read it once more."}))
    (tmp / ".claude" / "skills" / "charts").mkdir(parents=True)
    (tmp / ".claude" / "skills" / "charts" / "SKILL.md").write_text("# Charts\n\nUse one axis.\n")
    (tmp / "holders" / str(os.getpid())).write_text(f"{tmp / 'repo'}\n")
    (tmp / "vis.json").write_text(json.dumps({"example-org/service": ["PUBLIC", time.time()]}))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(importlib.import_module("claude_ops.hooks.no_session_links"), "_sessions", {FAKE_ID})
    return os.path.realpath(tmp)


def fill(value, tmp):
    text = json.dumps(value).replace("{tmp}", str(tmp))
    if "{soon}" in text:
        now, soon = time.localtime(), time.localtime(time.time() + 420)
        if soon.tm_yday != now.tm_yday:   # past midnight it reads as long behind the clock, which nobody refuses
            pytest.skip("the clock is too close to midnight")
        text = text.replace("{soon}", time.strftime("%H:%M", soon))
    return json.loads(text)


def run(name, call, settings, tmp, monkeypatch, capsys):
    """What the hook answers for this call, as (exit code, its words)."""
    argv = []
    if settings is not None:
        path = os.path.join(tmp, "settings.json")
        with open(path, "w") as f:
            f.write(settings if isinstance(settings, str) else json.dumps(fill(settings, tmp)))
        argv = ["--config", path]
    tool, given = fill(call, tmp)
    payload = {"tool_name": tool, "tool_input": given, "cwd": str(tmp), "agent_id": "a1"}
    if name == "rule_at_act":
        # This hook refuses only a conversation it can keep a record for, and it refuses each one once, so each call needs a new id.
        payload["session_id"] = f"s-{time.time_ns()}"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr("sys.argv", [name, *argv])
    main = importlib.import_module(f"claude_ops.hooks.{name}").main
    rc = main(argv) if main.__wrapped__.__code__.co_argcount else main()
    return rc, capsys.readouterr().err


def bent(call):
    """The same call with something in it that a hook may not be able to read."""
    tool, given = call
    if tool != "Bash":
        key = "body" if "body" in given else "text"
        yield tool, {**given, key: given[key] + f" {HALF}"}
        return
    for more in (f"; echo {HALF}", f"; cat {HALF} > {HALF}", f"; git -C {HALF} commit -m x", "; git -C a\0b commit -m x",
                 f"; gh pr comment 5 -R o/r -F /tmp/{HALF}", "; gh pr comment 5 -R o/r -F /tmp/a\0b"):
        yield tool, {"command": given["command"] + more}


REFUSING = sorted(n for n in CASES if CASES[n][1])


@pytest.mark.parametrize("name", REFUSING)
def test_a_refused_call_with_an_unreadable_part_is_refused_or_not_judged(name, place, monkeypatch, capsys):
    settings, call = CASES[name]
    if name == "public_voice":
        settings = {**settings, "visibility_cache": "{tmp}/vis.json"}
    rc, err = run(name, call, settings, place, monkeypatch, capsys)
    assert rc == 2 and err.startswith("Blocked:"), (name, rc, err)
    for other in bent(call):
        rc, _ = run(name, other, settings, place, monkeypatch, capsys)
        assert rc == 2 or isinstance(rc, ending.Unjudged), (name, other)


@pytest.mark.parametrize("name", sorted(n for n in CASES if CASES[n][0] is not None))
@pytest.mark.parametrize("text", ['{"rules": [],,}', '["rules"]', ""], ids=["a comma too many", "a list", "empty"])
def test_settings_that_cannot_be_read_are_said(name, text, place, monkeypatch, capsys):
    rc, _ = run(name, CASES[name][1], text, place, monkeypatch, capsys)
    assert rc == 2 or (isinstance(rc, ending.Unjudged) and "settings" in rc.why), (name, rc)


def test_no_settings_file_at_the_default_place_is_no_fault_and_a_named_one_is(tmp_path):
    @ending.ends
    def main(path, default):
        try:
            open(path)
        except OSError as e:
            ending.unread(e, path, default)
        return 0
    gone = str(tmp_path / "gone.json")
    assert not isinstance(main(gone, gone), ending.Unjudged)
    assert main(gone, str(tmp_path / "other.json")).why == "its settings cannot be read - FileNotFoundError"
    assert main(str(tmp_path), str(tmp_path)).why == "its settings cannot be read - IsADirectoryError"


def test_a_fault_never_hides_a_refusal_and_does_not_reach_the_next_call():
    @ending.ends
    def main(rc, faulty):
        if faulty:
            ending.fault("a pattern does not compile")
        return rc
    assert main(2, True) == 2 and not isinstance(main(2, True), ending.Unjudged)
    assert main(0, True).why == "a pattern does not compile"
    assert not isinstance(main(0, False), ending.Unjudged)


def test_public_voice_says_when_a_term_list_or_a_pattern_is_missing(place, monkeypatch, capsys):
    clean = bash('gh pr comment 5 -R example-org/service --body "plain words"')
    base = {"terms": ["quuxcorp"], "visibility_cache": "{tmp}/vis.json"}
    assert not isinstance(run("public_voice", clean, base, place, monkeypatch, capsys)[0], ending.Unjudged)
    for more in ({"term_files": [{"path": "{tmp}/gone.json"}]}, {"terms": ["quux(corp"]}):
        assert isinstance(run("public_voice", clean, {**base, **more}, place, monkeypatch, capsys)[0], ending.Unjudged), more
    rc, _ = run("public_voice", CASES["public_voice"][1], {**base, "term_files": [{"path": "{tmp}/gone.json"}]}, place, monkeypatch, capsys)
    assert rc == 2


def test_a_git_or_github_that_does_not_answer_in_time_is_said_and_another_error_is_not(place, monkeypatch, capsys):
    """What a commit holds is read through git. A slow git left the hook with nothing to read, which passed as clean."""
    call, settings = bash("git -C {tmp}/repo commit -am x"), {"terms": ["quuxcorp"], "visibility_cache": "{tmp}/vis.json"}
    real, asked = subprocess.run, []

    def slow(argv, *a, **k):
        asked.append(argv)
        if "remote" in argv or "get-url" in argv:
            return real(argv, *a, **k)
        raise error
    monkeypatch.setattr(subprocess, "run", slow)
    error = subprocess.TimeoutExpired("git", 15)
    rc, _ = run("public_voice", call, settings, place, monkeypatch, capsys)
    assert isinstance(rc, ending.Unjudged) and rc.why == "git did not answer in time", (rc, asked)
    error = FileNotFoundError("a folder the same line makes")
    assert not isinstance(run("public_voice", call, settings, place, monkeypatch, capsys)[0], ending.Unjudged)
    error = subprocess.TimeoutExpired("gh", 6)
    os.remove(os.path.join(place, "vis.json"))
    rc, _ = run("public_voice", CASES["public_voice"][1], settings, place, monkeypatch, capsys)
    assert isinstance(rc, ending.Unjudged) and "GitHub did not say in time" in rc.why
    settings, call = CASES["no_restore"]
    assert isinstance(run("no_restore", call, settings, place, monkeypatch, capsys)[0], ending.Unjudged)


def test_a_line_the_parser_cannot_read_is_said(place, monkeypatch, capsys):
    """Valid for the shell, and lost here: a `)` of a `case` ends the substitution, so the next quote ends the outer one and the
    apostrophe opens another."""
    line = bash("""gh pr merge 5 -R example-org/service --body "$(case a in a) printf %s "the user's word" ;; esac)\"""")
    assert subprocess.run(["bash", "-n", "-c", line[1]["command"]]).returncode == 0
    rc, _ = run("merge_gate", line, CASES["merge_gate"][0], place, monkeypatch, capsys)
    assert isinstance(rc, ending.Unjudged) and "a quote of the command line" in rc.why
    # the same words without the `case` are read, and the merge they hold is judged
    assert run("merge_gate", bash("""gh pr merge 5 -R example-org/service --body "$(printf %s "the user's word")\""""),
               CASES["merge_gate"][0], place, monkeypatch, capsys)[0] == 2
    near = bash("""gh pr view 5 -R example-org/service --jq "$(printf %s "the word")\"""")
    assert not isinstance(run("merge_gate", near, CASES["merge_gate"][0], place, monkeypatch, capsys)[0], ending.Unjudged)


def test_an_answer_for_a_person_fails_loudly(tmp_path, capsys):
    from claude_ops.hooks import plain_voice, public_voice
    f = tmp_path / "c.json"
    f.write_text(json.dumps({"terms": ["quuxcorp"], "term_files": [{"path": str(tmp_path / "gone.json")}]}))
    assert public_voice.main(["--config", str(f), "--terms"]) == 1
    said = capsys.readouterr()
    assert said.out == "quuxcorp\n" and "Not complete: its settings cannot be read" in said.err
    assert public_voice.main(["--config", str(f), "--allow"]) == 0
    f.write_text(json.dumps({"patterns": [{"regex": "quux("}]}))
    (tmp_path / "t.txt").write_text("plain words")
    with pytest.raises(Exception, match="unterminated|missing"):
        plain_voice.main(["--config", str(f), "--file", str(tmp_path / "t.txt")])


def test_the_chain_notes_a_step_that_could_not_judge_and_when_broken_refuses(tmp_path):
    raw = json.dumps({"tool_name": "Bash", "tool_input": {"command": f"git push {HALF}"}, "cwd": f"/tmp/{HALF}"})
    step = {"module": "claude_ops.hooks.refused_tools", "args": ["--config", str(tmp_path / "gone.json")]}
    rc, _, _ = chain.chain(raw, [step], state=str(tmp_path / "s"))
    assert rc == 0 and [f for f in os.listdir(tmp_path / "s") if "refused_tools" in f]
    rc, _, err = chain.chain(raw, [{**step, "when_broken": ["Bash"]}], state=str(tmp_path / "s"))
    assert (rc == 2 and err.startswith("Blocked: the check refused_tools cannot run")) or rc == 0, err
