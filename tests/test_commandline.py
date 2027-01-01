"""Reading a command line: here-document bodies are data, not shell words."""
import os
import shutil
import subprocess
import time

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


@pytest.mark.parametrize("line", [
    "echo 'git push'",
    'echo "git push"',
    "echo $'git push'",
    "cat <<EOF\ngit push\nEOF",
    "echo hi # git push",
    'echo "it\'s git push"',
    "echo 'git push",
])
def test_text_in_quotes_comments_and_heredocs_is_not_a_command(line):
    assert "git push" not in commandline.without_quoted(line)


@pytest.mark.parametrize("line", [
    "git push",
    "echo 'a' && git push",
    "git push 'a'",
    'echo "$(git push)"',
    "cat <<EOF\nx\nEOF\ngit push",
])
def test_a_real_command_next_to_quotes_or_heredocs_is_found(line):
    assert "git push" in commandline.without_quoted(line)


def test_a_line_with_no_quotes_comments_or_heredocs_is_unchanged():
    line = "git push origin main && open -a Safari"
    assert commandline.without_quoted(line) == line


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


def _words(line):
    return [" ".join(s["words"]) for s in commandline.parse(line)]


@pytest.mark.parametrize("line,words", [
    ("case $c in a) one 1;; esac; two", ["case $c in a", "one 1", "esac", "two"]),
    ("case $c in a|b) one; two;; (c) three;; *) four\n;; esac", ["case $c in a b", "one", "two", "three", "four", "esac"]),
    ("case $c in\n  a)\n    one\n    ;;\n  b) two ;;\nesac\nthree", ["case $c in a", "one", "two", "esac", "three"]),
    ("case a in x) case b in y) one;; esac;; z) two;; esac; three",
     ["case a in x", "case b in y", "one", "esac", "two", "esac", "three"]),
    ("case x in a) (cd /t && one);; b) two;; esac", ["case x in a", "cd /t", "one", "two", "esac"]),
    ("case x in a);; b) one | two;; esac", ["case x in a", "one", "two", "esac"]),
    ("case x in a) one;& b) two;;& c) three; esac; four", ["case x in a", "one", "two", "three", "esac", "four"]),
    ("if t; then case x in a) one;; esac; fi", ["if t", "then case x in a", "one", "esac", "fi"]),
    ("(case x in a) one;; esac); two", ["case x in a", "one", "esac", "two"]),
    ("case x in $(p | q)) one;; esac", ["case x in $ p", "q", "one", "esac"]),
    ("case x in a) echo esac; one;; b|c) two;; esac", ["case x in a", "echo esac", "one", "two", "esac"]),
    ("case a in x) (case b in y) one;; esac);; z|w) two;; esac",
     ["case a in x", "case b in y", "one", "esac", "two", "esac"]),
    ("case $(for i in 1 2; do p; done) in a|b) one;; esac", ["case $ for i in 1 2", "do p", "done in a b", "one", "esac"]),
    ("case $(for i in 1 2; do p; done) in (a) one;; esac", ["case $ for i in 1 2", "do p", "done in a", "one", "esac"]),
    ("case x in a) for i in 1 2; do one; done | two;; esac", ["case x in a", "for i in 1 2", "do one", "done", "two", "esac"]),
    ("case $x { a) one;; b) two;; }; three", ["case $x { a", "one", "two", "}", "three"]),
    ("case a in x) (case b { y) one;; });; z|w) two;; esac", ["case a in x", "case b { y", "one", "}", "two", "esac"]),
    ("case a in x) (case b in in) one;; esac);; z|w) two;; esac", ["case a in x", "case b in in", "one", "esac", "two", "esac"]),
    ("case $x\nin a) one;; esac", ["case $x", "in a", "one", "esac"]),
    # a `case` with no `in` leaves the one of a later loop alone
    ("case $x { a) one;; }\nfor i in 1\ndo\ntwo | three\ndone", ["case $x { a", "one", "}", "for i in 1", "do", "two", "three", "done"]),
    ("case $x; for i in 1\ndo\ntwo\ndone", ["case $x", "for i in 1", "do", "two", "done"]),
    # a function's name is no word of its first command
    ("f() { one 1; two; }; f", ["{ one 1", "two", "}", "f"]),
    ("function f { one; }", ["{ one", "}"]),
    ("function f() { case $1 in a) one;; esac; }", ["{ case $1 in a", "one", "esac", "}"]),
    ("f() (one; two)", ["one", "two"]),
    ("f()\n{\n  one\n}", ["f", "{", "one", "}"]),
    ("echo a { b", ["echo a { b"]),
    ("X=$(one) { two; }", ["X=$ one { two", "}"]),
    # none of these is a `case`
    ("echo case x in a; one | two", ["echo case x in a", "one", "two"]),
    ("echo case x in a; (one); two", ["echo case x in a", "one", "two"]),
    ("for case in 1 2; do one $case; done; (two)", ["for case in 1 2", "do one $case", "done", "two"]),
    ("grep esac f; case x in a) one;; esac", ["grep esac f", "case x in a", "one", "esac"]),
])
def test_a_command_of_a_case_branch_is_one_of_its_own(line, words):
    assert _words(line) == words


