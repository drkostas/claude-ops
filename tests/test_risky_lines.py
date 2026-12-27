"""risky-lines names the lines of a change that delete, publish or sign in. Each rule has a near case that stays quiet."""
import json
import re
import subprocess

import pytest

from claude_ops import cli
from claude_ops import risky_lines as rl


def every(text):
    return range(1, len(text.splitlines()) + 1)


def loses(path, text, at=None):
    return [(x.at, x.why) for x in rl.losses(path, text, every(text) if at is None else at)]


def opens(path, text, at=None, removed=(), also=None):
    return [(x.at, x.kind) for x in rl.doors(path, text, every(text) if at is None else at, removed, also)]


@pytest.mark.parametrize("text, found", [
    ("import shutil\ndef clear(folder):\n    shutil.rmtree(folder)\n", [(3, "deletes a file")]),
    ("def clear(p):\n    p.unlink(missing_ok=True)\n", [(2, "deletes a file")]),
    ("import os\nKEPT = '/srv/app/data'\nos.remove(KEPT)\n", [(3, "deletes a file")]),
    ("run(['git', 'push', '--force', 'origin', 'main'])\n", [(1, "runs git")]),
    ("def back(git):\n    git('reset', '--hard', 'HEAD~1')\n", [(2, "runs git")]),
    ("def drop(name):\n    run(['dropdb', name])\n", [(2, "runs dropdb")]),
    ("def drop(name):\n    run([f'{BIN}/dropdb', '--if-exists', name])\n", [(2, "runs dropdb")]),
    ("def clear(c):\n    c.execute('DELETE FROM message WHERE id = 1')\n", [(2, "deletes rows")]),
    ("import urllib.request as u\nu.Request('https://example.org/x', method='DELETE')\n", [(2, "sends DELETE")]),
], ids=["folder", "file", "a name of its own path", "force push", "reset", "database", "a program in a named folder", "rows", "request"])
def test_python_that_loses_something_is_found(text, found):
    assert loses("app.py", text) == found


@pytest.mark.parametrize("text", [
    "import shutil, tempfile\ndef f():\n    d = tempfile.mkdtemp()\n    shutil.rmtree(d)\n",
    "import tempfile\ndef f():\n    with tempfile.TemporaryDirectory() as t:\n        p = t + '/x'\n        q = p\n        q.unlink()\n",
    "import os\nLOCK = '/var/run/app.lock'\nos.remove(LOCK)\n",
    "run(['git', 'push', '--force-with-lease', 'origin', 'topic'])\n",
    "run(['git', 'push', 'origin', 'main'])\n",
    "run(['git', 'reset', '--soft', 'HEAD~1'])\n",
    "run(['dropdb', '--if-exists', 'app_test'])\n",
    "ap.add_argument('--force', help='git push --force')\n",
    "print('rm -rf is never run here', 'git push --force')\n",
    "c.execute('DELETE FROM pg_temp.seen')\n",
    "c.execute('SELECT deleted FROM message')\n",
    "WORDS = ('unlink', 'rmtree', 'truncate')\n",
    "T = (f'{x} rm it', 'y')\n",
    "def removed(items):\n    items.remove(3)\n",
], ids=["temporary folder", "through two names", "lock", "with lease", "push", "soft reset", "test database", "an option",
        "printed", "temporary table", "a column", "a list of words", "a sentence with rm", "a list's own remove"])
def test_python_that_loses_nothing_stays_quiet(text):
    assert loses("app.py", text) == []


TEMPORARY = "import os, shutil, subprocess, tempfile\nDATA = '/srv/app/data'\nt = tempfile.mkdtemp()\n"


