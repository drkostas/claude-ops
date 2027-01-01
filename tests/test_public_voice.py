"""The public-voice hook: its configuration, what it refuses in a public repository (a Write, a
commit or tag message, a gh text, text a command writes into a file, what a commit would record),
and that a private repository, a personal one and a clean text go through.

Every term here is invented, and GitHub is never asked: visibility comes from VISIBILITY.
"""
import io
import json
import subprocess

import pytest

from claude_ops import cli
from claude_ops.hooks import commandline
from claude_ops.hooks import public_voice as pv

VISIBILITY = {"example-owner/thing": "PUBLIC", "example-owner/secret": "PRIVATE",
              "janedoe/janedoe.github.io": "PUBLIC"}


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    more = tmp_path / "more-terms.json"
    more.write_text(json.dumps({"terms": ["frobnitz"], "home": ["wibbleton"]}))
    data = {
        "terms": [r"\bzorblax\b", r"\bquuxcorp\b", r"not(a valid pattern"],
        "terms_except_personal": [r"\bjanedoe\b"],
        "personal_repositories": ["JaneDoe/janedoe.github.io"],
        "allow": [r"zorblax-public"],
        "term_files": [{"path": str(more), "key": "terms"},
                       {"path": str(more), "key": "home", "except_personal": True},
                       {"path": str(tmp_path / "missing.json"), "key": "terms"}],
        "visibility_cache": str(tmp_path / "cache" / "visibility.json"),
        "message": "Use invented examples.",
    }
    path = tmp_path / "public-voice.json"
    path.write_text(json.dumps(data))
    asked = []

    def visibility(slug):
        asked.append(slug)
        return VISIBILITY.get(slug)

    monkeypatch.setattr(pv, "repo_visibility", visibility)
    c = pv.load(str(path))
    c.asked = asked
    c.path = str(path)
    return c


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                          cwd=repo, check=True, capture_output=True, text=True)


def make_repo(tmp_path, name, slug):
    r = tmp_path / name
    r.mkdir()
    git(r, "init", "-q")
    git(r, "remote", "add", "origin", f"https://github.com/{slug}.git")
    (r / "a.txt").write_text("one\ntwo\nthree\n")
    git(r, "add", "a.txt")
    git(r, "commit", "-q", "-m", "first")
    return r


@pytest.fixture
def public(tmp_path):
    return make_repo(tmp_path, "public", "example-owner/thing")


@pytest.fixture
def private(tmp_path):
    return make_repo(tmp_path, "private", "example-owner/secret")


@pytest.fixture
def personal(tmp_path):
    return make_repo(tmp_path, "personal", "janedoe/janedoe.github.io")


def bash(command, cwd):
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


def write(path, content):
    return {"tool_name": "Write", "tool_input": {"file_path": str(path), "content": content}}


# --- the configuration ----------------------------------------------------------------------------

def test_terms_come_from_the_file_and_its_term_files(cfg):
    assert cfg.terms_for(personal=False) == [
        r"\bzorblax\b", r"\bquuxcorp\b", r"not(a valid pattern", "frobnitz", "wibbleton", r"\bjanedoe\b"]
    assert cfg.terms_for(personal=True) == [r"\bzorblax\b", r"\bquuxcorp\b", r"not(a valid pattern", "frobnitz"]
    assert cfg.is_personal("janedoe/JANEDOE.github.io") and not cfg.is_personal("example-owner/thing")


def test_a_missing_or_broken_file_is_no_terms(tmp_path):
    assert pv.load(str(tmp_path / "none.json")).terms_for(False) == []
    (tmp_path / "bad.json").write_text("{not json")
    assert pv.load(str(tmp_path / "bad.json")).terms_for(False) == []
    assert pv.load(str(tmp_path / "none.json")).visibility_cache.endswith("public-voice-visibility.json")


def test_offending_removes_allowed_text_ignores_case_and_skips_bad_patterns(cfg):
    terms = cfg.terms_for(False)
    assert pv.offending("see zorblax-public here", terms, cfg.allow) is None
    assert pv.offending("see ZorBlax here", terms, cfg.allow) == "ZorBlax"
    assert pv.offending("not(a valid pattern", terms, cfg.allow) is None
    assert pv.offending("", terms, cfg.allow) is None


def test_the_lists_are_printed_for_a_ci_secret(cfg, capsys):
    # one of its term files is missing, so what is printed is not the whole list and a script must not take it for that
    assert pv.main(["--config", cfg.path, "--terms"]) == 1
    said = capsys.readouterr()
    assert said.out.splitlines() == cfg.terms_for(False) and "Not complete" in said.err
    data = json.loads(open(cfg.path).read())
    open(cfg.path, "w").write(json.dumps({**data, "term_files": data["term_files"][:2]}))
    assert pv.main(["--config", cfg.path, "--terms"]) == 0
    assert capsys.readouterr().out.splitlines() == cfg.terms_for(False)
    assert pv.main(["--config", cfg.path, "--terms-for", "janedoe/janedoe.github.io"]) == 0
    assert capsys.readouterr().out.splitlines() == cfg.terms_for(True)
    assert pv.main(["--config", cfg.path, "--allow"]) == 0
    assert capsys.readouterr().out.splitlines() == ["zorblax-public"]


def test_the_config_comes_from_the_environment_or_the_default(monkeypatch, tmp_path):
    monkeypatch.setenv(pv.CONFIG_ENV, str(tmp_path / "x.json"))
    assert pv.config_path() == str(tmp_path / "x.json")
    assert pv.config_path(str(tmp_path / "y.json")) == str(tmp_path / "y.json")
    monkeypatch.delenv(pv.CONFIG_ENV)
    assert pv.config_path().endswith("/.config/claude-ops/public-voice.json")


# --- facts that are never shown -------------------------------------------------------------------

@pytest.fixture
def facts(cfg, tmp_path):
    """The same configuration with an invented birth date and an invented number that no refusal may repeat."""
    more = tmp_path / "facts.json"
    more.write_text(json.dumps({"facts": [r"\b77-1234-88\b"]}))
    data = json.loads(open(cfg.path).read())
    data["term_files"] = data["term_files"][:2] + [{"path": str(more), "key": "facts", "hidden": True}]
    open(cfg.path, "w").write(json.dumps({**data, "hidden_terms": [r"\b1990-01-31\b"]}))
    c = pv.load(cfg.path)
    c.path = cfg.path
    return c


def test_a_refusal_never_repeats_a_hidden_fact(facts, public, monkeypatch, capsys):
    fact = "1990-01-31"
    (public / "b.txt").write_text(f"fine\nborn zorblax {fact}\n")
    git(public, "add", "b.txt")
    calls = [bash("git commit -m ok", public), bash(f"git commit --allow-empty -m 'born {fact}'", public),
             bash(f"gh pr create -R example-owner/thing --body 'born {fact}'", public),
             bash(f"echo born {fact} > n.md", public), write(public / "n.md", f"born {fact}"),
             write(public / "n.md", "the number is 77-1234-88"),
             {"tool_name": "mcp__github__create_issue", "tool_input": {"owner": "example-owner", "repo": "thing", "body": fact}}]
    for call in calls:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call)))
        assert pv.main(["--config", facts.path]) == 2, call
        said = "".join(capsys.readouterr())
        assert "a private fact, which is not repeated here," in said and fact not in said and "77-1234" not in said
    assert "b.txt:2" in pv.check(calls[0], facts)                 # the place is named