def test_a_pattern_of_a_case_pipes_nothing_and_a_pipe_in_its_branch_does():
    piped = [s["piped"] for s in commandline.parse("case x in a|b) one | two;; c|d) three;; esac")]
    assert piped == [False, False, True, False, False]


def test_the_case_and_its_first_branch_are_two_steps_of_the_line():
    assert [s["after"] for s in commandline.parse("case x in a) one && two;; b) three;; esac")] == [";", "&&", ";;", ";;", ""]


def test_what_a_branch_sets_is_known_in_it_and_not_after_the_case():
    line = "K=k; case x in a) D=/a; one $D;; b) D=/b; two $D;; esac; three $D $K"
    known = {s["words"][0]: s["names"] for s, _here in commandline.steps(line, "/w")}
    assert (known["one"]["D"], known["two"]["D"]) == ("/a", "/b")
    assert "D" not in known["three"] and known["three"]["K"] == "k"


def test_a_case_branch_is_checked_like_any_other_command():
    from claude_ops.hooks import wide_kill
    for line in ("f() { killall node; }", "function f { case $1 in a) killall node;; esac; }", "f() { kill -1; }; f",
                 "case $x { a) killall node;; }", "case $x { a) echo;; }\nfor i in 1\ndo\nkill -1\ndone",
                 "case $c in *mine*) kill -1;; esac", "case $c in a) echo;; *) killall node;; esac"):
        assert wide_kill.check_command(line, {}, lambda args: [], owns=set)
    assert wide_kill.check_command("case $c in kill) echo;; -1) echo;; esac", {}, lambda args: [], owns=set) is None


def test_named_says_each_finding_once_and_counts_the_rest():
    assert commandline.named(["a"]) == "a" and commandline.named(["a", "b", "a"]) == "a and b"
    assert commandline.named(["a", "b", "c"]) == "a, b and c"
    assert commandline.named(list("abcdefgh")) == "a, b, c, d, e, f and 2 more"


@pytest.mark.parametrize("bracket", ["<(", "$(", "("])
def test_a_line_with_thousands_of_open_brackets_is_read_soon(bracket):
    import time
    began = time.process_time()
    list(commandline.steps("env " + bracket * 20_000, "/tmp"))
    assert time.process_time() - began < 3


@pytest.mark.parametrize("text", ["__heredoc_9__", "__heredoc_0__", '__here""doc_0__', "\ue0009\ue000", "\ue0000\ue000"])
def test_no_text_of_a_command_is_taken_for_a_here_document(text):
    for line in (f"grep {text} a.py; git push", f"cat <<E\nbody\nE\necho {text}; git push"):
        said = commandline.parse(line)
        assert said[-1]["words"] == ["git", "push"]
        assert not any("body" in w for c in said for w in c["words"])
    said = commandline.parse(f"cat <<E && echo {text}\nbody\nE\ngit push")
    assert [c["heredoc"] for c in said] == ["body\n", None, None]


