"""The flows that ask git about the repository, and those for pull requests: calls they hold, and near misses that pass."""
import shlex
import subprocess
import time

import pytest

from claude_ops.hooks import commandline, flows, git_flows, pr_flows

GITHUB = "https://github.com/example-org/service.git"


def git(folder, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=folder, check=True, capture_output=True)


@pytest.fixture(scope="module")
def place(tmp_path_factory):
    """main: clean on main. dirty: an edit no commit holds. work: a linked worktree on feat/a that changes hooks/a.py.
    proof: on plant/a. own: a trial whose remote is a folder. new: a repository the server does not have yet.
    page: edits in a.txt and in app/[id].tsx."""
    tmp = tmp_path_factory.mktemp("w")
    for name, url in (("main", GITHUB), ("dirty", GITHUB), ("proof", GITHUB), ("own", "/tmp/else.git"), ("new", GITHUB),
                      ("page", GITHUB)):
        (tmp / name).mkdir()
        git(tmp / name, "init", "-q", "-b", "main")
        git(tmp / name, "remote", "add", "origin", url)
        (tmp / name / "a.txt").write_text("a\n")
        git(tmp / name, "add", "a.txt")
        git(tmp / name, "commit", "-q", "-m", "a")
        if name != "new":
            git(tmp / name, "update-ref", "refs/remotes/origin/main", "HEAD")
    (tmp / "dirty" / "a.txt").write_text("b\n")
    (tmp / "page" / "app").mkdir()
    (tmp / "page" / "app" / "[id].tsx").write_text("a\n")
    git(tmp / "page", "add", "app")
    git(tmp / "page", "commit", "-q", "-m", "b")
    for name in ("a.txt", "app/[id].tsx"):
        (tmp / "page" / name).write_text("b\n")
    for name in ("main", "dirty"):
        (tmp / name / "sub").mkdir()
    git(tmp / "proof", "checkout", "-q", "-b", "plant/a")
    git(tmp / "main", "worktree", "add", "-q", "-b", "feat/a", str(tmp / "work"))
    (tmp / "work" / "hooks").mkdir()
    (tmp / "work" / "hooks" / "a.py").write_text("a = 1\n")
    git(tmp / "work", "add", "hooks/a.py")
    git(tmp / "work", "commit", "-q", "-m", "b")
    (tmp / "work" / "good.md").write_text("Part of #7\n")
    (tmp / "work" / "bad.md").write_text("Some words <!-- Part of #7 -->\n")
    return tmp