def test_a_hidden_fact_in_a_file_name_is_not_shown_either(facts, public):
    (public / "notes").mkdir()
    (public / "notes" / "born-1990-01-31.md").write_text("plain\n")
    git(public, "add", "notes")
    said = pv.check(bash("git commit -m ok", public), facts)
    assert "the file name notes/born-[not shown].md" in said and "1990" not in said
    said = pv.check(write(public / "born-1990-01-31.md", "born 1990-01-31"), facts)
    assert said and "1990" not in said


def test_an_allowed_text_does_not_cover_a_hidden_fact(facts, public):
    facts.allow = [r"github\.com/jane/[A-Za-z0-9_.-]+"]
    said = pv.check(write(public / "n.md", "see github.com/jane/1990-01-31 here"), facts)
    assert said and "1990" not in said
    assert pv.check(write(public / "n.md", "see github.com/jane/zorblax-1990 here"), facts) is None


def test_a_push_does_not_repeat_a_hidden_fact(facts, tmp_path):
    repo = remote_repo(tmp_path, "pushed")
    (repo / "b.txt").write_text("born 1990-01-31\n")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-q", "-m", "x")
    said = pv.check(bash("git push", repo), facts)
    assert "b.txt:1" in said and "1990" not in said


def test_hidden_facts_hold_in_personal_repositories_and_are_never_printed(facts, personal, private, public, capsys):
    assert pv.check(write(personal / "n.md", "born 1990-01-31"), facts)
    assert pv.check(write(private / "n.md", "born 1990-01-31"), facts) is None
    for near in ("born 1991-01-31", "born 1990-01-30", "version 1990.01.31.2"):
        assert pv.check(write(public / "n.md", near), facts) is None
    for ask in (["--terms"], ["--terms-for", "janedoe/janedoe.github.io"], ["--allow"]):
        assert pv.main(["--config", facts.path, *ask]) == 0
        assert "1990" not in (said := capsys.readouterr().out) and "77-1234" not in said


# --- which repository is public ------------------------------------------------------------------

def test_visibility_is_cached_and_an_unknown_answer_is_not_public(cfg, public, monkeypatch):
    assert pv.slug_of(str(public)) == "example-owner/thing"
    assert pv.slug_of(str(public / "no" / "such" / "folder")) == "example-owner/thing"
    assert pv.is_public("example-owner/thing", cfg) and pv.is_public("example-owner/thing", cfg)
    assert cfg.asked == ["example-owner/thing"]
    assert not pv.is_public("example-owner/unknown", cfg)
    assert not pv.is_public("example-owner/unknown", cfg)
    assert cfg.asked.count("example-owner/unknown") == 2       # an unknown answer is not cached
    monkeypatch.setattr(pv, "TTL_S", -1)
    pv.is_public("example-owner/thing", cfg)
    assert cfg.asked.count("example-owner/thing") == 2         # an expired one is asked again
    assert not pv.is_public(None, cfg)


def test_clean_text_never_asks_github(cfg, public):
    assert pv.check(write(public / "n.md", "nothing private"), cfg) is None
    assert pv.check(bash("git commit -m 'plain words'", public), cfg) is None
    assert cfg.asked == []


# --- writes, messages and GitHub calls -----------------------------------------------------------

def test_writes_and_edits_into_a_public_repository(cfg, public, private, personal, tmp_path):
    assert pv.check(write(public / "n.md", "made for zorblax"), cfg) == "'zorblax' in n.md"
    assert pv.check(write(public / "n.md", "the frobnitz list"), cfg) == "'frobnitz' in n.md"
    assert pv.check(write(public / "n.md", "the zorblax-public name"), cfg) is None
    assert pv.check(write(private / "n.md", "made for zorblax"), cfg) is None
    assert pv.check(write(tmp_path / "loose.md", "made for zorblax"), cfg) is None
    assert pv.check(write(personal / "n.md", "janedoe from wibbleton"), cfg) is None
    assert pv.check(write(personal / "n.md", "janedoe and zorblax"), cfg) == "'zorblax' in n.md"
    edit = {"tool_name": "Edit", "tool_input": {"file_path": str(public / "a.txt"), "old_string": "x",
                                                "new_string": "quuxcorp"}}
    assert pv.check(edit, cfg) == "'quuxcorp' in a.txt"
    multi = {"tool_name": "MultiEdit", "tool_input": {"file_path": str(public / "a.txt"),
                                                      "edits": [{"new_string": "fine"}, {"new_string": "janedoe"}]}}
    assert pv.check(multi, cfg) == "'janedoe' in a.txt"


def test_commit_and_tag_messages(cfg, public, private, tmp_path):
    assert pv.check(bash("git commit -m 'about zorblax'", public), cfg) == "'zorblax' in the commit message"
    assert pv.check(bash("git commit -am 'about zorblax'", public), cfg) is not None
    assert pv.check(bash("git commit -m'about zorblax'", public), cfg) is not None
    assert pv.check(bash("git commit --message='about zorblax'", public), cfg) is not None
    assert pv.check(bash(f"cd {tmp_path} && git -C {public} tag -a v1 -m quuxcorp", tmp_path), cfg) == \
        "'quuxcorp' in the tag message"
    (public / "msg.txt").write_text("subject\n\nbody naming quuxcorp\n")
    assert pv.check(bash("git commit -F msg.txt", public), cfg) == "'quuxcorp' in the commit message"
    assert pv.check(bash("git commit --file=msg.txt", public), cfg) is not None
    assert pv.check(bash("git commit -aF msg.txt", public), cfg) is not None
    assert pv.check(bash("git commit -Szorblax -m ok", public), cfg) is None    # a signing key is not published
    assert pv.check(bash("git commit -m 'about zorblax'", private), cfg) is None
    assert pv.check(bash("git log --grep zorblax", public), cfg) is None


def test_gh_texts_follow_the_named_repository(cfg, public, private):
    assert pv.check(bash("gh pr create --title t --body 'for zorblax'", public), cfg) == \
        "'zorblax' in the gh pr text"
    assert pv.check(bash("gh pr create --title t --body 'for zorblax'", private), cfg) is None
    assert pv.check(bash("gh issue create -R example-owner/thing --title=zorblax", private), cfg) is not None
    assert pv.check(bash("gh release create v1 --repo=example-owner/secret -n zorblax", public), cfg) is None
    (private / "body.md").write_text("zorblax\n")
    assert pv.check(bash("gh pr create -R example-owner/thing --body-file body.md", private), cfg) is not None
    assert pv.check(bash("gh pr create -R example-owner/thing --body-file=body.md", private), cfg) is not None


def test_github_calls(cfg):
    call = {"tool_name": "mcp__github__create_issue",
            "tool_input": {"owner": "example-owner", "repo": "thing", "title": "t", "body": "zorblax"}}
    assert pv.check(call, cfg) == "'zorblax' in the GitHub call"
    call["tool_input"]["repo"] = "secret"
    assert pv.check(call, cfg) is None
    path_only = {"tool_name": "mcp__github__get_file_contents",
                 "tool_input": {"owner": "example-owner", "repo": "thing", "path": "zorblax.md"}}
    assert pv.check(path_only, cfg) is None