@pytest.mark.parametrize("line, found", [
    ("subprocess.run(['git', '-C', t, 'push', '--force', 'origin', 'main'])", "runs git"),
    ("subprocess.run(['git', '-C', t, 'branch', '-D', 'topic'])", "runs git"),
    ("subprocess.run(['git', '-C', t, 'update-ref', '-d', 'refs/heads/topic'])", "runs git"),
    ("subprocess.run(['rm', '-rf', t, DATA])", "runs rm"),
    ("subprocess.run(f'rm -rf {t} {DATA}', shell=True)", "runs rm"),
    ("subprocess.run(f'rm -rf {t} && rm -rf {DATA}', shell=True)", "runs rm"),
    ("for p in (t, DATA):\n    shutil.rmtree(p)", "deletes a file"),
    ("shutil.rmtree(t if quick else DATA)", "deletes a file"),
    ("os.remove(self.lock)", "deletes a file"),
    ("shutil.rmtree(DATA + '/tmp/x')", "deletes a file"),
    ("shutil.rmtree(f'{DATA}/tmp/x')", "deletes a file"),
    ("subprocess.run(['gh', 'api', '-X', 'DELETE', 'repos/a/b', '--input', '/tmp/x.json'])", "runs gh"),
    ("subprocess.run(['dropdb', '-h', '/tmp', 'app'])", "runs dropdb"),
    ("subprocess.run(['dropdb', '--maintenance-db=app_test', 'app'])", "runs dropdb"),
    ("subprocess.run(['psql', 'app', '-c', 'DROP TABLE message'])", "deletes rows"),
    ("c.execute('DROP TABLE IF EXISTS message')", "deletes rows"),
    ("c.execute('ALTER TABLE message DROP COLUMN body')", "deletes rows"),
    ("psql('app', f'DROP SCHEMA IF EXISTS {gone} CASCADE;')", "deletes rows"),
    ("run_sql('DELETE FROM message')", "deletes rows"),
    # a temporary name decides nothing behind another folder
    ("for n in os.listdir(t):\n    shutil.rmtree(os.path.join(DATA, n))", "deletes a file"),
    ("new = Path(t)\nshutil.rmtree(DATA / new.name)", "deletes a file"),
    ("shutil.rmtree(os.environ.get('DATA', '/srv/app'))", "deletes a file"),
    ("shutil.rmtree(moved(DATA, t))", "deletes a file"),
    ("os.remove(DATA.removesuffix('.part'))", "deletes a file"),
    ("shutil.rmtree('/tmp/../srv/data')", "deletes a file"),
    # the program, the command or the statement stands in a name
    ("subprocess.run([GIT, '-C', DATA, 'push', '--force', 'origin', 'main'])", "runs git"),
    ("subprocess.run([self.git, 'reset', '--hard'])", "runs git"),
    ("subprocess.run([str(BIN / 'dropdb'), 'app'])", "runs dropdb"),
    ("cmd = 'rm -rf /srv/app/data'\nsubprocess.run(cmd, shell=True)", "runs rm"),
    ("Q = 'DELETE FROM message'\nc.execute(Q)", "deletes rows"),
    ("c.execute(text('DELETE FROM message'))", "deletes rows"),
    ("c.execute('-- old ones\\nDELETE FROM message')", "deletes rows"),
    ("asyncio.to_thread(shutil.rmtree, DATA)", "deletes a file"),
    ("pool.submit(os.remove, DATA)", "deletes a file"),
    ("pool.submit(Path(DATA).unlink)", "deletes a file"),
    ("Thread(target=shutil.rmtree, args=(DATA,)).start()", "deletes a file"),
    ("subprocess.run(['git', 'push', 'origin', '+main'])", "runs git"),
    # near ones that lose only what the program made
    ("for n in os.listdir(DATA):\n    shutil.rmtree(os.path.join(t, n))", None),
    ("new = Path(t) / 'x'\nshutil.rmtree(new.resolve())", None),
    ("shutil.rmtree(Path(os.environ.get('WORK', '/tmp/x')) / 'slot')", None),
    ("from pathlib import Path as P\nd = P(t).resolve()\nshutil.rmtree(d)", None),
    ("shutil.rmtree(prepared(Path(t)))", None),
    ("p = Path(DATA)\nos.remove(p.with_suffix('.tmp'))", None),
    ("os.remove(f'{DATA}/x.{pid}.tmp')", None),
    ("for p in sorted(Path(t).glob('*')):\n    p.unlink()", None),
    ("subprocess.run([GIT, 'push', 'origin', 'main'])", None),
    ("subprocess.run([DIGIT, 'push', '--force'])", None),
    ("CASES = [(rm, 'x', True), (git, 'push --force', 3)]", None),
    ("Q = 'SELECT 1'\nc.execute(Q)", None),
    ("asyncio.to_thread(shutil.rmtree, t)", None),
    ("atexit.register(shutil.rmtree, t, ignore_errors=True)", None),
    ("subprocess.run(['rm', '-rf', t])", None),
    ("subprocess.run(['rm', '-rf', t, os.path.join(t, 'x')])", None),
    ("subprocess.run(f'rm -rf {t}', shell=True)", None),
    ("for p in (t, t + '/x'):\n    shutil.rmtree(p)", None),
    ("subprocess.run(['git', 'worktree', 'remove', '--force', t])", None),
    ("subprocess.run(['git', '-C', t, 'reset', '--hard'])", None),
    ("subprocess.run(['psql', 'app_test', '-c', 'DROP TABLE message'])", None),
    ("c.execute('CREATE TEMP TABLE seen (id int)')\nc.execute('DROP TABLE seen')", None),
    ("c.execute('ALTER TABLE message DROP CONSTRAINT short')", None),
    ("t = DATA\nshutil.rmtree(t)", "deletes a file"),                  # t is a temporary folder too, in another line
    ("psql('app_test', 'DROP TABLE message')", None),
    ("text.find('DROP TABLE message')", None),
    ("os.replace(t + '/new', DATA)", None),
])
def test_each_target_is_asked_whether_the_program_made_it(line, found):
    assert [why for _, why in loses("app.py", TEMPORARY + line + "\n")] == ([found] if found else [])