CASES = [
    (git_flows.commit_on_main, "main", "git commit -m x", "held"),
    (git_flows.commit_on_main, "work", "git -C ../main commit -am x", "held"),
    (git_flows.commit_on_main, "work", "cd ../main && git add a.txt && git commit -m x", "held"),
    (git_flows.commit_on_main, "proof", "git checkout main && git commit -m x", "held"),
    (git_flows.commit_on_main, "main", "git switch -c feat/b && git commit -m x", "passed"),
    (git_flows.commit_on_main, "work", "git commit -m 'merged to main'", "passed"),
    (git_flows.commit_on_main, "own", "git commit -m x", "passed"),
    (git_flows.commit_on_main, "new", "git commit -m x", "passed"),
    (git_flows.commit_on_main, "main", "cd $(mktemp -d) && git init -q && git commit -m x", "none"),
    (git_flows.commit_on_main, "main", "git worktree add -b b ../later && git -C ../later commit -m x", "passed"),
    (git_flows.commit_on_main, "main", "git log main", "none"),
    (git_flows.lose_edits, "dirty", "git reset --hard origin/main", "held"),
    (git_flows.lose_edits, "dirty", "git checkout -- a.txt", "held"),
    (git_flows.lose_edits, "dirty", "git checkout HEAD -- .", "held"),
    (git_flows.lose_edits, "main", "git reset --hard origin/main", "passed"),
    (git_flows.lose_edits, "dirty", "git checkout -- other.txt", "passed"),
    (git_flows.lose_edits, "dirty", "git commit -am x && git reset --hard origin/main", "passed"),
    (git_flows.lose_edits, "dirty", "git reset --soft HEAD~1", "none"),
    (git_flows.lose_edits, "dirty", "git -C ../nowhere reset --hard", "passed"),
    (git_flows.shared_identity, "work", "git config user.email a@example.org", "held"),
    (git_flows.shared_identity, "main", "git -C ../work config --local user.name A", "held"),
    (git_flows.shared_identity, "main", "git worktree add --detach ../t && cd ../t && git config user.name A", "held"),
    (git_flows.shared_identity, "main", "git config user.email a@example.org", "passed"),
    (git_flows.shared_identity, "work", "git -c user.email=a@example.org commit -m x", "none"),
    (git_flows.shared_identity, "work", "git config user.email", "none"),
    (git_flows.shared_identity, "work", "git config --global user.email a@example.org", "none"),
    (git_flows.shared_identity, "work", "git config --unset user.email", "none"),
    (git_flows.push_local, "proof", "git push", "held"),
    (git_flows.push_local, "proof", "git push -u origin HEAD", "held"),
    (git_flows.push_local, "work", "git push origin proof/b", "held"),
    (git_flows.push_local, "work", "git push origin HEAD:refs/heads/plant/c", "held"),
    (git_flows.push_local, "work", "git push -u origin HEAD", "passed"),
    (git_flows.push_local, "work", "git push origin fix/plant/a", "passed"),
    (git_flows.push_local, "work", "git push origin :plant/a", "passed"),
    (git_flows.push_local, "proof", "git push --delete origin plant/a", "none"),
    (pr_flows.squash, "work", "gh pr merge 7 --squash", "held"),
    (pr_flows.squash, "work", "gh pr merge -sd 7 -R example-org/service", "held"),
    (pr_flows.squash, "work", "gh api -X PUT repos/example-org/service/pulls/7/merge -f merge_method=squash", "held"),
    (pr_flows.squash, "work", "claude-ops merge 7 --repo example-org/service --method squash", "held"),
    (pr_flows.squash, "work", "gh pr merge 7 --merge --subject --squash", "passed"),
    (pr_flows.squash, "work", "gh pr merge 7 --merge -d", "passed"),
    (pr_flows.squash, "work", "gh pr merge --help | grep -- --squash", "none"),
    (pr_flows.squash, "work", "git merge --squash feat/b", "none"),
    (pr_flows.body, "work", "gh pr create --title 'Part of #7' --body 'Some words'", "held"),
    (pr_flows.body, "work", "gh pr create -R example-org/service -t x -F bad.md", "held"),
    (pr_flows.body, "work", "gh pr edit 7 --body ''", "held"),
    (pr_flows.body, "work", "cat > n.md <<'E'\nno issue\nE\ngh pr create -t x --body-file n.md", "held"),
    (pr_flows.body, "work", "gh pr create -t x -F good.md", "passed"),
    (pr_flows.body, "work", "gh pr create -t x --body \"$(cat <<'E'\nPart of #7\nE\n)\"", "passed"),
    (pr_flows.body, "work", "gh pr create -t x --body \"$BODY\"", "passed"),
    (pr_flows.body, "work", "gh pr create --fill", "passed"),
    (pr_flows.body, "work", "gh pr create -R example-org/other -t x --body y", "none"),
    (pr_flows.body, "work", "gh pr edit 7 --title x", "none"),
    (pr_flows.body, "work", "gh pr comment 7 --body x", "none"),
]
#: what a first reading of these flows found: held although right, or passed although wrong
CASES += [
    (git_flows.shared_identity, "work", "cd $(mktemp -d) && git init -q && git config user.email t@example.org", "none"),
    (git_flows.shared_identity, "work", "git init r && git -C r config user.email t@example.org", "passed"),
    (git_flows.shared_identity, "work", "git clone https://example.org/y ../cc && git -C ../cc config user.email t@example.org", "passed"),
    (git_flows.shared_identity, "work", "mkdir tt && cd tt && git init && git config user.email t@example.org", "passed"),
    (git_flows.shared_identity, "work", "git config set user.email t@example.org", "held"),
    (git_flows.commit_on_main, "main", "git switch -c feat/b && cd sub && git commit -m x", "passed"),
    (git_flows.commit_on_main, "main", "cd sub && git switch -c feat/b && cd .. && git commit -m x", "passed"),
    (git_flows.commit_on_main, "main", "cd sub && git commit -m x", "held"),
    (git_flows.commit_on_main, "work", "git checkout main a.txt && git commit -m x", "passed"),
    (git_flows.commit_on_main, "main", "git checkout a.txt && git commit -m x", "held"),
    (git_flows.commit_on_main, "work", "git checkout --detach main && git commit -m x", "passed"),
    (git_flows.commit_on_main, "work", "git checkout main && git pull && git checkout - && git commit -m x", "passed"),
    (git_flows.commit_on_main, "main", "git checkout feat/a && git checkout - && git commit -m x", "held"),
    (git_flows.commit_on_main, "main", "git checkout -bfeat/b && git commit -m x", "passed"),
    (git_flows.commit_on_main, "main", "git switch --create=feat/b && git commit -m x", "passed"),
    (git_flows.commit_on_main, "main", "git branch -m z && git commit -m x", "passed"),
    (git_flows.commit_on_main, "main", "cd $(mktemp -d) && git commit -m x", "none"),
    (git_flows.commit_on_main, "main", "(cd $(mktemp -d) && git status); git commit -m x", "held"),
    (git_flows.lose_edits, "dirty", "git checkout .", "held"),
    (git_flows.lose_edits, "dirty", "git checkout a.txt", "held"),
    (git_flows.lose_edits, "dirty", "git checkout HEAD a.txt", "held"),
    (git_flows.lose_edits, "dirty", "git checkout -f main", "held"),
    (git_flows.lose_edits, "dirty", "git restore a.txt", "held"),
    (git_flows.lose_edits, "dirty", "git switch --discard-changes main", "held"),
    (git_flows.lose_edits, "dirty", "git stash list; git reset --hard", "held"),
    (git_flows.lose_edits, "dirty", "git stash && git stash pop; git reset --hard", "held"),
    (git_flows.lose_edits, "dirty", "git commit -m x; git reset --hard HEAD~1", "held"),
    (git_flows.lose_edits, "dirty", "git stash && cd sub && git reset --hard", "passed"),
    (git_flows.lose_edits, "dirty", "cp a.txt /tmp/a.txt && git checkout -- a.txt", "passed"),
    (git_flows.lose_edits, "dirty", "git restore --staged a.txt", "none"),
    (git_flows.lose_edits, "dirty", "git checkout -b feat/b", "none"),
    (git_flows.push_local, "proof", "git push --all origin", "held"),
    (git_flows.push_local, "own", "git push origin plant/a", "passed"),
    (pr_flows.squash, "work", "gh pr merge 7 --squash=true", "held"),
    (pr_flows.squash, "work", "gh pr merge 7 -sR example-org/service", "held"),
    (pr_flows.squash, "work", "gh pr merge 7 -st title", "held"),
    (pr_flows.squash, "work", "gh pr merge 7 --squash=false --merge", "passed"),
    (pr_flows.squash, "work", "gh pr merge 7 -mt squash", "passed"),
    (pr_flows.squash, "work", "gh api -X PUT 'repos/{owner}/{repo}/pulls/7/merge?merge_method=squash'", "held"),
    (pr_flows.squash, "work", "gh api graphql -f query='mutation{mergePullRequest(input:{pullRequestId:\"x\",mergeMethod:SQUASH}){x}}'", "held"),
    (pr_flows.squash, "work", "gh pr comment 7 --body 'merge with --squash'", "none"),
    (pr_flows.body, "work", "gh pr new -t x -b y", "held"),
    (pr_flows.body, "work", "gh pr create -t x -b y && gh pr create -t z -b 'Part of #7'", "held"),
    (pr_flows.body, "work", "gh pr create -t x --body \"$(cat <<'E'\nno `issue`\nE\n)\"", "held"),
    (pr_flows.body, "work", "gh pr create -t x --body \"$(cat <<E\nno $ISSUE\nE\n)\"", "passed"),
    (pr_flows.body, "work", "gh pr create -t x --body-file - <<'E'\nno\nE", "held"),
    (pr_flows.body, "work", "gh pr create -t x --body $'a\\nPart of #7'", "passed"),
    (pr_flows.body, "work", "gh pr create -t x --body \"Summary. $FOOTER\"", "passed"),
    (pr_flows.body, "work", "F='Part of #7'; gh pr create -t x --body \"Summary. $F\"", "passed"),
    (pr_flows.body, "work", "gh pr create -t x --body-file <(echo 'Part of #7')", "passed"),
    (pr_flows.body, "work", "gh pr create -t x --body-file nofile.md", "passed"),
    (pr_flows.body, "work", "echo 'Part of #7' >> bad.md; gh pr create -t x --body-file bad.md", "passed"),
    (pr_flows.body, "work", "sed -i '' 's/Some/Part of #7/' bad.md && gh pr create -t x --body-file bad.md", "passed"),
    (pr_flows.body, "work", "python3 mk.py && gh pr create -t x --body-file bad.md", "passed"),
    (pr_flows.body, "work", "git push && gh pr create -t x --body-file bad.md", "held"),
    (pr_flows.body, "work", "gh api repos/example-org/service/pulls -f title=x -f body=y", "held"),
    (pr_flows.body, "work", "gh api repos/example-org/service/pulls -f title=x -f body='Part of #7'", "passed"),
    (pr_flows.body, "work", "gh api repos/example-org/service/pulls", "none"),
]
#: what a later reading found
OTHER = "echo b > b.txt && git add b.txt"
CASES += [
    (git_flows.lose_edits, "dirty", f"{OTHER} && git commit -m x && git reset --hard", "held"),
    (git_flows.lose_edits, "dirty", f"{OTHER} && git commit -m x b.txt && git reset --hard", "held"),
    (git_flows.lose_edits, "dirty", "git stash push -m x b.txt && git reset --hard", "held"),
    (git_flows.lose_edits, "dirty", "git commit -am x --dry-run && git reset --hard", "held"),
    (git_flows.lose_edits, "dirty", "git add a.txt && git commit -m x && git reset --hard", "passed"),
    (git_flows.lose_edits, "dirty", "git add -A && git commit -m x && git reset --hard", "passed"),
    (git_flows.lose_edits, "dirty", "cd sub && git add ../a.txt && git commit -m x && git reset --hard", "passed"),
    (git_flows.lose_edits, "dirty", 'git add "$F" && git commit -m x && git reset --hard', "passed"),
    (git_flows.lose_edits, "dirty", "git commit -m x a.txt && git reset --hard", "passed"),
    (git_flows.lose_edits, "dirty", "git stash push -um 'some words' && git reset --hard", "passed"),
    (git_flows.lose_edits, "dirty", "git stash push -m x -- a.txt && git reset --hard", "passed"),
    (git_flows.lose_edits, "dirty", "cp /tmp/a.txt a.txt && git checkout -- a.txt", "held"),
    (git_flows.lose_edits, "dirty", "cp /tmp/a.txt /tmp/b.txt && git checkout -- a.txt", "held"),
    (git_flows.lose_edits, "dirty", "cp *.txt /tmp/ && git checkout -- a.txt", "passed"),
    (git_flows.lose_edits, "dirty", "cp -t /tmp a.txt && git checkout -- a.txt", "passed"),
    (git_flows.lose_edits, "page", "git add {a.txt,app} && git commit -m x && git reset --hard", "passed"),
    (git_flows.lose_edits, "page", "git add app && git commit -m x && git reset --hard", "held"),
    (git_flows.lose_edits, "page", "cp 'app/[id].tsx' /tmp/ && git checkout -- 'app/[id].tsx'", "passed"),
    (git_flows.lose_edits, "page", "cp 'app/[id].tsx' /tmp/ && git checkout -- a.txt", "held"),
    (git_flows.lose_edits, "dirty", 'R=$(git rev-parse --show-toplevel); cp "$R/a.txt" /tmp/ && git checkout -- a.txt', "passed"),
    (git_flows.lose_edits, "dirty", 'cp "`git rev-parse --show-toplevel`/a.txt" /tmp/ && git checkout -- a.txt', "passed"),
    (git_flows.lose_edits, "dirty", 'R=$(git rev-parse --show-toplevel); cp "$R/b.txt" /tmp/ && git checkout -- a.txt', "held"),
    (git_flows.commit_on_main, "main", "gh pr checkout 7 && git commit -m x", "passed"),
    (git_flows.commit_on_main, "main", "gh pr view 7 && git commit -m x", "held"),
    (git_flows.commit_on_main, "main", "git checkout -qb feat/z origin/main && git commit -m x", "passed"),
    (git_flows.commit_on_main, "main", "git switch -qc feat/z && git commit -m x", "passed"),
    (git_flows.commit_on_main, "work", "git checkout -q main && git commit -m x", "held"),
    (git_flows.commit_on_main, "main", "git --git-dir=/x/.git commit -m x", "none"),
    (git_flows.commit_on_main, "main", "git init -q && git commit -m x", "held"),
    (git_flows.commit_on_main, "main", "rm -rf .git && git init -q && git commit -m x", "passed"),
    (git_flows.stage_all, "main", "git init -q && git add -A", "held"),
    (git_flows.stage_all, "main", "cd $(mktemp -d) && git init -q && git add -A", "passed"),
    (git_flows.push_local, "proof", "git push origin 'refs/tags/*'", "passed"),
    (git_flows.push_local, "proof", "git push origin 'refs/heads/*'", "held"),
    (git_flows.shared_identity, "work", "gh repo clone a/b && cd b && git config user.email t@example.org", "passed"),
    (git_flows.shared_identity, "work", "gh repo view a/b && git config user.email t@example.org", "held"),
    (pr_flows.body, "work", "gh pr create -t x --body $(cat good.md)", "passed"),
    (pr_flows.body, "work", "gh api repos/example-org/service/pulls -f title=x -f body=$(cat good.md)", "passed"),
    (pr_flows.body, "work", "F=a; F+=' Part of #7'; gh pr create -t x --body \"$F\"", "passed"),
    (pr_flows.body, "work", "F=a; F=$(cat good.md); gh pr create -t x --body \"$F\"", "passed"),
    (pr_flows.body, "work", "F=a; read -r F < good.md; gh pr create -t x --body \"$F\"", "passed"),
    (pr_flows.body, "work", "F=a; for F in b c; do gh pr create -t x --body \"$F\"; done", "passed"),
    (pr_flows.body, "work", "F=a; read -r G < good.md; gh pr create -t x --body \"$F\"", "held"),
]
WORDS = {"repositories": ["example-org/service"], "words": [r"\bpart of #\d+"]}
COST = {"paths": ["hooks/*.py"], "words": ["before", "after", "memory"], "say": "Measure one run."}