def test_text_a_command_writes_into_a_public_file(cfg, public, private):
    heredoc = "cat > README.md <<'EOF'\nIntro\nbuilt for quuxcorp\nEOF"
    assert pv.check(bash(heredoc, public), cfg) == "'quuxcorp' in the text written to README.md"
    assert pv.check(bash(heredoc, private), cfg) is None
    assert pv.check(bash("cat <<EOF > notes.md\nzorblax\nEOF\ngit status", public), cfg) is not None
    assert pv.check(bash("tee -a docs.md <<-EOF\n\tzorblax\n\tEOF", public), cfg) is not None
    assert pv.check(bash("echo zorblax > out.txt", public), cfg) is not None
    assert pv.check(bash("printf '%s\\n' quuxcorp >> out.txt", public), cfg) is not None
    assert pv.check(bash("echo zorblax > /dev/null", public), cfg) is None
    assert pv.check(bash("echo zorblax 2> err.txt", public), cfg) is None
    assert pv.check(bash(f"echo zorblax > {public}/x.txt", private), cfg) is not None
    assert pv.check(bash("cat > README.md <<'EOF'\nnothing private\nEOF", public), cfg) is None
    assert pv.check(bash("sed -i '' 's/Intro/Intro for zorblax/' README.md", public), cfg) == \
        "'zorblax' in the text written to README.md"
    assert pv.check(bash("perl -pi -e 's/Intro/quuxcorp/' README.md", public), cfg) is not None
    assert pv.check(bash("sed -i '' 's/Intro/Intro for zorblax/' README.md", private), cfg) is None


def test_a_message_file_edited_in_place_is_read_whole(cfg, public):
    # the commit message is the whole file after the edit, so the file is read, not the new text alone
    (public / "msg.txt").write_text("subject\n\nbody naming quuxcorp\n")
    assert pv.check(bash("sed -i '' 's/subject/better subject/' msg.txt && git commit -F msg.txt", public),
                    cfg) == "'quuxcorp' in the commit message"


def test_a_file_outside_every_repository_written_from_a_public_one(cfg, public, tmp_path):
    # a scratch file named through a variable the line assigned is judged where it goes, not as a
    # file under the public repository the command runs in
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    line = f"S={scratch} && cat > $S/run.mjs <<'EOF'\nconst who = 'zorblax';\nEOF"
    assert pv.check(bash(line, public), cfg) is None
    assert pv.check(bash(f"cd {public} && export S={scratch}; echo zorblax > \"$S/out.txt\"", tmp_path), cfg) is None
    assert pv.check(bash(f"S={scratch}; tee $S/t.txt <<EOF\nquuxcorp\nEOF", public), cfg) is None
    assert pv.check(write(scratch / "run.mjs", "const who = 'zorblax';"), cfg) is None
    # the same variable naming a folder inside the public repository is still refused
    assert pv.check(bash(f"S={public}/docs && cat > $S/n.md <<'EOF'\nzorblax\nEOF", tmp_path), cfg) == \
        "'zorblax' in the text written to n.md"
    # and a variable the line did not assign is still read as a path under the current folder
    assert pv.check(bash("cat > $UNSET_IN_THIS_TEST/n.md <<'EOF'\nzorblax\nEOF", public), cfg) is not None


# --- what a commit would record ------------------------------------------------------------------

def test_what_a_commit_records_in_a_public_repository(cfg, public):
    (public / "b.txt").write_text("fine\nmade for zorblax\n")
    git(public, "add", "b.txt")
    expected = "'zorblax' in b.txt:2, which this commit would record"
    assert pv.check(bash("git commit -m ok", public), cfg) == expected
    assert pv.check(bash(f"git -C {public} commit -m ok", public.parent), cfg) == expected
    git(public, "rm", "-q", "--cached", "b.txt")
    assert pv.check(bash("git commit -m ok", public), cfg) is None
    assert pv.check(bash("git add b.txt && git commit -m ok", public), cfg) == expected
    assert pv.check(bash("git add -A && git commit -m ok", public), cfg) == expected
    (public / "b.txt").unlink()
    (public / "a.txt").write_text("one\ntwo\nquuxcorp\n")
    assert pv.check(bash("git commit -am ok", public), cfg) == \
        "'quuxcorp' in a.txt:3, which this commit would record"
    assert pv.check(bash("timeout 60 git commit -am ok", public), cfg) is not None
    assert pv.check(bash("git commit --dry-run -am ok", public), cfg) is None


def test_a_file_name_is_recorded_too(cfg, public):
    (public / "zorblax-notes.md").write_text("plain\n")
    git(public, "add", "zorblax-notes.md")
    assert pv.check(bash("git commit -m ok", public), cfg) == \
        "'zorblax' in the file name zorblax-notes.md, which this commit would record"


def test_a_private_or_personal_repository_may_record_its_own_words(cfg, private, personal):
    (private / "b.txt").write_text("zorblax\n")
    git(private, "add", "b.txt")
    assert pv.check(bash("git commit -m ok", private), cfg) is None
    (personal / "b.txt").write_text("janedoe lives in wibbleton\n")
    git(personal, "add", "b.txt")
    assert pv.check(bash("git commit -m ok", personal), cfg) is None
    (personal / "c.txt").write_text("frobnitz\n")
    git(personal, "add", "c.txt")
    assert pv.check(bash("git commit -m ok", personal), cfg) == \
        "'frobnitz' in c.txt:1, which this commit would record"


def test_each_commit_is_checked_against_its_own_repository(cfg, public, private):
    (private / "b.txt").write_text("zorblax\n")
    git(private, "add", "b.txt")
    (public / "b.txt").write_text("clean\n")
    git(public, "add", "b.txt")
    line = f"git -C {private} commit -m ok && git -C {public} commit -m ok"
    assert pv.check(bash(line, public.parent), cfg) is None
    (public / "b.txt").write_text("quuxcorp\n")
    git(public, "add", "b.txt")
    assert pv.check(bash(line, public.parent), cfg) == "'quuxcorp' in b.txt:1, which this commit would record"


# --- the shared parser's additions ---------------------------------------------------------------

def test_parse_keeps_here_documents_and_write_targets():
    cmds = commandline.parse("cat > a.md <<'EOF'\nline one\nEOF\necho hi 2>&1 1>b.txt 2> err | tee -a c.md")
    assert cmds == [
        {"words": ["cat"], "writes": ["a.md"], "appends": [], "errors": [], "reads": [], "heredoc": "line one\n", "piped": False, "after": "\n", "frames": ()},
        {"words": ["echo", "hi"], "writes": ["b.txt"], "appends": [], "errors": ["1", "err"], "reads": [], "heredoc": None, "piped": False, "after": "|", "frames": ()},
        {"words": ["tee", "-a", "c.md"], "writes": [], "appends": [], "errors": [], "reads": [], "heredoc": None, "piped": True, "after": "", "frames": ()},
    ]
    assert commandline.simple_commands("cat > a.md <<'EOF'\nit's data\nEOF\ngit add a.md") == \
        [["cat"], ["git", "add", "a.md"]]