def test_a_name_with_one_value_from_the_caller_counts():
    """The folder is temporary on one way in and anything at all on the other, so it cannot be left out."""
    text = "import shutil, tempfile\ndef f(d=None):\n    d = d or tempfile.mkdtemp()\n    shutil.rmtree({})\n"
    assert loses("app.py", text.format("d")) == [(4, "deletes a file")]
    assert loses("app.py", text.format("tempfile.mkdtemp()")) == []


def test_a_changed_text_counts_where_it_is_run():
    """The line that runs the statement did not change, and the statement it runs did."""
    text = "Q = 'DELETE FROM message'\n" + "\n" * 20 + "def clear(c):\n    c.execute(Q)\n"
    assert loses("app.py", text, [1]) == loses("app.py", text, [23]) == [(23, "deletes rows")]
    assert loses("app.py", text, [22]) == []


def test_only_the_changed_lines_count():
    text = "import shutil\ndef clear(folder):\n    shutil.rmtree(folder)\n\n\ndef other():\n    return 1\n"
    assert loses("app.py", text, [3]) == [(3, "deletes a file")]
    assert loses("app.py", text, [7]) == []


def test_a_call_over_several_lines_is_found_from_any_of_them():
    text = "def f(target):\n    run([\n        'rm', '-rf',\n        target,\n    ])\n"
    assert loses("app.py", text, [4]) == [(2, "runs rm")]


