"""Reading a command line: here-document bodies are data, not shell words."""
import os
import shutil
import subprocess

import pytest

from claude_ops.hooks import commandline


def test_a_heredoc_body_is_blanked_and_every_position_kept():
    line = "git commit -q -F - <<'EOF'\nTurn off the open Wi-Fi hotspot, and don't open the port\nEOF\nopen -a Safari"
    got = commandline.without_heredoc_bodies(line)
    assert len(got) == len(line)
    assert "open Wi-Fi" not in got and "don't" not in got
    assert got.index("open -a Safari") == line.index("open -a Safari")
    assert got.startswith("git commit -q -F - <<'EOF'\n") and "\nEOF\n" in got


def test_every_kind_of_heredoc_and_the_newlines_stay():
    for line in ('cat > notes.md <<EOF\nopen the door\nEOF\n',
                 'python3 - <<"PY" | tail -3\nprint("open x")\nPY\n',
                 'cat <<-END\n\topen y\n\tEND\n'):
        got = commandline.without_heredoc_bodies(line)
        assert len(got) == len(line) and got.count("\n") == line.count("\n")
        assert "open" not in got.split("\n", 1)[1], (line, got)
    assert "| tail -3" in commandline.without_heredoc_bodies('python3 - <<"PY" | tail -3\nx\nPY\n')


def test_a_line_with_no_heredoc_is_unchanged():
    for line in ("open -a Safari", "echo 'a << b'", "git log --oneline -3 && open https://example.org", ""):
        assert commandline.without_heredoc_bodies(line) == line


def test_written_paths_names_every_file_the_line_writes_or_edits(tmp_path):
    def got(line):
        return {os.path.relpath(p, tmp_path) for p in commandline.written_paths(line, str(tmp_path))}
    assert got("python3 fix.py > a.md && gh pr create --body-file a.md") == {"a.md"}
    assert got("echo x | tee -a b.md c.md") == {"b.md", "c.md"}
    assert got("sed -i '' 's/one/two/' d.md") == {"d.md"}
    assert got("perl -pi -e 's/one/two/' e.md") == {"e.md"}
    assert got("cat <<'EOF' > f.md\nx\nEOF") == {"f.md"}
    assert got("mkdir -p sub && cd sub && printf x >> g.md") == {"sub/g.md"}
    assert got("echo x 2> err.txt; echo y > /dev/null; sed 's/a/b/' h.md; cat i.md") == set()


def test_read_note_says_the_file_is_read_before_the_command_runs(tmp_path):
    body = str(tmp_path / "body.md")
    note = commandline.read_note(body, "gh pr create --title t --body-file body.md", str(tmp_path))
    assert note == ("That text was read from body.md as it is now, before the command runs. Change body.md "
                    "in a call of its own, then send the command again")
    note = commandline.read_note(body, "sed -i '' 's/a: b/a, b/' body.md && gh pr create --body-file body.md",
                                 str(tmp_path))
    assert note == ("This command also writes body.md, but the check reads body.md as it is now, before the "
                    "command runs. Write body.md in a call of its own, then send the command again")
    elsewhere = str(tmp_path / "sub")
    assert f"read from {body} as it is now" in commandline.read_note(body, "git commit -F ../body.md", elsewhere)


def test_each_command_carries_the_operator_after_it():
    steps = commandline.parse('cd x && gh pr checks 5 --watch 2>&1 | tail -3; echo "rc=$?" || true &\nnext')
    assert [(s["words"][0], s["after"]) for s in steps] == [
        ("cd", "&&"), ("gh", "|"), ("tail", ";"), ("echo", "||"), ("true", "&"), ("next", "")]
    assert [s["piped"] for s in steps] == [False, False, True, False, False, False]
    # shlex hands `;` and the newline after it over as one token, and a line break after && keeps the &&
    assert [s["after"] for s in commandline.parse("a;\nb &&\n  c\nd")] == [";", "&&", "\n", ""]