def test_a_here_document_inside_a_here_string_or_a_file_name_is_read():
    assert commandline.parse('bash <<< "$(cat <<E\ngit push\nE\n)"')[0]["heredoc"].count("git push") == 1
    assert "f" in commandline.parse('cat > "$(cat <<E\nf\nE\n)"')[0]["writes"][0]
    assert not any(commandline.MARKS in str(c) for c in commandline.parse('cat > "$(cat <<E\nf\nE\n)"; bash <<< "$(cat <<E\nx\nE\n)"'))


@pytest.mark.parametrize("line", [
    'bash -c "$(cat <<E\ngit push\nE\n)"', 'bash <<< "$(cat <<E\ngit push\nE\n)"', 'eval "$(cat <<\'E\'\ngit push\nE\n)"',
    'sh -c "set -e; $(cat <<E\ngit push\nE\n); ls"', 'zsh -c "$(/bin/cat <<-E\n\tgit push\n\tE\n)"', "bash <<E\ngit push\nE", "bash -c 'git push'",
    'bash -c "$(cat <<A\nls\nA\n); $(cat <<B\ngit push\nB\n)"', 'bash -c "$(cat - <<E\ngit push\nE\n)"', 'bash -c "$(cat <<E -\ngit push\nE\n)"', 'bash -c "$(command cat <<E\ngit push\nE\n)"',
    'bash -c "$(cat <<\'E\'\ngit push $1\nls\nE\n)" _ a', 'sudo bash -c "$(cat <<E\nls\ngit push\nE\n)"'])
def test_a_shell_runs_the_text_it_gets_in_every_form(line):
    inner = [commandline.inner_line(c) for c, _ in commandline.steps(line, "/tmp")]
    said = [c["words"][:2] for i in inner if i for c, _ in commandline.steps(i, "/tmp")]
    assert ["git", "push"] in said


def _all_steps(line, depth=3):
    found = []
    for c, _ in commandline.steps(line, "/tmp"):
        found.append(c["words"])
        if depth and (inner := commandline.inner_line(c)):
            found += _all_steps(inner, depth - 1)
    return found


@pytest.mark.parametrize("line", [
    "bash -c 'git commit -m \"$(cat <<E\nTitle\n\nRead \"cd x && git push -f y\" as one line\nE\n)\"'",
    "bash -c 'X=\"$(cat <<E\n\"a; git push b\"\nE\n)\"; echo done'", "bash -c 'gh pr create --body \"$(cat <<E\na 5\" disk; git push\nE\n)\"; ls'"])
def test_a_text_for_an_inner_shells_command_is_no_command(line):
    found = _all_steps(line)
    assert len(found) > 1 and not any(w[:2] == ["git", "push"] for w in found)


def test_a_shell_inside_a_shell_runs_its_text():
    assert ["hit", "now", "--force"] in _all_steps('bash -c "$(cat <<E\nhit now\nE\n) --force"')     # the shell takes the last line break away
    assert ["hit"] in _all_steps("bash -c '# a 5\" disk\n$(cat <<E\nhit\nE\n)'")
    said = _all_steps("bash -c '# don" + "'\\''" + "t stop\ngit commit -m \"$(cat <<E\nRead \"cd x && hit -f y\"\nE\n)\"'")
    assert any(w[:2] == ["git", "commit"] for w in said) and not any(w[0] == "hit" for w in said)
    assert ["hit"] in _all_steps("bash -c 'bash -c \"$(cat <<E\necho \"a b\"\nhit\nE\n)\"'")


def test_many_here_documents_in_an_inner_shell_are_read_in_a_moment():
    line = "bash -c \"" + "".join("echo " + "x" * 400 + f"; $(cat <<E{n}\nls {n}\nE{n}\n)\n" for n in range(500)) + "\""
    began = time.process_time()
    assert ["ls", "499"] in _all_steps(line, 1)
    assert time.process_time() - began < 3