@pytest.mark.parametrize("line, found", [
    ('rm -rf "$KEEP"', "runs rm"),
    ("git push --mirror backup", "runs git"),
    ("git push origin :old-branch", "runs git"),
    ("cd repo && git clean -fdx", "runs git"),
    ("git branch -D topic", "runs git"),
    ("find \"$ROOT\" -name '*.log' -delete", "runs find"),
    ("gh release delete v1", "runs gh"),
    ("gh api --method DELETE repos/example/app/releases/1", "runs gh"),
    ("gh api -X DELETE repos/example/app/releases/1", "runs gh"),
    ("adb shell pm uninstall org.example.app", "runs adb"),
    ("security delete-generic-password -s example", "runs security"),
    ('git -C "$T" push --force origin main', "runs git"),
    ('git -C "$T" branch -D topic', "runs git"),
    ('rm -rf "$T" "$KEEP"', "runs rm"),
    ('for d in "$KEEP" "$T"; do rm -rf "$d"; done', "runs rm"),
    ('rm -rf "$BLOCK"', "runs rm"),
    ('rm -rf "$CLOCK_DIR"', "runs rm"),
    ('rm -rf "$KEEP/tmp/x"', "runs rm"),
    ("gh api -X DELETE repos/a/b --input /tmp/x.json", "runs gh"),
    ("adb shell rm -r /data/local/tmp/x", "runs adb"),
    ("dropdb -h /tmp app", "runs dropdb"),
    ('psql app -c "DROP TABLE message"', "deletes rows"),
    ('psql app -c "DELETE FROM message WHERE name = \'a_test b\'"', "deletes rows"),
    ('psql -c "DELETE FROM message"', "deletes rows"),
    ('trap \'rm -rf "$KEEP"\' EXIT', "runs rm"),
    ('for f in "$T"/*; do rm -rf "$KEEP/${f##*/}"; done', "runs rm"),
    ('rm -rf "${1:-/srv/x}"', "runs rm"),
    ('rm -rf "$KEEP/${1:-/tmp/x}"', "runs rm"),
    ("rm -rf /tmp/../srv/data", "runs rm"),
    ("printf '%s\\n' \"${old[@]}\" | xargs rm -rf", "runs rm"),
    ("find /srv -name .git -type d -exec rm -rf {} +", "runs rm"),
    ("git push origin +main", "runs git"),
    ("docker exec db rm -rf /data", "runs rm"),
    ("docker compose exec -T db rm -rf /data", "runs rm"),
    ("docker run --rm -v data:/d alpine rm -rf /d", "runs rm"),
    ("podman exec db rm -f /data/one", "runs rm"),
    ("rsync -a --delete new/ /srv/app/", "runs rsync"),
    ("rsync -a --delete-after new/ host.example.org:/srv/app/", "runs rsync"),
    ("rsync -a --del new/ \"$KEEP\"", "runs rsync"),
    ("rsync -a --delete new/ /srv/app/ --exclude /tmp/x", "runs rsync"),
    ("rsync -a --remove-source-files \"$KEEP/\" \"$T\"", "runs rsync"),
    ('B=/tmp/x; B=$HOME; D="${D:-$B}"; rm -rf "$D"', "runs rm"),
])
def test_shell_that_loses_something_is_found(line, found):
    text = f"#!/bin/bash\nKEEP=/srv/app/data BLOCK=/srv/data T=$(mktemp -d)\n{line}\n"
    assert loses("tool", text) == [(3, found)]


@pytest.mark.parametrize("line", [
    'rm -rf "$T"', 'trap \'rm -rf "$T"\' EXIT', 'rm -f "$T/one" "$T/two" 2>/dev/null', "rm -f /tmp/example/x",
    "L=/run/x.lock; rm -rf \"$L\"", "find \"$T\" -name x -delete", 'git worktree remove --force "$T/wt"', 'git -C "$T" clean -fdx',
    'for d in "$T/a" "$T/b"; do rm -rf "$d"; done', "dropdb -h /srv -p 5433 app_test", "D=app_test; dropdb \"$D\"", "mv -f a b",
    'psql app_test -c "DROP TABLE message"',
    'for f in "$KEEP"/*; do rm -rf "$T/${f##*/}"; done', "echo 'a | rm -rf /srv'", 'rm -f "${KEEP}/x.tmp"', 'W=${WORK:-/tmp/w}; rm -f "$W/ready"',
    "echo rm -rf /srv", "# rm -rf /srv", "docker rm -f web", "docker compose rm -f web",
    "docker container rm web", "docker run --rm alpine true", "docker exec db rm -f /tmp/one", "rsync -a new/ /srv/app/", 'rsync -a --delete new/ "$T/"',
    "rsync -a --deleted-names new/ /srv/app/", "git rm -r old", "git push origin main", "git branch --list", "find . -name x",
    'psql app_test -c "DELETE FROM message"', "dropdb app_test", "git commit -m x",
])
def test_shell_that_loses_nothing_stays_quiet(line):
    assert loses("tool.sh", f"#!/bin/bash\nT=$(mktemp -d)\n{line}\n") == []


def test_a_shell_name_counts_as_what_it_was_given_last():
    text = 'D=$(mktemp -d)\nrm -rf "$D"\nD=/srv/app\nrm -rf "$D"\n'
    assert loses("tool.sh", text) == [(4, "runs rm")]


@pytest.mark.parametrize("text, at", [
    ('D="${D:-$D}"\nrm -rf "$D"\n', 2),
    ('A="${A:-$B}"\nB="${B:-$A}"\nrm -rf "$A"\n', 3),
    ('B=/tmp/x\nB=$HOME\nD="${D:-$B}"\nrm -rf "$D"\n', 4),
])
def test_a_shell_name_that_leads_back_to_itself_is_named(text, at):
    assert loses("tool.sh", text) == [(at, "runs rm")]