def answer(flow, tool, given, cwd, settings=None):
    got = flow(flows.Call({"tool_name": tool, "tool_input": given, "cwd": str(cwd)}, settings))
    return "none" if got is None else "held" if isinstance(got, flows.Hold) else "passed"


@pytest.mark.parametrize("flow, where, command, want", CASES)
def test_case(flow, where, command, want, place):
    assert answer(flow, "Bash", {"command": command}, place / where, WORDS if flow is pr_flows.body else None) == want


@pytest.mark.parametrize("where, command, want", [
    ("work", "gh pr create -t x --body y", "held"),
    ("work", "gh pr create -t x --body y --base main --head feat/a", "held"),
    ("main", "gh pr create -t x --body y -H feat/a", "held"),
    ("work", "gh pr create -t x --body 'Before 3 ms, after 2 ms, memory the same.'", "passed"),
    ("main", "gh pr create -t x --body y", "none"),
    ("work", "gh pr create -t x --body y -R example-org/other", "none"),
    ("work", "gh pr edit 7 --body y", "none"),
])
def test_a_branch_that_changes_a_named_file_says_what_it_costs(where, command, want, place):
    assert answer(pr_flows.body, "Bash", {"command": command}, place / where, COST) == want


def test_the_tools_of_a_github_server(place):
    pr = {"owner": "example-org", "repo": "service", "title": "x", "body": "y", "head": "feat/a", "base": "main"}
    assert answer(pr_flows.body, "mcp__github__create_pull_request", pr, place / "work", WORDS) == "held"
    assert answer(pr_flows.body, "mcp__github__create_pull_request", pr, place / "work", COST) == "held"
    assert answer(pr_flows.body, "mcp__github__create_pull_request", {**pr, "body": "Part of #7"}, place / "work", WORDS) == "passed"
    assert answer(pr_flows.body, "mcp__github__update_pull_request", {**pr, "body": None}, place / "work", WORDS) == "none"
    assert answer(pr_flows.squash, "mcp__github__merge_pull_request", {"merge_method": "squash"}, place / "work") == "held"
    assert answer(pr_flows.squash, "mcp__github__merge_pull_request", {"merge_method": "merge"}, place / "work") == "passed"