def _all_lines(line, cwd="/tmp", depth=0):
    """Each step of a line and of the lines its shells get, as words."""
    out = []
    for cmd, here in commandline.steps(line, cwd):
        out.append(" ".join(cmd["words"]))
        inner = commandline.inner_line(cmd) if depth < 4 else None
        out += _all_lines(inner, here, depth + 1) if inner else []
    return out


@pytest.mark.parametrize("line", [
    "echo 'one two' | sh", "echo -n 'one two' | sh -s", "printf '%s\\n' 'one two' | sh", "printf 'one %s' two | sh", "echo 'one two' | tee log | sh",
    "cat <<'E' | sh\none two\nE", "{ echo a; echo one two; } | sh", "echo 'one two' | cat - | sh",
    "X='one two'; sh -c \"$X\"", "X='one two'; eval \"$X\"", "X='one two'; $X", "X='one two'; ${X}", "X=two; echo \"one $X\" | sh",
    "X='one two'; sh <<< $X", "X='one two'; sh <<< \"$X\"", "sh <<< 'one two'", "sh <<< $(echo one two)",
    "sh <(echo 'one two')", "sh -x <(printf '%s' 'one two')", "source <(echo 'one two')", ". <(echo one two)", "env A=b sh <(echo one two)",
    "sh -c \"$(echo 'one two')\"", "sh -c \"$(printf '%s' 'one two')\"", "eval \"$(echo one two)\"", "$(echo one two)",
    "echo 'one two' | sh -s a", "echo 'one two' | sh -o errexit", "echo 'one two' | sh /dev/stdin", "sh -s a <<'E'\none two\nE",
    "sh <(printf '%s' 'one two') a", "printf '%s%4s' one two | sh", "printf '%b' 'one two' | sh", "echo -E 'one two' | sh",
    "echo 'one two' > f | sh",                            # zsh gives it to both
])
def test_a_line_that_a_shell_gets_in_a_roundabout_way_is_read(line):
    assert "one two" in _all_lines(line) or "one $X" in _all_lines(line)


@pytest.mark.parametrize("line", [
    "echo 'one two' | grep x", "echo 'one two' | sh x.sh", "echo 'one two'; sh", "git commit -m \"$(echo one two)\"",
    "X='one two'; git commit -m \"$X\"", "cat <(echo one two)", "sh x.sh <(echo one two)", "echo one two | cat f | sh", "X=one; $X",
    "M='one two'; [[ -n \"$M\" && \"$M\" == x* ]]", "M='one two'; [[ -z \"$A\" || $M =~ x ]]", "M='one two'; (( $M > 3 ))", "M='one two'; A=(\"$M\" b)",
    "M='one two'; A=(\n\"$M\"\n\"$M\"\n)", "A=( $(echo one two) )", "echo 'one two' | sh -n", "echo 'one two'; cd /tmp | sh", "printf -v N 'one two' | sh",
])
def test_a_text_that_no_shell_gets_is_no_line(line):
    assert "one two" not in _all_lines(line)


@pytest.mark.parametrize("line", ["X='$X b'; $X", "X='$Y a'; Y='$X a'; $X", "X=\"X='\\$X c'; \\$X c\"; $X", "printf '%s' | sh", "printf | sh", "echo | sh", "$()", "sh <()",
                                  "printf '%d' a b | sh", "printf 'x%%' | sh"])
def test_an_odd_line_ends(line):
    def count(text, n=0):
        assert n < 20
        return 1 + sum(count(inner, n + 1) for cmd, _ in commandline.steps(text, "/tmp") if (inner := commandline.inner_line(cmd)))
    assert count(line) < 20