@pytest.mark.parametrize("text, found", [
    ("d = Path(tempfile.mkdtemp())\nshutil.rmtree(d.parent)\n", "deletes a file"),
    ("d = tempfile.mkdtemp()\nshutil.rmtree(os.path.dirname(d))\n", "deletes a file"),
    ("d = Path(tempfile.mkdtemp())\nshutil.rmtree(d / '..' / 'x')\n", "deletes a file"),
    ("d = tempfile.mkdtemp()\nshutil.rmtree(os.path.join(d, '../x'))\n", "deletes a file"),
    ("d = tempfile.mkdtemp()\nshutil.rmtree(f'{d}/../x')\n", "deletes a file"),
    ("d = tempfile.mkdtemp()\nrun(['rm', '-rf', f'{d}/../x'])\n", "runs rm"),
    ("from shutil import rmtree as gone\ngone(x)\n", "deletes a file"),
    ("from os import (path,\n    remove as gone)\n\n\n\n\n\n\n\n\ngone(x)\n", "deletes a file"),
    ("import os as system\nsystem.remove(x)\n", "deletes a file"),
    ("import os\nos.system('rm -rf ' + x)\n", "runs rm"),
    ("d = Path(tempfile.mkdtemp())\nshutil.rmtree(DATA / d.name)\n", "deletes a file"),
    ("d = Path(tempfile.mkdtemp())\nos.remove(d.name)\n", "deletes a file"),
    ("import os\nos.system('rm -rf ' + folder + '/x')\n", "runs rm"),
])
def test_python_that_climbs_out_or_deletes_by_another_name_is_found(text, found):
    assert loses("tool.py", text) == [(len(text.splitlines()), found)]


@pytest.mark.parametrize("text", [
    "d = Path(tempfile.mkdtemp()) / 'a'\nshutil.rmtree(d.parent)\n",
    "d = tempfile.mkdtemp()\nshutil.rmtree(os.path.dirname(os.path.join(d, 'a')))\n",
    "d = Path('/tmp/example/a')\nshutil.rmtree(d.parent)\n",
    "from shutil import rmtree as gone\nd = tempfile.mkdtemp()\ngone(d)\n",
    "from os import path\npath.join(x)\n",
    "from os import remove as gone\nthing.gone(x)\n",
    "d = tempfile.mkdtemp()\nos.system('rm -rf ' + d)\n",
    "d = tempfile.mkdtemp()\nshutil.rmtree(d + '/a..b')\n",
    "with tempfile.NamedTemporaryFile(delete=False) as f:\n    pass\nos.unlink(f.name)\n",
])
def test_python_that_stays_inside_or_deletes_nothing_stays_quiet(text):
    assert loses("tool.py", text) == []


def test_a_statement_in_pieces_is_named_once():
    assert loses("tool.py", 'sql("DELETE FROM message WHERE id=" + WHO + " AND x")\n') == [(1, "deletes rows")]


def test_a_file_that_leads_in_circles_does_not_end_the_reading(monkeypatch):
    def circle(text, at):
        raise RecursionError
    monkeypatch.setattr(rl, "_shell_losses", circle)
    with pytest.raises(rl.CannotRead):
        rl.losses("tool.sh", "rm -rf x\n", [1])


def test_sql_and_scripts():
    assert loses("a.sql", "DELETE FROM message;\n-- DELETE FROM message;\nSELECT 'TRUNCATE me';\n") == [(1, "deletes rows")]
    assert loses("a.sql", "CREATE TRIGGER t BEFORE DELETE OR TRUNCATE ON message\nDELETE FROM pg_temp.seen;\n") == []
    assert loses("a.sql", "DELETE FROM after_hours;\n") == [(1, "deletes rows")]
    assert loses("a.sql", "DROP TABLE IF EXISTS a;\nDROP SCHEMA b CASCADE;\nALTER TABLE c\n  DROP COLUMN d;\n") == [
        (1, "deletes rows"), (2, "deletes rows"), (4, "deletes rows")]
    assert loses("a.sql", "CREATE TEMP TABLE a (x int);\nDROP TABLE a;\nDROP VIEW b;\nALTER TABLE c DROP CONSTRAINT d;\n") == []
    assert loses("a.ts", "fs.rmSync(p)\n// fs.rmSync(p)\nfetch(u, { method: 'DELETE' })\nfetch(u, { method: 'GET' })\n") == [
        (1, "deletes"), (3, "deletes")]