def test_writes_resolves_targets_from_the_folder_the_command_runs_in(tmp_path):
    (tmp_path / "sub").mkdir()
    got = commandline.writes(f"cd {tmp_path}/sub && cat <<EOF > x.md\nhello\nEOF\necho bye >> /dev/null", "/")
    assert got == [(str(tmp_path / "sub" / "x.md"), "hello\n")]
    assert commandline.writes("ls > list.txt", str(tmp_path)) == []
    # a target named through a variable the line assigned goes where the variable points
    got = commandline.writes(f"D={tmp_path}/sub && cat > $D/y.md <<EOF\nhi\nEOF", "/elsewhere")
    assert got == [(str(tmp_path / "sub" / "y.md"), "hi\n")]
    got = commandline.writes(f"export D={tmp_path}; echo hi | tee \"$D/t.txt\"; echo yo > ${{D}}/e.txt", "/")
    assert got == [(str(tmp_path / "t.txt"), "hi"), (str(tmp_path / "e.txt"), "yo")]



@pytest.mark.parametrize("command, texts, files", [
    ("sed -i 's/old/new/' a.md", ["new"], ["a.md"]),                       # GNU
    ("sed -i '' 's/old/new/g' a.md b.md", ["new"], ["a.md", "b.md"]),        # BSD, its extension a word
    ("sed -i .bak 's/a/b/' a.md", ["b"], ["a.md"]),
    ("sed -Ei.bak -e 's|a|b\\|c|' -e '/^## /s/x/y/;2,$s/p/q/I' a.md", ["b|c", "y", "q"], ["a.md"]),
    ("sed --in-place=.bak --expression='1s/a/\\$?/' a.md", ["$?"], ["a.md"]),
    ("sed -i '' -e '/x/d' -e 's/a/b\\nc/' a.md", ["b\nc"], ["a.md"]),
    ("sed -i '' 'y/abc/xyz/;s/a/b/w out.txt' a.md", ["b"], ["a.md"]),
    ("sed -i '' '1a\\\nadded' a.md", [], ["a.md"]),                         # not a substitution
    ("sed -i '' -f script.sed a.md", [], ["a.md"]),                          # a script from a file
    ("perl -i -pe 's/OLD/NEW/g' a.md", ["NEW"], ["a.md"]),
    ("perl -0pi -e 's{a}{b\\}c}gs; s/x/y/ if /z/' a.md b.md", ["b}c", "y"], ["a.md", "b.md"]),
    ("perl -0777 -pi.bak -e 'next unless /z/; s#q#r\\#s#' a.md", ["r#s"], ["a.md"]),
    ("perl -i -pe 's {a} [b]; s/(\\d+)/$1+1/e' a.md", ["b"], ["a.md"]),      # an evaluated one is left out
])
def test_in_place_reads_the_substitutions_of_sed_and_perl(command, texts, files):
    assert commandline.in_place(commandline.simple_commands(command)[0]) == (texts, files)


@pytest.mark.parametrize("command", [
    "sed 's/a/b/' a.md",                 # prints, edits nothing
    "sed -n 's/a/b/p' a.md",
    "sed -i 's/a/b/'",                   # no file
    "perl -pie 's/a/b/' a.md",           # -i takes "e" as its extension, so the code is a file name
    "perl -ni -e 's/a/b/; print' a.md",  # -n: what it writes is what the code prints
    "perl -pi script.pl a.md",
    "grep -i 's/a/b/' a.md",
])
def test_in_place_leaves_other_commands_out(command):
    assert commandline.in_place(commandline.simple_commands(command)[0]) is None


def test_writes_gives_each_file_an_edit_changes(tmp_path):
    got = commandline.writes(f"D={tmp_path} && sed -i '' 's/a/b/' $D/x.md; cd {tmp_path} && sed -i '/a/d' y.md", "/")
    assert got == [(str(tmp_path / "x.md"), "b"), (str(tmp_path / "y.md"), "")]
    assert commandline.writes(f"sed -i '' 's/a/b/' {tmp_path}/x.md", "/", edits=False) == []
    targets = list(commandline.write_targets("sudo sed -i 's/a/b/' $D/x.md", "/w"))
    assert targets == [("/w", "$D/x.md", "b")]

def test_commit_repos_and_commit_lines_for_one_repository(cfg, public, private):
    (public / "b.txt").write_text("p\n")
    git(public, "add", "b.txt")
    (private / "b.txt").write_text("q\n")
    git(private, "add", "b.txt")
    line = f"git -C {public} commit -m x; git -C {private} commit -m y; git -C {public} commit --dry-run"
    tops = commandline.commit_repos(line, "/")
    assert tops == sorted([str(public.resolve()), str(private.resolve())])
    assert commandline.commit_lines(line, "/", repo=str(private.resolve())) == [("b.txt", 1, "q")]
    assert len(commandline.commit_lines(line, "/")) == 2


# --- the hook as Claude Code runs it -------------------------------------------------------------

def test_main_refuses_with_the_configured_message_and_fails_open(cfg, public, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(write(public / "n.md", "zorblax"))))
    assert pv.main(["--config", cfg.path]) == 2
    err = capsys.readouterr().err
    assert "Blocked: 'zorblax' in n.md would go into a public repository" in err
    assert err.rstrip().endswith("Use invented examples.")
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert pv.main(["--config", cfg.path]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(write(public / "n.md", "zorblax"))))
    assert pv.main(["--config", str(public / "no-config.json")]) == 0


def test_the_cli_offers_the_hook(cfg, public, monkeypatch):
    commands = [h["command"] for e in cli.HOOKS["PreToolUse"] for h in e["hooks"]]
    assert "claude-ops hook public-voice" in commands and "claude-ops hook no-session-links" in commands
    monkeypatch.setenv(pv.CONFIG_ENV, cfg.path)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(write(public / "n.md", "quuxcorp"))))
    assert cli.main(["hook", "public-voice"]) == 2


# --- shapes found in review ----------------------------------------------------------------------

def remote_repo(tmp_path, name):
    """A repository whose origin is a bare folder (fetch) and whose push URL names the public slug.
    The hook only reads that URL; nothing is ever pushed to it."""
    bare = tmp_path / f"{name}.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    r = make_repo(tmp_path, name, "example-owner/thing")
    git(r, "remote", "set-url", "origin", str(bare))
    git(r, "push", "-q", "-u", "origin", "HEAD")
    git(r, "remote", "set-url", "--push", "origin", "https://github.com/example-owner/thing.git")
    return r