@pytest.mark.parametrize("tool", ["create_pull_request_review", "create_pull_request_with_copilot", "update_pull_request_branch"])
def test_a_tool_whose_name_only_begins_like_these(tool, place):
    assert answer(pr_flows.body, f"mcp__github__{tool}", {"owner": "example-org", "repo": "service", "body": "ok"}, place / "work", WORDS) == "none"


def test_a_long_commit_message_fits_the_time_limit(place):
    command = "git commit -m '" + "some words (of a message) here\n" * 3300 + "'"
    began = time.process_time()
    assert answer(git_flows.commit_on_main, "Bash", {"command": command}, place / "work") == "passed"
    assert time.process_time() - began < flows.SECONDS


@pytest.mark.parametrize("text", [
    "a 'b c'\"d $(e 'f')\" g", 'x "a\\"b\\\\" y', "x 'a\\' y", "'' \"\" z", "a'b'\"c\"d", "'a\nb' ; c", 'x "it\'s" \'say "no"\'', "'open", '"open\\'])
def test_quotes_are_read_as_shlex_reads_them(text):
    lex = shlex.shlex(text, posix=True, punctuation_chars=commandline.PUNCTUATION)
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    try:
        want = list(lex)
    except ValueError:
        want = None
    got = commandline._tokens(text)
    assert (got and list(got[0])) == (want and [p for t in want for p in commandline.split_punctuation(t)])