def test_text_files_are_not_read():
    assert loses("README.md", "rm -rf /srv\n") == [] and opens("README.md", "npm publish\n") == []


REQUEST = ("def ask(code):\n    \"\"\"trades a code\"\"\"\n    body = {'code': code}\n    limit = 5\n"
           "    return post(body, grant_type='authorization_code', timeout=limit)\n")


def test_a_line_beside_the_sign_in_request_counts():
    assert opens("mail.py", REQUEST, [4]) == [(4, rl.SIGNS_IN)]


def test_a_function_beside_it_does_not():
    text = REQUEST + "\n\ndef other():\n    return 1\n"
    assert opens("mail.py", text, [9]) == []


def test_a_long_function_is_not_one_thing():
    body = "".join(f"    x{i} = {i}\n" for i in range(rl.BLOCK_LINES))
    text = "def f():\n" + body + "    post(grant_type='refresh')\n"
    assert opens("mail.py", text, [3]) == []
    assert opens("mail.py", text, [rl.BLOCK_LINES + 2]) == [(rl.BLOCK_LINES + 2, rl.SIGNS_IN)]


def test_words_in_comments_and_docstrings_never_count():
    text = '"""trades a refresh_token"""\ndef f():\n    """npm publish"""\n    return 1  # grant_type\n'
    assert opens("mail.py", text) == []


@pytest.mark.parametrize("path, text, kind", [
    (".github/workflows/release.yml", "permissions:\n  id-token: write\n", rl.PUBLISHES),
    ("tool.sh", "npm publish --access public\n", rl.PUBLISHES),
    ("tool.py", "run(['npm', 'trust', 'github'])\n", rl.PUBLISHES),
    ("tool.sh", "gh repo edit example/app --visibility public\n", rl.PUBLISHES),
    ("page.tsx", "<input type='password' />\n", rl.SIGNS_IN),
    ("sites.json", '{"open": "https://id.example.org/oauth/start"}\n', rl.SIGNS_IN),
    ("setup.sh", "cat key.pub >> ~/.ssh/authorized_keys\n", rl.SIGNS_IN),
])
def test_a_door_is_found(path, text, kind):
    assert {k for _, k in opens(path, text)} == {kind}


@pytest.mark.parametrize("path, text", [
    (".github/workflows/test.yml", "permissions:\n  contents: read\n"),
    ("tool.sh", "npm install\n"),
    ("tool.py", "def account(name):\n    return name\n"),
    ("page.tsx", "<input type='text' />\n"),
    ("sites.json", '{"open": "https://example.org/start"}\n'),
    ("package-lock.json", '{"resolved": "https://example.org/oauth/-/oauth-1.0.tgz"}\n'),
])
def test_an_ordinary_line_opens_no_door(path, text):
    assert opens(path, text) == []


def test_any_changed_line_of_a_publishing_workflow_counts():
    text = "on: push\npermissions:\n  id-token: write\nenv:\n  COLOR: 1\n"
    assert opens(".github/workflows/release.yml", text, [5]) == [(5, rl.PUBLISHES)]
    assert opens(".github/workflows/release.yml", text, [], ["on: release"]) == [(0, rl.PUBLISHES)]


def test_a_removed_line_counts():
    assert opens("mail.py", "x = 1\n", [], ["    check(csrf_token)"]) == [(0, rl.SIGNS_IN)]
    assert opens("mail.py", "x = 1\n", [], ["    # csrf_token", "    check(x)"]) == []


def test_a_pattern_of_your_own():
    text = "def f():\n    type_password(1)\n"
    assert opens("mail.py", text) == []
    assert opens("mail.py", text, [2], also={rl.SIGNS_IN: re.compile("type_password")}) == [(2, rl.SIGNS_IN)]
    assert opens("mail.py", REQUEST, [4], also={rl.SIGNS_IN: re.compile("type_password")}) == [(4, rl.SIGNS_IN)]