def test_messages_given_the_ways_claude_code_and_people_give_them(cfg, public, tmp_path):
    std = "git commit -m \"$(cat <<'EOF'\nAdd a thing\n\nmade for zorblax\nEOF\n)\""
    assert pv.check(bash(std, public), cfg) == "'zorblax' in the commit message"
    assert pv.check(bash("gh pr create --title t --body \"$(cat <<'EOF'\n- for zorblax\nEOF\n)\"", public), cfg) == \
        "'zorblax' in the gh pr text"
    assert pv.check(bash("git commit -F - <<'EOF'\nquuxcorp\nEOF", public), cfg) == "'quuxcorp' in the commit message"
    assert pv.check(bash("gh pr create --title t --body-file - <<'EOF'\nquuxcorp\nEOF", public), cfg) is not None
    msg = tmp_path / "m.txt"
    assert pv.check(bash(f"cat > {msg} <<'EOF'\nzorblax subject\nEOF\ngit commit -F {msg}", public), cfg) == \
        "'zorblax' in the commit message"
    (public / "msg.txt").write_text("about quuxcorp\n")
    assert pv.check(bash('git commit -m "$(cat msg.txt)"', public), cfg) == "'quuxcorp' in the commit message"
    assert pv.check(bash("git commit --allow-empty -m ok --trailer 'Refs: zorblax'", public), cfg) is not None
    assert pv.check(bash("git merge --no-ff -m 'merge zorblax' side", public), cfg) == "'zorblax' in the merge message"
    assert pv.check(bash("git notes add -m zorblax", public), cfg) == "'zorblax' in the notes message"
    assert pv.check(bash("git commit -m $'subject\\n\\nzorblax body'", public), cfg) is not None


def test_wrappers_and_comments(cfg, public):
    assert pv.check(bash("rtk proxy git commit -m zorblax", public), cfg) == "'zorblax' in the commit message"
    assert pv.check(bash("timeout 60 git commit -m zorblax", public), cfg) is not None
    assert pv.check(bash("timeout 30 gh pr create --body zorblax", public), cfg) is not None
    (public / "a.txt").write_text("one\ntwo\nzorblax\n")              # changed, not staged
    assert pv.check(bash("timeout 60 git commit -qm ok", public), cfg) is None
    assert pv.check(bash("echo hi > f.md  # zorblax comes later", public), cfg) is None
    assert pv.check(bash("git commit -qm ok  # don't forget\ngit status", public), cfg) is None


def test_a_commit_behind_rtk_bypass_is_read_in_the_folder_the_line_moved_to(cfg, public, private):
    # `rtk bypass` (named `rtk proxy` before rtk 1.1) runs the git after it unfiltered, so that commit
    # is read like any other, in the repository the leading cd names, not the session's folder
    assert pv.check(bash("rtk bypass git commit -m zorblax", public), cfg) == "'zorblax' in the commit message"
    assert pv.check(bash(f"cd {private} && git add a.txt && rtk bypass git commit -m zorblax", public), cfg) is None
    assert pv.check(bash(f"cd {public} && git add a.txt && rtk bypass git commit -m zorblax", private), cfg) == \
        "'zorblax' in the commit message"


def test_a_hidden_commit_is_read_in_the_folder_the_line_moved_to(cfg, public, private):
    assert pv.check(bash(f"cd {private} && bash -c 'git commit -m zorblax'", public), cfg) is None
    assert pv.check(bash(f"cd {public} && bash -c 'git commit -m zorblax'", private), cfg) == \
        "'zorblax' in the commit message"
    (public / "m.txt").write_text("zorblax\n")
    for line in ("bash -c 'git commit -F m.txt'", "git commit -F - < m.txt"):       # a file that the words do not show
        assert pv.check(bash(f"cd {public} && {line}", private), cfg) == "'zorblax' in the commit message"
    (public / "m.txt").unlink()
    (public / "a.txt").write_text("one\ntwo\nzorblax\n")
    (private / "a.txt").write_text("one\ntwo\nzorblax\n")
    assert pv.check(bash(f"cd {private} && sh -c 'git commit -qam ok'", public), cfg) is None
    assert pv.check(bash(f"cd {public} && sh -c 'git commit -qam ok'", private), cfg) == \
        "'zorblax' in a.txt:3, which this commit would record"


def test_a_cd_inside_a_shell_string_counts(cfg, public, private):
    # the string's own steps are read from the folder the outer cd left, so its cd decides
    assert pv.check(bash(f"cd {private} && bash -c 'cd {public} && git commit -m zorblax'", private), cfg) \
        is not None
    assert pv.check(bash(f"cd {public} && bash -c 'cd {private} && git commit -m zorblax'", public), cfg) is None
    assert pv.check(bash(f"cd {private} && sh -lc 'cd {public}; git commit -m zorblax'", private), cfg) is not None
    (public / "a.txt").write_text("one\ntwo\nzorblax\n")
    assert pv.check(bash(f"cd {private} && bash -c 'cd {public} && git commit -qam ok'", private), cfg) == \
        "'zorblax' in a.txt:3, which this commit would record"


def test_a_shell_string_that_cannot_be_read_is_read_in_both_folders(cfg, public, private):
    # an unclosed quote inside the string: the commit may run where the outer cd left the shell or
    # where the line started, so a term in a public one of the two is refused
    assert pv.check(bash(f"cd {private} && bash -c \"git commit -m 'zorblax\"", public), cfg) is not None
    assert pv.check(bash(f"cd {public} && bash -c \"git commit -m 'zorblax\"", private), cfg) is not None
    assert pv.check(bash(f"cd {private} && bash -c \"git commit -m 'zorblax\"", private), cfg) is None


def test_the_command_is_read_when_a_part_of_it_cannot_be(cfg, public):
    got = pv.check(bash('MSG="for zorblax"; git commit -m "$MSG"', public), cfg)
    assert got.startswith("'zorblax' in the command, which publishes to a public repository")
    assert pv.check(bash("bash -c 'git commit -m zorblax'", public), cfg) is not None
    assert pv.check(bash(f"git -C {public} commit -m 'plain words'", public.parent), cfg) is None


def test_a_temporary_path_in_the_command_is_not_published_but_its_text_is_checked(cfg, public, tmp_path):
    for command in ("git commit -m ok 2>/tmp/zorblax/commit.err", "git commit -m ok >/tmp/zorblax/out 2>&1",
                    "git commit -m ok 2>>/private/tmp/zorblax/a.err", "git commit -m ok </var/tmp/zorblax/in",
                    "git commit -m ok >$TMPDIR/zorblax/out.log", "git commit -m ok -F/tmp/zorblax/none.txt",
                    f"git commit -m ok 2>{tmp_path}/zorblax.err"):
        assert pv.check(bash(command, public), cfg) is None, command
    message = tmp_path / "zorblax-scratch" / "message.txt"
    message.parent.mkdir()
    message.write_text("plain words\n")
    assert pv.check(bash(f"git commit -F {message}", public), cfg) is None
    message.write_text("a message for zorblax\n")
    assert pv.check(bash(f"git commit -F {message}", public), cfg) == "'zorblax' in the commit message"
    assert pv.check(bash("gh pr comment 1 --body 'see /tmp/zorblax/x'", public), cfg) == "'zorblax' in the gh pr text"
    got = pv.check(bash("git commit -m ok 2>/home/someone/tmp/zorblax.err", public), cfg)
    assert got and got.startswith("'zorblax' in the command")       # only a temporary folder is left out