READ_AS = {
    # a quote inside "$(...)" starts anew there, so the outer word goes on past it
    'git commit -m "$(printf "%s" "a; b")" && git push':
        ["git", "commit", "-m", '$(printf "%s" "a; b")', "&&", "git", "push"],
    'n="$(grep -c "it\'s" notes.txt)"; echo "$n"': ['n=$(grep -c "it\'s" notes.txt)', ";", "echo", "$n"],
    'f "`echo "it\'s here"`" x': ["f", '`echo "it\'s here"`', "x"],
    'a "$(b "$(c "it\'s")")" d': ["a", '$(b "$(c "it\'s")")', "d"],
    # and a comment in one ends with its line, whatever quote it holds
    'echo "$(ls # it\'s all\n)" two': ["echo", "$(ls \n)", "two"],
    # a backslash keeps a quote in $'...', and in no other single quotes
    "echo $'it\\'s' two": ["echo", "$it's", "two"],
    "echo 'a\\' two": ["echo", "a\\", "two"],
    # near misses, which read as they always did
    'echo "a \\"b\\" c" d': ["echo", 'a "b" c', "d"],
    'echo "$(date) # no comment" # one': ["echo", "$(date) # no comment"],
    'echo "$((1+2)) (x" y': ["echo", "$((1+2)) (x", "y"],
    'X=$(cd "$(dirname "$0")" && pwd)': ["X=$", "(", "cd", '$(dirname "$0")', "&&", "pwd", ")"],
}


@pytest.mark.parametrize("line", READ_AS)
def test_quotes_are_read_as_the_shell_reads_them(line):
    tokens, _ = commandline._tokens(line)
    assert list(tokens) == READ_AS[line]
    if shutil.which("bash"):
        assert subprocess.run(["bash", "-n"], input=line, text=True).returncode == 0      # the shell reads it too


@pytest.mark.parametrize("line", ['echo "a b', "echo 'a", 'echo "$(printf "a)"', 'echo "$(ls \'a)"'])
def test_a_quote_with_no_end_is_still_not_read(line):
    assert commandline._tokens(line) is None


def test_a_line_keeps_its_text_when_only_its_comments_go():
    assert commandline.strip_comments('a "$(b "it\'s # in")" # out\nc # d') == 'a "$(b "it\'s # in")" \nc '


def test_output_and_errors_that_go_together_are_read_together():
    from claude_ops.hooks.commandline import parse
    said = [(c["words"], c["writes"], c["appends"], c["errors"], c["piped"], c["after"])
            for c in parse("a |& b &> f; c >& g; d >&2; e 2>&1 | h; i &>> j; k >&-")]
    assert said == [(["a"], [], [], ["1"], False, "|"), (["b"], ["f"], [], ["1"], True, ";"), (["c"], ["g"], [], ["1"], False, ";"),
                    (["d"], [], [], [], False, ";"), (["e"], [], [], ["1"], False, "|"), (["h"], [], [], [], True, ";"),
                    (["i"], ["j"], ["j"], ["1"], False, ";"), (["k"], [], [], [], False, "")]


BODY = "cat <<'E'\nline\nE\n"


@pytest.mark.parametrize("line, wanted", [
    ("{ echo first; " + BODY + "} >> a.md", [("/w/a.md", "first\nline\n")]),
    ("for i in 1 2; do echo one; done > a.md", [("/w/a.md", "one")]),
    ("if x; then echo one; else echo two; fi > a.md", [("/w/a.md", "one\ntwo")]),
    ("{ echo A; { echo B > in.md; echo C; }; echo D; } > a.md", [("/w/in.md", "B"), ("/w/a.md", "A\nC\nD")]),
    ("{ { echo A; }; } > a.md", [("/w/a.md", "A")]),
    # the shell opens the file before it runs the group, so a cd or a name set inside does not move it
    ("{ cd /usr; echo A; } > a.md", [("/w/a.md", "A")]),
    ("M=/m; { M=/n; echo A; } > $M/a.md", [("/m/a.md", "A")]),
    ("cd /m && { echo A; } > a.md", [("/m/a.md", "A")]),
    ("{ echo A; } | tee a.md", [("/w/a.md", "A")]),
])
def test_what_a_group_prints_is_written_where_the_group_goes(line, wanted):
    assert commandline.writes(line, "/w") == wanted


@pytest.mark.parametrize("line, wanted", [
    ("{ echo A; } 2> err", []),                                     # only its errors go there
    ("{ echo A | grep B; } > a.md", []),                            # what grep prints is not known
    ("{ date; } > a.md", []),
    ("{ echo A; }; echo B > b.md", [("/w/b.md", "B")]),             # the group's text stays with the group
    ("{ echo A; } | sort; echo B > b.md", [("/w/b.md", "B")]),
    ("echo } > a.md", [("/w/a.md", "}")]),                          # a brace that closes nothing
])
def test_text_a_group_does_not_write_is_not_said_to_be_written(line, wanted):
    assert commandline.writes(line, "/w") == wanted