def test_without_words_no_body_is_held(place):
    assert answer(pr_flows.body, "Bash", {"command": "gh pr create -t x --body y"}, place / "work") == "none"


def test_a_repository_that_works_on_its_main_branch(place):
    assert answer(git_flows.commit_on_main, "Bash", {"command": "git commit -m x"}, place / "main",
                  {"direct": ["example-org/*"]}) == "passed"


@pytest.mark.parametrize("entry, body, want", [
    ("Before 3 ms, after 2 ms, memory the same.\n", "y", "passed"),
    ("Nothing measured here.\n", "y", "held"),
    (None, "y", "held"),
])
def test_an_entry_that_the_branch_adds_counts_like_the_body(entry, body, want, tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "remote", "add", "origin", GITHUB)
    (tmp_path / "entries").mkdir()
    (tmp_path / "entries" / "old.md").write_text("before after memory\n")  # not added by the branch
    git(tmp_path, "add", "entries")
    git(tmp_path, "commit", "-q", "-m", "a")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(tmp_path, "checkout", "-q", "-b", "feat/a")
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "a.py").write_text("a = 1\n")
    git(tmp_path, "add", "hooks")
    if entry:
        (tmp_path / "entries" / "new.md").write_text(entry)
        git(tmp_path, "add", "entries/new.md")
    git(tmp_path, "commit", "-q", "-m", "b")
    got = answer(pr_flows.body, "Bash", {"command": f"gh pr create -t x --body {body}"}, tmp_path,
                 {**COST, "entries": ["entries/*.md"]})
    assert got == want