def test_the_email_git_is_configured_with_may_be_given_for_one_command(cfg, public):
    git(public, "config", "user.email", "jane.zorblax@example.org")
    for command in ("git -c user.email=jane.zorblax@example.org -c user.name=jane commit -m ok",
                    "git -c 'user.email=jane.zorblax@example.org' commit -m ok"):
        assert pv.check(bash(command, public), cfg) is None, command
    got = pv.check(bash("git -c user.email=other.zorblax@example.org commit -m ok", public), cfg)
    assert got and got.startswith("'zorblax' in the command")
    assert pv.check(bash("git commit -m 'mail jane.zorblax@example.org'", public), cfg) == \
        "'zorblax' in the commit message"


THROUGH_A_VARIABLE = (
    "R={}; gh issue create --title t --repo $R --body zorblax",
    "R={}\ngh issue create --title t --repo \"$R\" --body zorblax",
    "export R={} && gh pr comment 5 -R ${{R}} --body zorblax",
    "R={}; gh issue create --title t --repo=$R --body zorblax",
    "R={}; gh -R $R pr create --title t --body zorblax",
    "R={}; GH_REPO=$R gh issue create --title t --body zorblax",
    "R={}; gh repo edit $R --description zorblax",
    "R={}; gh api repos/$R/issues -f title=t -f body=zorblax",
    "gh issue create --title t --repo ${{NOBODY_SET_THIS:-{}}} --body zorblax",
)


@pytest.mark.parametrize("line", THROUGH_A_VARIABLE)
def test_a_repository_in_a_variable_of_the_line_is_read(line, cfg, public, private):
    # the folder is private for the public repository and public for the private one, so the name decides
    said = pv.check(bash(line.format("example-owner/thing"), private), cfg)
    assert said and "zorblax" in said and "cannot read" not in said
    assert pv.check(bash(line.format("example-owner/secret"), public), cfg) is None
    assert pv.check(bash(line.format("example-owner/thing").replace("zorblax", "a plain text"), private), cfg) is None


@pytest.mark.parametrize("line", (
    "gh issue create --title t --repo $NOBODY_SET_THIS --body zorblax",
    "gh issue create --title t --repo example-owner/$NOBODY_SET_THIS --body zorblax",
    "gh issue create --title t --repo $(cat name.txt) --body zorblax",
    "gh issue create --title t --repo `cat name.txt` --body zorblax",
    "gh issue create --title t --repo $1 --body zorblax",
    "gh repo edit $NOBODY_SET_THIS --description zorblax",
    "gh api repos/$NOBODY_SET_THIS/issues -f title=t -f body=zorblax",
    "gh api $NOBODY_SET_THIS/issues -f title=t -f body=zorblax",
))
def test_a_repository_nobody_can_read_counts_as_public(line, cfg, private, monkeypatch):
    monkeypatch.delenv("NOBODY_SET_THIS", raising=False)
    said = pv.check(bash(line, private), cfg)
    assert said and "zorblax" in said and "Write owner/repo out" in said
    assert pv.check(bash(line.replace("zorblax", "a plain text"), private), cfg) is None


def test_a_variable_that_is_not_the_repository_changes_nothing(cfg, public, private):
    assert pv.check(bash("N=5; gh api repos/example-owner/secret/issues/$N/comments -f body=zorblax", public), cfg) is None
    assert pv.check(bash("gh api repos/example-owner/secret/issues/$NOBODY_SET_THIS/comments -f body=zorblax", public), cfg) is None
    assert pv.check(bash("gh issue view 5 --repo $NOBODY_SET_THIS --json body -q .zorblax", public), cfg) is None


CHANGE = "mutation($b: String!) { addComment(input: {subjectId: \"I_1\", body: $b}) { clientMutationId } }"
GRAPHQL_CHANGES = (
    f"gh api graphql -f query='{CHANGE}' -f b=zorblax",
    f"gh api /graphql -F b=zorblax --raw-field query='{CHANGE}'",
    f"Q='{CHANGE}'; gh api graphql -f query=\"$Q\" -f b=zorblax",
    "gh api graphql -f query='mutation { addComment(input: {subjectId: \"I_1\", body: \"zorblax\"}) { clientMutationId } }'",
    "gh api graphql -f query='fragment F on Node { id } mutation M { updateIssue(input: {id: \"I_1\", title: \"zorblax\"}) { x } }'",
    "gh api graphql --input - <<'EOF'\n" + '{"query": "mutation($b: String!) { a(body: $b) { x } }", "variables": {"b": "zorblax"}}\nEOF',
    "gh api graphql --input - <<'EOF'\n" + '{"query": "mutation($i: I!) { a(input: $i) { x } }", "variables": {"i": {"title": "zorblax"}}}\nEOF',
    "gh api graphql -f query='mutation($input: I!) { a(input: $input) { x } }' -f 'input[body]=zorblax'",
    # a comma and a byte order mark are spaces to GraphQL
    "gh api graphql -f query=',mutation { a(body: \"zorblax\") { x } }'",
    "gh api graphql -f query='\ufeffmutation,{ a(body:,\"zorblax\") { x } }'",
    "B=zorblax; gh api graphql -f query=\"mutation { a(body: \\\"$B\\\") { x } }\"",
    "gh api graphql -f query='mutation { a(value: {text: \"\"\"a long zorblax\"\"\"}) { x } }'",
    # the text cannot be read from the line, so the whole line is looked at
    f"python3 -c 'print(\"zorblax\")' > t; B=$(python3 t); gh api graphql -f query='{CHANGE}' -f b=\"$B\"",
    f"cat > q.graphql <<'EOF'\n{CHANGE}\nEOF\ngh api graphql -F query=@q.graphql -f b=zorblax",
    f"cat > q.graphql <<'EOF'\n{CHANGE}\nEOF\ngh api graphql -f query=\"$(cat q.graphql)\" -f b=zorblax",
    # nobody can read what these ask for, so nobody can say that they only read
    "gh api graphql -f query=\"$NOBODY_SET_THIS\" -f b=zorblax",
    "gh api graphql -F query=@not-there.graphql -f b=zorblax",
)


@pytest.mark.parametrize("line", GRAPHQL_CHANGES)
def test_a_graphql_change_counts_as_public(line, cfg, private, monkeypatch):
    monkeypatch.delenv("NOBODY_SET_THIS", raising=False)
    said = pv.check(bash(line, private), cfg)
    assert said and "zorblax" in said and "a GraphQL change names no repository" in said
    assert pv.check(bash(line.replace("zorblax", "a plain text"), private), cfg) is None


@pytest.mark.parametrize("line", (
    # a change that shows no text of its own. The word stands in an id, in a name of a repository that is only
    # looked up, in a field nobody reads, in a comment, inside another text's name and elsewhere on the line
    "gh api graphql -f query='mutation($i: ID!) { closeIssue(input: {issueId: $i}) { x } }' -f i=zorblax",
    "gh api graphql -f query='mutation { closeIssue(input: {issueId: \"zorblax\"}) { x } }'",
    "gh api graphql -f query='mutation Zorblax { a(input: {id: \"I_1\"}) { x } } # body: \"zorblax\"'",
    "gh api graphql -f query='mutation { a(clientMutationId: \"body: zorblax\") { x } }'",
    "echo zorblax; ID=$(gh api repos/example-owner/zorblax/issues/5 --jq .node_id); "
    "gh api graphql -f query='mutation($p: ID!, $c: ID!) { addProjectV2ItemById(input: {projectId: $p, contentId: $c}) { x } }' "
    "-f p=PVT_1 -f c=\"$ID\"",
    "for n in zorblax other; do gh api graphql -f query=\"mutation { addSubIssue(input: {issueId: \\\"$P\\\", subIssueId: \\\"$n\\\"}) { x } }\"; done",
))
def test_a_graphql_change_without_a_shown_text_is_left_alone(line, cfg, public):
    assert pv.check(bash(line, public), cfg) is None