def test_the_file_a_group_writes_is_one_the_line_writes():
    assert commandline.written_paths("{ date; } > a.md", "/w") == {"/w/a.md"}


# --- one reading of a whole line --------------------------------------------------------------------

def _inside(line):
    got = commandline.read(line)
    assert len(got["text"]) == len(line) and got["text"].count("\n") == line.count("\n")
    return got, [(p["kind"], p["variable"], p["text"]) for p in got["inside"]]


def test_what_stands_inside_a_line_is_given_with_its_kind_and_the_variable_that_takes_it():
    got, parts = _inside('A=$(ls | wc) B="x$(date)" ; diff <(sort a) >(tee b) `pwd`')
    assert parts == [("$(", "A", "ls | wc"), ("$(", "B", "date"), ("<(", None, "sort a"), (">(", None, "tee b"),
                     ("`", None, "pwd")]
    assert "|" not in got["text"] and "sort" not in got["text"] and " ; diff <(" in got["text"]


def test_quotes_are_read_by_the_rules_of_their_own_level():
    _, parts = _inside("""echo "$(grep ")" "a b" | tr -d '"')" '$(not this)' \\$(nor this) "it's $(this)" """)
    assert [p[2] for p in parts] == ["""grep ")" "a b" | tr -d '"'""", "this"]
    [inner] = commandline.read('x="$(echo "$(date)")"')["inside"]
    assert [p["text"] for p in inner["read"]["inside"]] == ["date"]


def test_arithmetic_is_no_command_and_a_comment_is_blank():
    got, parts = _inside("n=$(( (1+2) * $(wc -l < a) )) # not $(this)")
    assert [p[2] for p in parts] == ["wc -l < a"] and "not" not in got["text"]


@pytest.mark.parametrize("line, runs", [
    ("cat > a.txt <<E\nx\nE", False), ("python3 - <<E\nx\nE", False), ("bash <<E\nx\nE", True),
    ("env A=1 bash -s <<E\nx\nE", True), ("cat <<E | sh\nx\nE", True), (". /dev/stdin <<E\nx\nE", True),
    ("docker exec -i box sh <<E\nx\nE", True), ("cat > a.sh <<E\nx\nE", True),
    ("tee a.txt <<E\nx\nE\nbash a.txt", True), ("cat > a <<E\nx\nE", None), ("other <<E\nx\nE", None),
])
def test_a_here_document_says_whether_a_shell_runs_it(line, runs):
    [doc] = commandline.read(line)["documents"]
    assert doc["text"] == "x\n" and doc["runs"] is runs


def test_a_here_document_belongs_to_the_level_it_stands_at():
    got = commandline.read("git commit -m \"$(cat <<'E'\nit's | a\nE\n)\"; cat > b.txt <<E\n$(date)\nE\ncat > c.txt <<'E'\n$(date)\nE")
    assert [d["text"] for d in got["documents"]] == ["$(date)\n", "$(date)\n"]
    assert [[p["text"] for p in d["inside"]] for d in got["documents"]] == [["date"], []]      # a quoted end runs nothing
    assert [d["text"] for d in got["inside"][0]["read"]["documents"]] == ["it's | a\n"]


@pytest.mark.parametrize("line", ["echo 'a", 'echo "a', "echo $(date", "echo `date", "x=$(case a in a) date;; esac)",
                                  'echo "$(echo \'a)"', "cat > a.txt <<E\n$(date\nE"])
def test_what_cannot_be_told_is_said_and_holds_nothing_of_the_line(line):
    said = commandline.unclear_in(commandline.read(line))
    assert said and not any("date" in s or "echo" in s for s in said)


def test_the_shell_agrees_about_what_runs_inside_a_line():
    """Each part is run by a real shell in its place, and says its own number."""
    line = 'echo "$(echo "a)" | cat)" $(echo b; echo \')\') <(true) `echo c` "it\'s $(( 1 + $(echo 2) ))"'
    numbered = list(line)
    parts = commandline.read(line)["inside"]
    for n, p in reversed(list(enumerate(parts))):
        numbered[p["start"]:p["end"]] = f"echo {n}"
    out = subprocess.run(["bash", "-c", "".join(numbered)], capture_output=True, text=True, check=True).stdout.split()
    assert out[0] == "0" and out[1] == "1" and out[3] == "3" and out[-1] == str(1 + 4)