def test_variables_that_name_each_other_end_soon():
    """Each of them stood for all the others, in every order."""
    line = "; ".join(f"X{i}='" + "; ".join(f"$X{j} a" for j in range(9) if j != i) + "'" for i in range(9)) + "; $X0"
    assert not _faulted(line)
    began = time.process_time()
    assert len(_all_lines(line)) < 200
    commandline.published_from(line, "/tmp")
    assert time.process_time() - began < 1


def test_a_line_in_a_variable_of_a_line_in_a_variable_is_read():
    assert "one two b" in _all_lines("Y='one two'; X='$Y b'; $X")


def _faulted(line):
    from claude_ops.hooks import ending
    seen = []
    ending.ends(lambda argv=None: seen.append((list(commandline.steps(line, "/tmp")), ending.faulted())) or 0)()
    return seen[0][1]


def test_values_that_double_each_time_end_soon_and_say_so():
    line = "; ".join(f"X{i}='" + "; ".join(f"$X{j} a" for j in range(30) if j != i) + "'" for i in range(30)) + "; echo done"
    began = time.process_time()
    assert _faulted(line)
    assert [c["words"] for c, _ in commandline.steps(line, "/tmp")] == [["echo", "done"]]
    assert time.process_time() - began < 2


def test_a_command_behind_a_test_or_an_array_is_read():
    for front in ("[[ -n $A && -n $B ]]", "A=(a b)", "(( 1 > 0 ))"):
        assert "one two" in _all_lines(f"X='one two'; {front} && $X"), front


def test_where_a_bracket_stands_holds_for_the_words_as_parsed_too():
    for front in ("", "env A=b ", "time "):
        [cmd] = commandline.parse(front + "sh <(echo one two) a")
        words = commandline.unwrap(cmd["words"])
        assert commandline.inner_line({"names": {}, **cmd, "words": words}) == "one two", front


@pytest.mark.parametrize("line", ["printf 'x 50%. so it is'; one two", "printf 'x 100% 5 s'; one two", "printf '%.-3s' a; one two", "printf '%\u0663s' a; one two", "printf '%5' a | sh; one two",
                                  "printf '%*d %1$s' 3 a | sh; one two", "sh --rcfile <(echo x) -c 'one two'", "sh --init-file <(echo x) -c 'one two'",
                                  "X='one two'; grep '[[' f; $X", "X='one two'; echo [[ ; $X", "X='one two'; if [[ -n $A && -n $B ]]; then $X; fi"])
def test_an_odd_text_hides_no_command(line):
    assert "one two" in _all_lines(line)


@pytest.mark.parametrize("line", [
    "printf '%99999s' " + "a " * 900 + "| sh; echo done", "printf '%99s' " + "a " * 3000 + "| sh; echo done",
    "; ".join(f"X{i}='" + "; ".join(f"$X{j} a" for j in range(14) if j != i) + "'" for i in range(14)) + "; sh -c '" + "; ".join(f"$X{i}" for i in range(14)) + "'; echo done",
    "Y='" + "a b; " * 9000 + "'; " + "; ".join(f"X{i}=$Y" for i in range(300)) + "; echo done"], ids=["width", "many", "all of them", "copies"])
def test_a_short_line_that_grows_is_read_soon(line):
    began = time.process_time()
    assert "echo done" in _all_lines(line)
    assert time.process_time() - began < 4


def test_a_copy_of_a_long_value_is_no_growth():
    assert not _faulted("X='" + "a" * 60_000 + "'; Y=\"$X\"; true")
    assert not _faulted("printf '%s\\n' '" + "a b " * 30_000 + "' > notes.md")


def test_a_long_value_leaves_the_short_ones_filled():
    [cmd] = [c for c, _ in commandline.steps("D=/x; X='" + "a" * 120_000 + "'; E=$D/r; git -C $E log", "/tmp")]
    assert cmd["names"]["E"] == "/x/r"


def test_a_variable_of_the_environment_is_filled_without_any_of_the_line():
    assert commandline.assignments(["A=$HOME/x"], {}) == {"A": os.path.expanduser("~/x")}