@pytest.mark.parametrize("line", (
    "gh api graphql -f query='query($q: String!) { search(query: $q, type: ISSUE, first: 1) { issueCount } }' -f q=zorblax",
    "gh api graphql -f query='{ repository(owner: \"example-owner\", name: \"zorblax\") { id } }'",
    # near misses: the word stands in a text, in a comment, in a name and in another field
    "gh api graphql -f query='{ search(query: \"a mutation (zorblax\", type: ISSUE, first: 1) { issueCount } }'",
    "gh api graphql -f query='# mutation {\n{ repository(owner: \"example-owner\", name: \"zorblax\") { mutationCount } }'",
    "gh api graphql -f query='query($q: String!) { search(query: $q) { x } }' -f q='mutation { zorblax }'",
    "gh api graphql --input - <<'EOF'\n" + '{"query": "query($q: String!) { x(q: $q) }", "variables": {"q": "mutation { zorblax }"}}\nEOF',
    "cat > q.graphql <<'EOF'\nquery($q: String!) { x(q: $q) }\nEOF\ngh api graphql -F query=@q.graphql -f q=zorblax",
    "cat > q.graphql <<'EOF'\nquery($q: String!) { x(q: $q) }\nEOF\ngh api graphql -f query=\"$(cat q.graphql)\" -f q=zorblax",
    "echo '{\"query\": \"{ x }\", \"variables\": {\"q\": \"zorblax\"}}' > /tmp/q.json; gh api graphql --input /tmp/q.json",
))
def test_a_graphql_read_is_left_alone(line, cfg, public):
    assert pv.check(bash(line, public), cfg) is None


def test_gh_api_fills_in_the_repository_of_its_folder(cfg, public, private):
    line = "gh api 'repos/{owner}/{repo}/issues' -f title=t -f body=zorblax"
    assert pv.check(bash(line, public), cfg) is not None
    assert pv.check(bash(line, private), cfg) is None
    assert pv.check(bash("GH_REPO=example-owner/thing " + line, private), cfg) is not None


def test_more_gh_forms(cfg, public, private):
    assert pv.check(bash("gh -R example-owner/thing pr create --title t --body zorblax", private), cfg) is not None
    assert pv.check(bash("gh pr -R example-owner/thing create --title t --body zorblax", private), cfg) is not None
    assert pv.check(bash("GH_REPO=example-owner/thing gh issue create --body zorblax", private), cfg) is not None
    assert pv.check(bash("gh api repos/example-owner/thing/issues -f title=t -f body=zorblax", private), cfg) == \
        "'zorblax' in the gh api call"
    assert pv.check(bash("gh api -X GET repos/example-owner/thing/issues -f q=zorblax", private), cfg) is None
    assert pv.check(bash("gh api repos/example-owner/secret/issues -f body=zorblax", public), cfg) is None
    assert pv.check(bash("gh api repos/example-owner/thing/issues --input - <<'EOF'\n"
                         '{"title": "t", "body": "zorblax"}\nEOF', private), cfg) == "'zorblax' in the gh api call"
    assert pv.check(bash("gh repo edit example-owner/thing --description 'zorblax tools'", private), cfg) == \
        "'zorblax' in the gh repo text"
    assert pv.check(bash("gh repo create example-owner/brand-new --public -d zorblax", private), cfg) is not None
    assert pv.check(bash("gh repo create example-owner/brand-new --private -d zorblax", private), cfg) is None
    assert pv.check(bash("gh pr merge 3 --merge --subject zorblax", public), cfg) is not None
    assert pv.check(bash("gh pr checkout 12 -b zorblax-fix", public), cfg) is None      # a local branch
    assert pv.check(bash("gh issue list -m zorblax", public), cfg) is None              # a read


def test_more_write_forms(cfg, public, tmp_path):
    assert pv.check(bash("echo zorblax | tee notes.md", public), cfg) == "'zorblax' in the text written to notes.md"
    assert pv.check(bash("cat <<'EOF' | tee -a notes.md\nquuxcorp\nEOF", public), cfg) is not None
    assert pv.check(bash("cat > notes.md <<'END-DOC'\nit's for zorblax\nEND-DOC", public), cfg) is not None
    assert pv.check(bash("psql <<'EOF' > out.txt\nselect 'zorblax';\nEOF", public), cfg) is None
    assert pv.check(bash("echo zorblax > .git/info/exclude", public), cfg) is None
    assert pv.check(write(public / ".git" / "hooks" / "pre-commit", "zorblax"), cfg) is None
    (public / ".gitignore").write_text(".env.local\nnode_modules/\n")
    assert pv.check(write(public / ".env.local", "TOKEN_FOR=zorblax"), cfg) is None
    assert pv.check(write(public / "node_modules" / "x" / "index.js", "zorblax"), cfg) is None
    new = tmp_path / "brand-new-folder"
    assert pv.check(bash(f"mkdir -p {new} && cd {new} && echo zorblax > notes.md", public), cfg) is None


def test_more_commit_forms(cfg, public):
    (public / ".gitignore").write_text("local.md\n")
    git(public, "add", ".gitignore")
    git(public, "commit", "-qm", "ignore")
    (public / "local.md").write_text("zorblax\n")
    assert pv.check(bash("git add local.md && git commit -qm ok", public), cfg) is None    # git refuses that add
    assert pv.check(bash("git add -f local.md && git commit -qm ok", public), cfg) == \
        "'zorblax' in local.md:1, which this commit would record"
    (public / "quuxcorp").mkdir()
    (public / "quuxcorp" / ".gitkeep").write_text("")
    assert pv.check(bash("git add quuxcorp/.gitkeep && git commit -qm ok", public), cfg) == \
        "'quuxcorp' in the file name quuxcorp/.gitkeep, which this commit would record"
    (public / "other.md").write_text("zorblax\n")
    git(public, "add", "other.md")
    (public / "a.txt").write_text("one\ntwo\nthree\nfour\n")
    assert pv.check(bash("git commit -qm ok a.txt", public), cfg) is None      # other.md is not committed
    assert pv.check(bash("git commit -qm ok -i a.txt", public), cfg) is not None