def test_an_older_base_and_a_commit_on_the_same_line(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "remote", "add", "origin", GITHUB)
    (tmp_path / "a.txt").write_text("a\n")
    git(tmp_path, "add", "a.txt")
    git(tmp_path, "commit", "-q", "-m", "a")
    git(tmp_path, "update-ref", "refs/remotes/origin/master", "HEAD")  # left behind
    (tmp_path / "entries").mkdir()
    (tmp_path / "entries" / "old.md").write_text("before after memory\n")
    git(tmp_path, "add", "entries")
    git(tmp_path, "commit", "-q", "-m", "b")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    settings = {"words": COST["words"], "entries": ["entries/*.md"]}
    ask = lambda command: answer(pr_flows.body, "Bash", {"command": command}, tmp_path, settings)
    assert ask("gh pr create -t x --body y") == "held"
    assert ask("git commit -qm n && gh pr create -t x --body y") == "held"
    assert ask("echo x > entries/next.md && git add entries && git commit -qm n && gh pr create -t x --body y") == "passed"
    (tmp_path / "entries" / "next.md").write_text("Measured: none.\n")
    assert ask("git add entries && git commit -qm n && gh pr create -t x --body y") == "held"
    (tmp_path / "entries" / "next.md").write_text("before after memory\n")
    assert ask("git add entries && git commit -qm n && gh pr create -t x --body y") == "passed"
    (tmp_path / "entries" / "next.md").write_text("Cost per run: none.\n")
    settings["instead"] = "^Cost"
    assert ask("git add entries && git commit -qm 'see entries/none.md' && gh pr create -t x --body y") == "held"
    settings["instead"] = ["(?m)^Cost per run"]
    assert ask("git add entries && git commit -qm n && gh pr create -t x --body y") == "passed"