# ---------------------------------------------------------------------------------------------------------
# over a repository


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.org", "-c", "user.name=t", *a],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "old.py").write_text("import shutil\ndef clear(d):\n    shutil.rmtree(d)\n")
    (r / "gone.sh").write_text("npm publish\n")
    git(r, "add", ".")
    git(r, "commit", "-qm", "first")
    git(r, "checkout", "-qb", "topic")
    (r / "old.py").write_text("import shutil\ndef clear(d):\n    shutil.rmtree(d)\n\n\ndef two():\n    return 2\n")
    (r / "new file.sh").write_text('rm -rf "$1"\n')
    (r / "gone.sh").unlink()
    git(r, "add", "-A")
    git(r, "commit", "-qm", "second")
    return r


def test_a_change_is_read_from_git(repo):
    r = rl.risky_lines("main", "topic", repo=repo)
    assert sorted((x.kind, x.file, x.at) for x in r.found) == [(rl.LOSES, "new file.sh", 1), (rl.PUBLISHES, "gone.sh", 0)]
    assert (r.readable, r.unknown, r.files_read, r.head) == (True, [], 3, git(repo, "rev-parse", "topic"))


def test_work_that_reached_the_base_meanwhile_is_not_the_changes(repo):
    git(repo, "checkout", "-q", "main")
    (repo / "theirs.sh").write_text("npm publish\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "theirs")
    assert "theirs.sh" not in {x.file for x in rl.risky_lines("main", "topic", repo=repo).found}


def test_python_that_does_not_parse_is_unknown_and_the_rest_is_read(repo):
    (repo / "broken.py").write_text("def f(:\n    shutil.rmtree(x)\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "broken")
    r = rl.risky_lines("main", repo=repo)
    assert len(r.unknown) == 1 and r.unknown[0].startswith("broken.py ")
    assert (rl.LOSES, "new file.sh") in {(x.kind, x.file) for x in r.found}


@pytest.mark.parametrize("base, head", [("nowhere", "topic"), ("main", "nowhere"), ("main", "--all"), ("", "topic")])
def test_a_commit_git_cannot_read_is_unknown_and_never_nothing_found(repo, base, head):
    r = rl.risky_lines(base, head, repo=repo)
    assert not r.readable and r.unknown and not r.found
    assert rl.said(r).startswith("unknown: ")


def test_a_line_that_reads_like_a_header_is_a_line(repo):
    (repo / "a.sql").write_text("-- x\n++ y\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "one")
    (repo / "a.sql").write_text("DELETE FROM message;\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "two")
    r = rl.risky_lines("HEAD~1", repo=repo)
    assert [(x.file, x.at) for x in r.found] == [("a.sql", 1)]


def test_the_command(repo, capsys):
    assert cli.main(["risky-lines", "main", "topic", "--repo", str(repo)]) == 0
    text = capsys.readouterr().out
    assert "new file.sh:1 deletes something for good. Runs rm." in text
    assert "gone.sh:removed decides who may publish." in text
    assert cli.main(["risky-lines", "main", "topic", "--repo", str(repo), "--json"]) == 0
    assert {x["file"] for x in json.loads(capsys.readouterr().out)["found"]} == {"new file.sh", "gone.sh"}
    assert cli.main(["risky-lines", "topic", "topic", "--repo", str(repo)]) == 0
    assert capsys.readouterr().out == ("No line of this change deletes something for good, publishes or decides who signs in "
                                       "(0 files read).\n")


def test_a_removed_option_is_no_comment():
    assert [f.kind for f in rl.doors("x.sh", "#!/bin/bash\n", [], ["  --visibility private \\"])] == [f.kind for f in rl.doors(
        "x.sh", "#!/bin/bash\n", [], ["gh repo edit --visibility private"])] == ["publishes"]
    assert rl.doors("x.sql", "", [], ["-- gh repo edit --visibility private"]) == []


def test_a_path_in_quotes_is_the_same_path():
    diff = '--- "a \\"b\\"\\t.py"\n+++ "a \\"b\\"\\t.py"\n@@ -0,0 +1 @@\n+x\n'
    assert rl.added_and_removed(diff) == {'a "b"\t.py': ([1], [])}