def test_a_push_reads_the_commits_no_remote_has(cfg, tmp_path):
    r = remote_repo(tmp_path, "pushed")
    git(r, "commit", "-q", "--allow-empty", "-m", "clean")
    assert pv.check(bash("git push", r), cfg) is None
    (r / "gen.md").write_text("generated for zorblax\n")      # as a script would, out of sight
    git(r, "add", "gen.md")
    git(r, "commit", "-qm", "generated")
    assert pv.check(bash("git push", r), cfg) == "'zorblax' in gen.md:1, which this push would publish"
    assert pv.check(bash("git push origin HEAD:main", r), cfg) is not None
    assert pv.check(bash("git push --dry-run", r), cfg) is None
    assert pv.check(bash("git push origin --delete old-branch", r), cfg) is None
    r2 = remote_repo(tmp_path, "pushed-message")
    git(r2, "commit", "-q", "--allow-empty", "-m", "about quuxcorp")
    assert pv.check(bash("git push", r2), cfg) == "'quuxcorp' in a commit message, which this push would publish"
    r3 = remote_repo(tmp_path, "pushed-private")
    git(r3, "remote", "set-url", "--push", "origin", "https://github.com/example-owner/secret.git")
    git(r3, "commit", "-q", "--allow-empty", "-m", "about quuxcorp")
    assert pv.check(bash("git push", r3), cfg) is None


def test_github_calls_that_only_read_and_a_branch_that_is_public(cfg):
    read = {"tool_name": "mcp__github__get_file_contents",
            "tool_input": {"owner": "example-owner", "repo": "thing", "ref": "feat/zorblax"}}
    assert pv.check(read, cfg) is None
    branch = {"tool_name": "mcp__github__create_branch",
              "tool_input": {"owner": "example-owner", "repo": "thing", "branch": "zorblax-notes"}}
    assert pv.check(branch, cfg) == "'zorblax' in the GitHub call"


def test_a_single_term_written_without_its_list(tmp_path):
    (tmp_path / "c.json").write_text(json.dumps({"terms": "zorblax", "allow": "zorblax-public"}))
    c = pv.load(str(tmp_path / "c.json"))
    assert c.terms == ["zorblax"] and c.allow == ["zorblax-public"]


@pytest.mark.parametrize("line", [
    "D={d}; gh pr create --title t --body-file $D/body.md",
    'D={d}; git commit -F "$D/body.md"',
    'D={d}; git commit -m "$(cat $D/body.md)"',
    "D={d}; gh api repos/example-owner/thing/issues/1/comments -F body=@$D/body.md",
])
def test_a_term_in_a_file_named_through_a_variable_of_the_line_is_refused(tmp_path, cfg, public, line):
    (tmp_path / "body.md").write_text("made for zorblax\n")
    assert pv.check(bash(line.format(d=tmp_path), public), cfg) is not None
    (tmp_path / "body.md").write_text("made for everybody\n")
    assert pv.check(bash(line.format(d=tmp_path), public), cfg) is None


def test_a_term_in_a_file_the_command_names_says_the_file_is_read_before_the_command_runs(cfg, public, monkeypatch,
                                                                                          capsys):
    (public / "body.md").write_text("built for quuxcorp\n")
    (public / "msg.txt").write_text("subject\n\nbody naming quuxcorp\n")
    for command, where in (("gh pr create --title t --body-file body.md", "the gh pr text"),
                           ("gh api repos/example-owner/thing/issues/3/comments -F body=@body.md", "the gh api call"),
                           ("git commit -F msg.txt", "the commit message")):
        why, note = pv.review(bash(command, public), cfg)
        assert why == f"'quuxcorp' in {where}", command
        assert note.startswith("That text was read from ") and "in a call of its own" in note, command
    _, note = pv.review(bash("sed -i '' 's/subject/better subject/' msg.txt && git commit -F msg.txt", public), cfg)
    assert note.startswith("This command also writes msg.txt, but the check reads msg.txt as it is now")
    # text in the command, or a file the line writes whole before the call, carries no note
    assert pv.review(bash("gh pr create --title t --body 'for zorblax'", public), cfg) == \
        ("'zorblax' in the gh pr text", "")
    assert pv.review(bash("cat > body.md <<'EOF'\nfor zorblax\nEOF\ngh pr create --title t --body-file body.md",
                          public), cfg) == ("'zorblax' in the gh pr text", "")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("gh pr create --title t --body-file body.md",
                                                                   public))))
    assert pv.main(["--config", cfg.path]) == 2
    err = capsys.readouterr().err
    assert ("Rewrite it for a reader outside the private projects. That text was read from body.md as it is now, "
            "before the command runs. Change body.md in a call of its own, then send the command again. "
            "Use invented examples.") in err


# --- a path that only names a file the command sends is not text that is sent ------------------------

API = "gh api repos/example-owner/thing/issues/1/comments"
ISSUE = "gh issue comment 1 -R example-owner/thing"


@pytest.fixture
def sent(tmp_path):
    """A folder named for a private word that holds a clean file, and a plain folder whose file holds it."""
    named = tmp_path / "scratch-zorblax"
    named.mkdir()
    (named / "clean.md").write_text("A plain reply.\n")
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "with-term.md").write_text("ask zorblax\n")
    return named, plain


def refused(cfg, command, cwd):
    return pv.check({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}, cfg)


@pytest.mark.parametrize("template", [
    API + " -F body=@{named}/clean.md",
    ISSUE + " --body-file {named}/clean.md",
    ISSUE + " --body-file={named}/clean.md",
    "gh release create v1 -R example-owner/thing --notes-file {named}/clean.md",
    API + " --input {named}/clean.md",
])
def test_a_word_only_in_the_path_of_a_sent_file_is_not_refused(cfg, sent, tmp_path, template):
    named, _plain = sent
    assert refused(cfg, template.format(named=named), tmp_path) is None


@pytest.mark.parametrize("template", [
    API + " -F body=@{plain}/with-term.md",
    ISSUE + " --body-file {plain}/with-term.md",
    "gh release create v1 -R example-owner/thing --notes-file {plain}/with-term.md",
    API + " --input {plain}/with-term.md",
])
def test_a_word_inside_any_file_the_command_sends_is_refused(cfg, sent, tmp_path, template):
    _named, plain = sent
    assert refused(cfg, template.format(plain=plain), tmp_path) is not None


@pytest.mark.parametrize("template", [
    API + " -f body={named}/clean.md",
    API + " -f body=@{named}/clean.md",
    API + " -f body=zorblax",
    API + " -F body=zorblax",
    API + " -F body=@{named}/clean.md -f note={named}/clean.md",
])
def test_a_word_typed_as_text_is_still_refused(cfg, sent, tmp_path, template):
    named, _plain = sent
    assert refused(cfg, template.format(named=named), tmp_path) is not None


def test_the_one_reading_of_what_a_command_sends_lives_in_commandline():
    assert pv.published_from is commandline.published_from
    names = commandline.sent_file_words(f"{API} -F body=@/x/y.md -f note=/x/y.md", "/")
    assert [bool(n.search(f"{API} -F body=@/x/y.md -f note=/x/y.md")) for n in names] == [True]
    assert commandline.without_sent_files(f"{API} -F body=@/x/y.md -f note=/x/y.md", "/").endswith("note=/x/y.md")


def test_the_placeholders_of_gh_api_are_the_folder(cfg, public, private):
    for shape in ("{owner}/{repo}", ":owner/:repo"):
        call = f"gh api 'repos/{shape}/issues' -f body='about zorblax'"
        for folder, refused in ((public, True), (private, False)):
            got = pv.check({"tool_name": "Bash", "tool_input": {"command": call}, "cwd": str(folder)}, cfg)
            assert bool(got) is refused, (shape, folder)