def test_a_repaired_entry_and_one_the_line_writes(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "remote", "add", "origin", GITHUB)
    (tmp_path / "a.txt").write_text("a\n")
    git(tmp_path, "add", "a.txt")
    git(tmp_path, "commit", "-q", "-m", "a")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(tmp_path, "checkout", "-q", "-b", "feat/a")
    (tmp_path / "entries").mkdir()
    (tmp_path / "entries" / "a b.md").write_text("thin\n")
    git(tmp_path, "add", "entries")
    git(tmp_path, "commit", "-q", "-m", "b")
    settings = {"words": COST["words"], "entries": ["entries/*.md"]}
    ask = lambda command: answer(pr_flows.body, "Bash", {"command": command}, tmp_path, settings)
    line = "git commit -qam n && gh pr create -t x --body y"
    assert ask(line) == "held"
    assert ask(f"cat entries/n.md; echo see entries/n.md && {line}") == "held"
    for write in ("echo before after memory > 'entries/a b.md'", "cd entries && echo x >> n.md && cd ..",
                  "echo x > ./entries/n.md", f"echo x | tee {tmp_path}/entries/n.md",
                  "F=entries/n.md; echo x > $F", "cp /tmp/draft entries/n.md", "sed -i '' s/a/b/ entries/n.md",
                  "python3 write.py entries/n.md", "python3 - <<'E'\nopen('entries/n.md', 'w')\nE\n",
                  "cp /tmp/n.md entries/ && git add -A", "mv /tmp/n.md entries", "cp /tmp/a.txt /tmp/n.md entries/",
                  "cd entries && cp /tmp/n.md . && cd ..", "F=/tmp/n.md; D=entries; cp $F $D/",
                  "python3 -c \"open('entries/n.md', 'w').write('x')\" && git add -A",
                  "cd entries && python3 -c \"open('n.md', 'w').write('x')\" && cd ..",
                  "cp /tmp/n.md entries/n.md", "cp /tmp/n.md entries", "cp -p /tmp/n.md entries/",
                  "mv -- /tmp/n.md entries/", "cp /tmp/*.md entries/"):
        assert ask(f"{write} && {line}") == "passed", write
    for other in ("cp /tmp/n.txt entries/", "cp /tmp/n.md /tmp/entries/", "cp -r entries /tmp/b", "mkdir -p entries",
                  "python3 -c \"print(open('entries/n.md').read())\"", "python3 -c \"open('/tmp/entries/n.md', 'w')\"",
                  "python3 -c \"open('entries/n.txt', 'w')\"", "cp /tmp/n.md entries/x.txt",
                  "mv /tmp/n.md entries/x.txt", "cp -p /tmp/n.md entries/x.txt", "mv -- /tmp/n.md entries/x.txt",
                  "cp /tmp/n.md entries/x", "mv /tmp/n.md entries/x", "cd entries && cp /tmp/n.md x.txt && cd .."):
        assert ask(f"{other} && {line}") == "held", other
    path, write = "Path('entries/n.md')", "open('entries/n.md', 'w').write('x')"
    codes = {"import os; os.remove('entries/n.md')": "held", "import os; os.unlink('entries/n.md')": "held",
             "from os import remove; remove('entries/n.md')": "held",
             "import os; os.chmod('entries/n.md', 0o644)": "held",
             f"from pathlib import Path; {path}.unlink()": "held",
             f"from pathlib import Path; p = {path}; p.chmod(420)": "held",
             f"from pathlib import Path; {path}.touch()": "held",
             "import shutil; shutil.rmtree('entries/n.md')": "held",
             "import os; os.remove('entries/n.md'); open('/tmp/a', 'w')": "held",
             "import os; os.rename('entries/n.md', '/tmp/a')": "held",
             "import os; os.replace('entries/n.md', '/tmp/a')": "held",
             "import shutil; shutil.move('entries/n.md', '/tmp/a')": "held",
             f"from pathlib import Path; {path}.rename('/tmp/a')": "held",
             "import os; os.symlink('/tmp/x', 'entries/n.md')": "held",
             "import os; os.link('/tmp/x', 'entries/n.md')": "held",
             f"from pathlib import Path; {path}.symlink_to('/tmp/x')": "held",
             f"from pathlib import Path; {path}.hardlink_to('/tmp/x')": "held",
             write: "passed", "open('entries/n.md', 'a').write('x')": "passed",
             "open('entries/n.md', 'w').write('a'.replace('a', 'b'))": "passed",
             f"import os; os.remove('entries/n.md'); {write}": "passed",
             f"import os; os.makedirs('entries'); {write}": "passed",
             f"from pathlib import Path; {path}.write_text('x')": "passed", "open('entries/remove.md', 'w')": "passed",
             "import shutil; shutil.copy('/tmp/a', 'entries/n.md')": "passed"}
    wrong = {code: said for code, due in codes.items() if (said := ask(f'python3 -c "{code}" && {line}')) != due}
    assert wrong == {}
    assert ask(f"""node -e "fs.unlinkSync('entries/n.md')" && {line}""") == "held"
    for call in ("renameSync('entries/n.md', '/tmp/a')", "symlinkSync('/tmp/x', 'entries/n.md')",
                 "linkSync('/tmp/x', 'entries/n.md')"):
        assert ask(f"""node -e "fs.{call}" && {line}""") == "held", call
    assert ask(f"""cd entries && python3 -c "open('$U/n.md', 'w')" && cd .. && {line}""") == "held"
    assert ask(f"""node -e "fs.writeFileSync('entries/n.md', 'x')" && {line}""") == "passed"
    (tmp_path / "entries" / "a b.md").write_text("before after memory\n")
    assert ask(line) == "passed"
    assert ask("gh pr create -t x --body y") == "held"  # repaired and not committed
