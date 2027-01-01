"""The no-way-back hook: an act nobody can undo is refused with the way that can be, and near misses go through.

Everything here is invented. No command is run, the folders live in the test's own place, and the repositories have a
remote nobody ever calls: a branch is known to be there by the note that git keeps of it."""
import json
import subprocess
import time
import sys

import pytest

from claude_ops.hooks import no_way_back as hook

URL = "https://github.com/example-org/service.git"


def git(folder, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=folder, check=True, capture_output=True)


def repo(folder, url=URL, known=("main", "feat/x")):
    """A repository on main. `known` are the branches git has seen on its remote."""
    folder.mkdir(parents=True)
    git(folder, "init", "-q", "-b", "main")
    git(folder, "commit", "-q", "--allow-empty", "-m", "a")
    git(folder, "branch", "feat/x")
    git(folder, "remote", "add", "origin", url)
    for b in known:
        git(folder, "update-ref", f"refs/remotes/origin/{b}", "HEAD")
        git(folder, "config", f"branch.{b}.remote", "origin")
        git(folder, "config", f"branch.{b}.merge", f"refs/heads/{b}")
    return folder


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    h = tmp_path_factory.mktemp("home").resolve()
    for d in ("papers/tax/2024", "saved/monday", "code/site/build", "code/site/.git", "trees/fix-1", "trees/plain", "talks/a/notes", "tmp/x"):
        (h / d).mkdir(parents=True)
    (h / "trees/fix-1/.git").write_text("gitdir: /elsewhere\n")
    for f in ("papers/lease.pdf", "talks/a/one.jsonl", "talks/a/notes/n.md", "code/site/a.txt", "drop.sql"):
        (h / f).write_text("DROP TABLE event;\n" if f == "drop.sql" else "x\n")
    (h / "link").symlink_to(h / "papers")
    (h / "tmp/to-papers").symlink_to(h / "papers")
    # what stood in a kept folder once, and is behind a link in it since
    for d in ("disk/letters/2023", "disk/oldsite/build", "disk/oldsite/.git", "disk/fix-2/.git", "disk/pile/x"):
        (h / d).mkdir(parents=True)
    (h / "disk/scan.pdf").write_text("x\n")
    for link, to in (("papers/letters", "disk/letters"), ("papers/scan.pdf", "disk/scan.pdf"), ("papers/up", ""), ("code/oldsite", "disk/oldsite"),
                     ("trees/fix-2", "disk/fix-2"), ("trees/pile", "disk/pile")):
        (h / link).symlink_to(h / to)
    (h / "tmp/around").mkdir()
    repo(h / "tmp/around/outer")
    (h / "tmp/around/outer/inner").mkdir()
    repo(h / "code/service")
    repo(h / "code/new", known=())
    repo(h / "tmp/trial", url=str(h / "tmp/bare.git"))
    git(repo(h / "code/onfeature"), "checkout", "-q", "feat/x")
    return h


def settings(h):
    return {"kept": [{"path": f"{h}/papers", "keep": "all", "files": ["*"], "way": "Use the bin."},
                     {"path": f"{h}/saved", "keep": "all", "way": "Use the bin."},
                     {"path": f"{h}/code", "keep": "children", "way": "Use the bin."},
                     {"path": f"{h}/talks", "keep": "all", "files": ["*.jsonl"], "way": "Use the bin."},
                     {"path": f"{h}/trees", "keep": "checkouts", "way": "Use the program for worktrees."}],
            "databases": [{"names": ["production"], "way": "Try it on a copy."}],
            "main": {"branches": ["main", "master"], "way": "Open a pull request."},
            "force": {"way": "Push a new branch."}, "public": {"way": "Check the words first."}, "delete_repository": {"way": "Archive it."}}


def run(h, command, cwd=None, cfg=None, monkeypatch=None):
    command = command.replace("{h}", str(h))
    return hook.check({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(h / (cwd or "tmp"))}, cfg or settings(h))


@pytest.mark.parametrize("command, way", [
    ("rm -rf {h}/papers", "Use the bin."),
    ("rm -rf {h}", "Use the bin."),
    ("rm -fr {h}/papers/tax", "Use the bin."),
    ("rm --recursive --force -- {h}/papers/tax/2024/", "Use the bin."),
    ("rm {h}/papers/lease.pdf", "Use the bin."),
    ("rm -rf {h}/papers/*", "Use the bin."),
    ("cd {h} && rm -rf papers", "Use the bin."),
    ("cd {h}/papers; rm -rf tax", "Use the bin."),
    ("rm -rf ../papers", "Use the bin."),
    ("rm -rf {h}/tmp/to-papers/tax", "Use the bin."),
    ("D={h}/saved; rm -rf \"$D\"", "Use the bin."),
    ("rm -rf {h}/saved/$NOBODY_SET_THIS", "Use the bin."),
    ("for d in papers saved; do rm -rf {h}/$d; done", "Use the bin."),
    ("rm -rf {h}/{tmp/none,saved}", "Use the bin."),
    ("sudo rm -rf {h}/saved/monday", "Use the bin."),
    ("bash -c 'rm -rf {h}/saved'", "Use the bin."),
    ("bash <<'X'\nrm -rf {h}/saved\nX", "Use the bin."),
    ("out=$(rm -rf {h}/saved)", "Use the bin."),
    ("rm -rf {h}/code/site", "Use the bin."),
    ("rm -rf {h}/code/site/.git", "Use the bin."),
    ("rm -rf {h}/code/*", "Use the bin."),
    ("rm {h}/talks/a/one.jsonl", "Use the bin."),
    ("rm -rf {h}/trees/fix-1", "Use the program for worktrees."),
    ("rm -rf {h}/trees", "Use the program for worktrees."),
    ("cd $NOBODY_SET_THIS && rm -rf {h}/saved", "Use the bin."),
    ("find {h}/saved -mtime +30 -delete", "Use the bin."),
    ("find {h} -name '*.pdf' -exec rm {} +", "Use the bin."),
    ("find {h}/code -delete", "Use the bin."),
])
def test_deleting_what_is_kept_is_refused(home, command, way):
    why = run(home, command)
    assert why and why.endswith(way)


@pytest.mark.parametrize("command", [
    "rm -rf {h}/tmp/x",
    "rm -rf {h}/papersandmore",
    "rm -rf {h}/papers/nothing-of-that-name",
    "rm -rf {h}/code/site/build",
    "rm {h}/code/site/a.txt",
    "rm {h}/talks/a/notes/n.md",
    "rm -rf {h}/trees/plain",
    "rm {h}/link",
    "rm -rf {h}/link",
    "rm -rf \"$NOBODY_SET_THIS\"",
    "rm -rf $NOBODY_SET_THIS/papers",
    "cd \"$(mktemp -d)\" && rm -rf papers",
    "D=$(mktemp -d); cd $D; rm -rf saved",
    "find {h}/papers -name '*.pdf'",
    "find {h}/code -name __pycache__ -delete",
    "find {h}/tmp -delete",
    "echo 'rm -rf {h}/papers'",
    "git commit -m 'never rm -rf {h}/papers'",
    "cat > {h}/tmp/clean.sh <<'X'\nrm -rf {h}/papers\nX",
    "ls {h}/papers # rm -rf {h}/papers",
    "trash {h}/papers/tax",
    "git -C {h}/code/site worktree remove {h}/trees/fix-1",
])
def test_other_deletes_go_through(home, command):
    assert run(home, command, cwd="") is None


@pytest.mark.parametrize("command", [
    "rm -rf {h}/disk/letters",
    "rm -rf {h}/disk/letters/2023",
    "rm -rf {h}/disk",
    "rm -rf {h}/papers/letters/2023",
    "rm -rf {h}/papers/letters/",
    "rm {h}/disk/scan.pdf",
    "rm -rf {h}/disk/oldsite",
    "rm -rf {h}/code/oldsite/.git",
    "rm -rf {h}/disk/fix-2",
])
def test_a_folder_moved_behind_a_link_is_kept_as_well(home, command):
    assert run(home, command, cwd="")


@pytest.mark.parametrize("command", [
    "rm {h}/papers/letters",
    "rm -rf {h}/code/oldsite",
    "rm -rf {h}/code/oldsite/build",
    "rm -rf {h}/disk/pile",
    "rm -rf {h}/tmp/x",
])
def test_the_link_itself_and_what_lies_beside_it_go(home, command):
    assert run(home, command, cwd="") is None


@pytest.mark.parametrize("command", [
    "psql production -c 'DROP TABLE event'",
    "psql -d production -c 'drop table if exists event cascade'",
    "psql -dproduction -c 'TRUNCATE event'",
    "psql --dbname=production --command='DELETE FROM event'",
    "psql 'postgresql://me@192.0.2.5:5432/production?sslmode=require' -c 'DELETE FROM event;'",
    "psql 'host=192.0.2.5 dbname=production' -c 'DROP SCHEMA public CASCADE'",
    "PGDATABASE=production psql -c 'DROP TABLE event'",
    "export PGDATABASE=production; psql -c 'DROP TABLE event'",
    "DB=production; psql \"$DB\" -c 'DROP TABLE event'",
    "psql production <<'X'\nSELECT 1;\n-- a word WHERE in a comment\nDELETE FROM event;\nX",
    "echo 'DROP TABLE event' | psql production",
    "psql trial <<'X'\n\\c production\nDROP TABLE event;\nX",
    "psql trial <<'X'\nSELECT 1; \\connect \"production\" me\nTRUNCATE event;\nX",
    "psql trial -c '\\c dbname=production' -c 'DROP TABLE event'",
    "psql production < {h}/drop.sql",
    "psql production -f {h}/drop.sql",
    "cat {h}/drop.sql | psql production",
    "psql postgres -c 'DROP DATABASE production'",
    "dropdb --if-exists production",
    "pg_restore --clean -d production x.dump",
    "pg_restore -cd production x.dump",
    "pg_restore -c -d 'host=192.0.2.5 dbname=production' x.dump",
    "psql -XAtqc 'DROP TABLE event' production",
    "psql -U me -h 192.0.2.5 -v ON_ERROR_STOP=1 production -c 'DROP TABLE event'",
    "psql -U me \"dbname='production' user=me\" -c 'DROP TABLE event'",
    "psql \"$SERVER/production\" -c 'DROP TABLE event'",
    "psql 'postgresql://192.0.2.5/?dbname=production' -c 'DROP TABLE event'",
    "psql -U production -c 'DROP TABLE event'",
    "dropdb -f production",
    "dropdb -h 192.0.2.5 -p 5432 production",
])
def test_emptying_a_kept_database_is_refused(home, command):
    why = run(home, command)
    assert why and why.endswith("Try it on a copy.")


@pytest.mark.parametrize("command", [
    "psql production -c 'SELECT count(*) FROM event'",
    "psql production -c \"DELETE FROM event WHERE id = 3\"",
    "psql production -c \"SELECT 'DROP TABLE event'\"",
    "psql production -c 'DROP VIEW recent'",
    "psql production -c 'ALTER TABLE event DROP COLUMN x'",
    "psql production -c 'CREATE TEMP TABLE t AS SELECT 1; DROP TABLE t'",
    "psql production -c 'DROP DATABASE production_test'",
    "psql production_test -c 'DROP TABLE event'",
    "psql copy_of_production -c 'DROP TABLE event'",
    "dropdb production_test",
    "createdb production",
    "pg_restore -d production_test --clean x.dump",
    "psql -U production -d production_test -c 'DROP TABLE event'",
    "psql -d production_test -U production -c 'DROP TABLE event'",
    "psql -Uproduction --dbname production_test -c 'DROP TABLE event'",
    "psql -d production_test production -c 'DROP TABLE event'",
    "psql -d production_test -v s=production -c 'DROP TABLE event'",
    "psql --set s=production production_test -c 'DROP TABLE event'",
    "psql 'user=production dbname=production_test' -c 'DROP TABLE event'",
    "psql 'postgresql://production@192.0.2.5/production_test' -c 'DROP TABLE event'",
    "psql 'postgresql://production/production_test?application_name=production' -c 'DROP TABLE event'",
    "PGDATABASE=production psql production_test -c 'DROP TABLE event'",
    "psql -h production production_test -c 'DROP TABLE event'",
    "psql production_test -o /tmp/production -c 'DROP TABLE event'",
    "psql -d production_test -f {h}/drop.sql -L {h}/production",
    "pg_restore -c -d production_test {h}/production",
    "pg_restore -d production x.dump -t clean",
    "pg_restore -c -f out.sql production",
    "dropdb -U production production_test",
    "dropdb --maintenance-db=production production_test",
    "pg_dump production > x.sql && psql trial -c 'DROP TABLE event'",
    "grep -rn 'DROP TABLE' production",
    "psql production <<'X'\n\\c trial\nDROP TABLE event;\nX",
    "psql trial <<'X'\nSELECT '\\c production';\nDROP TABLE event;\nX",
    "psql trial <<'X'\n\\copy a from 'production'\n\\conninfo\nDROP TABLE event;\nX",
])
def test_other_sql_goes_through(home, command):
    assert run(home, command) is None


def with_writes(h):
    return {"databases": [{"names": ["production"], "writes": True, "way": "Use the tool."}]}


@pytest.mark.parametrize("command", [
    "psql production -c 'INSERT INTO event (a) VALUES (1)'",
    "psql production -c \"UPDATE event SET a = 'x' WHERE id = 3\"",
    "psql -d production -c 'DELETE FROM event WHERE id = 3'",
    "psql production <<'X'\nSELECT 1;\n\\echo next\nALTER TABLE event ADD b int;\nX",
    "psql production -c 'CREATE OR REPLACE FUNCTION f() RETURNS int LANGUAGE sql AS $$ SELECT 1 $$'",
    "psql production -c 'WITH gone AS (DELETE FROM event WHERE id = 3 RETURNING *) SELECT * FROM gone'",
    "psql production -c 'WITH a AS (SELECT 1) INSERT INTO event SELECT * FROM a'",
    "psql production -c 'COPY event FROM STDIN' < rows.csv",
    "psql production -c 'BEGIN; UPDATE event SET a = 1; ROLLBACK'",
    "echo 'GRANT ALL ON event TO me' | psql production",
    "psql trial <<'X'\n\\c production\nINSERT INTO event VALUES (1);\nX",
    "psql production -c 'DROP VIEW recent'",
    r'psql production -c "DO \$\$ BEGIN DELETE FROM event; END \$\$"',
    "psql production -c 'DO $$ BEGIN DELETE FROM event; END $$'",
    "psql production <<X\nDO \\$\\$ BEGIN DELETE FROM event; END \\$\\$;\nX",
])
def test_a_database_not_written_by_hand(home, command):
    why = run(home, command, cfg=with_writes(home))
    assert why and why.endswith("Use the tool.")


@pytest.mark.parametrize("command", [
    "psql production -c 'SELECT count(*) FROM event'",
    "psql production -c \"SELECT 'INSERT INTO event', updated FROM event\"",
    "psql production -c 'WITH a AS (SELECT updated FROM event) SELECT * FROM a'",
    "psql production <<'X'\n-- update the page later\nSELECT 1;\nX",
    "psql production <<'X'\nCREATE TEMP TABLE t ON COMMIT DROP AS SELECT 1;\nINSERT INTO t VALUES (2);\nDROP TABLE t;\nX",
    "psql production -c 'create or replace temp view x as select 1; select * from x'",
    "psql production -c \"create function pg_temp.x() returns int language sql as 'select 1'\"",
    "psql production -c 'COPY (SELECT * FROM event) TO STDOUT'",
    "psql production -c '\\copy event to rows.csv'",
    "psql production -c 'EXPLAIN SELECT 1'",
    "psql production_test -c 'INSERT INTO event VALUES (1)'",
    "grep -n 'INSERT INTO event' schema.sql; psql production -c 'SELECT 1'",
])
def test_reading_it_goes_through(home, command):
    assert run(home, command, cfg=with_writes(home)) is None


@pytest.mark.parametrize("sql", [
    "SELECT 1 \\gset\nUPDATE t SET a=1", "SELECT 1 \\g\nDELETE FROM t", "SELECT 'x' \\gexec",
    "CREATE TEMP TABLE t(a int); COPY t FROM STDIN;\n1\n\\.\nUPDATE event SET a=1;",
    "\\copy event from x.csv", "\\copy event (a, b) from 'x.csv' csv", 'COPY "My Table" FROM STDIN;',
    "CREATE TEMP TABLE t(a int); DROP TABLE t, event", "CREATE TEMP TABLE t(a int); TRUNCATE t, event",
    "DO $$ BEGIN UPDATE t SET a=1; END $$", "EXPLAIN ANALYZE UPDATE t SET a=1", "EXPLAIN (ANALYZE, BUFFERS) DELETE FROM t",
    "PREPARE q AS UPDATE t SET a=1; EXECUTE q", "SELECT * INTO newt FROM t", "WITH a AS (SELECT 1) UPDATE ONLY t x SET a=1",
    "SELECT $$it's$$; UPDATE t SET a='x'", "SELECT \"a'\"; UPDATE t SET a='b'", 'SELECT "--" ; UPDATE t SET a=1',
    "CREATE TABLE x AS SELECT * FROM pg_temp.y", "CREATE VIEW v AS SELECT pg_temp.f()", "CREATE INDEX ON event (a)",
    "DO 'BEGIN DELETE FROM e; END'", "COPY (DELETE FROM e RETURNING *) TO STDOUT", "COPY t FROM STDIN;\n1\n\\.\nDROP TABLE e",
    "DO $$ BEGIN EXECUTE 'drop table e'; END $$", r"DO \$\$ BEGIN DELETE FROM e; END \$\$", r"DO \$x\$ BEGIN DELETE FROM e; END \$x\$",
    "DO $$ DECLARE n int; BEGIN EXECUTE $q$DELETE FROM e RETURNING 1$q$ INTO n; END $$", "DO $$ DECLARE n int; BEGIN EXECUTE 'INSERT INTO e VALUES (1) RETURNING a' INTO n; END $$",
    "CREATE TEMP TABLE t(a int); ALTER TABLE t RENAME COLUMN a TO e; UPDATE e SET a=1", "SELECT 1 \\; UPDATE t SET a=1", "INSERT INTO t SELECT 1 ON CONFLICT DO NOTHING",
    "UPDATE public.event SET a=1", 'INSERT INTO "Event" VALUES (1)', "/* a /* b */ c */ DELETE FROM t", "CREATE SCHEMA x",
])
def test_every_way_to_write_is_seen(sql):
    assert hook.changing(sql)


@pytest.mark.parametrize("sql", [
    "CREATE TEMP TABLE t(a int); CREATE INDEX ON t(a); CREATE UNIQUE INDEX i ON t (a)", "SELECT 1 INTO TEMP x; INSERT INTO x VALUES (1)",
    "CREATE TEMP TABLE t(a int); WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x", "INSERT INTO pg_temp.t VALUES (1)",
    "CREATE TEMP TABLE pg_temp.t(a int); INSERT INTO t VALUES (1); DROP TABLE IF EXISTS t", "DROP FUNCTION pg_temp.f(int)",
    'SELECT "a; UPDATE b" FROM t', "SELECT E'it\\'s; UPDATE t set a=1; '", "SELECT $a$ it's $a$, 1; SELECT 'x; UPDATE t set a=1'",
    "/* /* */ ; UPDATE t SET a=1 */ SELECT 1", "\\echo done; UPDATE later", 'WITH a AS (SELECT "UPDATE x set" FROM t) SELECT 1',
    "SELECT * FROM t FOR UPDATE", "WITH a AS (SELECT 1) SELECT * FROM t FOR UPDATE OF t", "SET statement_timeout = 0; SHOW all", "DO $$ BEGIN PERFORM 1; END $$",
    "EXPLAIN UPDATE t SET a=1", "EXPLAIN ANALYZE SELECT 1", "SELECT update_x(), update_log FROM created", "\\copy (select * from t) to 'x.csv'",
    "DO $$ DECLARE n int; BEGIN RAISE NOTICE 'a'; SELECT count(*) INTO n FROM event; RAISE NOTICE '%', n; END $$",
    "DO $$ DECLARE n int; BEGIN EXECUTE format('select 1') INTO n; END $$",
    "DO $$ BEGIN CREATE TEMP TABLE t(a int); INSERT INTO t VALUES (1); DROP TABLE t; END $$",
    "CREATE TEMP TABLE t(a text); COPY t FROM STDIN CSV HEADER;\n1,don't; DROP it\n\\.\nSELECT 1",
    "CREATE TEMP TABLE t(a text); COPY t FROM STDIN WITH (FORMAT csv);\n1; DROP it\n\\.",
    "CREATE TEMP TABLE t(a int, b int);\n\\copy t(a,b) from stdin\n1; DROP it\n\\.",
    "CREATE TEMP TABLE t(a int); WITH x AS (SELECT 1) INSERT INTO t SELECT 1 ON CONFLICT (a) DO UPDATE SET b=1",
    "CREATE TEMP TABLE t(a int); CREATE INDEX i ON t(a); DROP INDEX i; ALTER TABLE t RENAME TO u; INSERT INTO u VALUES (1)",
    "DO $$ BEGIN CREATE TEMP TABLE z ON COMMIT DROP AS SELECT 1; END $$", r"DO \$\$ BEGIN PERFORM 1; END \$\$",
    "DO $$ DECLARE n int; BEGIN EXECUTE $q$SELECT 1$q$ INTO n; END $$", r"SELECT \$\$DELETE FROM e; DROP TABLE e\$\$",
    "DO $$ DECLARE r record; BEGIN FOR r IN EXECUTE 'select 1' LOOP RAISE NOTICE 'x'; END LOOP; END $$",
    "EXPLAIN (ANALYZE false) UPDATE t SET a=1", "SELECT x.into FROM x", "WITH x AS (SELECT 1 AS update, 2 AS set) SELECT x.update, x.set FROM x",
    "COPY t TO STDOUT", "BEGIN; SELECT 1; ROLLBACK", "SELECT 1 \\gset\nSELECT :x", "SELECT a::text, $1 FROM t WHERE b = 'DELETE FROM t'", "", ";;",
])
def test_every_way_to_read_goes_through(sql):
    assert hook.changing(sql) is None


@pytest.mark.parametrize("sql", ["COPY a" + " " * 60_000, "\n" * 60_000, "".join(f"$a{i}$ " for i in range(10_000)), "/*" * 20_000,
                                 "'" * 40_001, '"' * 40_001, "SELECT 1;" * 8_000, "(" * 40_000,
                                 "EXPLAIN ANALYZE " * 4_000, "PREPARE a AS " * 5_000, "\\copy " * 10_000, "\\;" * 40_000, "COPY t FROM STDIN;\n" * 4_000], ids=lambda text: text[:12])
def test_a_long_text_is_read_in_one_pass(sql):
    began = time.process_time()
    hook.changing(sql)
    assert time.process_time() - began < 3


@pytest.mark.parametrize("code", [
    "import shutil; shutil.rmtree('{h}/papers')",
    "import shutil, os\nd = '{h}/papers'\nshutil.rmtree(d, ignore_errors=True)",
    "import shutil, os\nshutil.rmtree(os.path.expanduser('~/papers'))",
    "from pathlib import Path\nPath('{h}/papers/tax/2024.pdf').unlink()",
    "import shutil; shutil.rmtree('../papers')",
    "from shutil import rmtree\nrmtree('{h}/papers')",
    "import shutil as s, os\ns.rmtree(path=os.path.join('{h}', 'papers'))",
    "from pathlib import Path\nimport shutil\nh = Path('{h}')\nshutil.rmtree(h / 'papers')",
    "import shutil\nh = '{h}'\nshutil.rmtree(f'{h}' + '/papers')",
])
def test_python_on_the_line_that_deletes_a_kept_folder_is_refused(home, code, monkeypatch):
    monkeypatch.setenv("HOME", str(home))
    (home / "papers/tax").mkdir(parents=True, exist_ok=True)
    (home / "papers/tax/2024.pdf").write_text("x")
    for command in (f'python3 -c "{code}"', f"python3 - <<'X'\n{code}\nX"):
        assert run(home, command)


@pytest.mark.parametrize("code", [
    "import shutil; shutil.rmtree('{h}/tmp/trial')",
    "import os; print(os.listdir('{h}/papers'))",
    "print('shutil.rmtree({h}/papers)')",
    "import shutil; shutil.copytree('{h}/papers', '/tmp/x')",
    "import os; os.rmdir('{h}/papers')",                            # takes only an empty folder
    "import shutil, sys; shutil.rmtree(sys.argv[1])",
    "def f(p):\n    p = p.resolve()\n    p.unlink()",
    "import shutil\nd = '{h}/papers'\nfor d in ['/tmp/a']: shutil.rmtree(d)",
    "import shutil\nd = '{h}/papers'\ndef f(d): shutil.rmtree(d)",
    "import shutil; shutil.rmtree('/a\\0b/c')",
])
def test_other_python_goes_through(home, code):
    assert run(home, f'python3 -c "{code}"') is None


@pytest.mark.parametrize("code", ["def f(p):\n    p = p.resolve()\n    p.unlink()", "a = a / 'x'; a.unlink()", "rmtree = " + "1+" * 3000 + "1"])
def test_code_that_is_hard_to_read_hides_nothing_behind_it(home, code):
    assert run(home, f"python3 - <<'X'\n{code}\nX\nrm -rf {{h}}/papers")


def test_code_in_a_folder_nobody_can_read_here(home):
    assert run(home, "cd $UNKNOWN && python3 -c \"import shutil; shutil.rmtree('papers')\"", cwd="") is None


MAIN, FORCE = "Open a pull request.", "Push a new branch."


@pytest.mark.parametrize("command, cwd, way", [
    ("git push origin main", "code/service", MAIN),
    ("git push", "code/service", MAIN),
    ("git push origin HEAD", "code/service", MAIN),
    ("git push origin feat/x:main", "code/service", MAIN),
    ("git push origin HEAD:refs/heads/main", "code/onfeature", MAIN),
    ("git push origin --delete main", "code/service", MAIN),
    ("git push origin :main", "code/service", MAIN),
    ("git push --force-with-lease origin main", "code/service", MAIN),
    (f"git push {URL} HEAD:main", "code/onfeature", MAIN),
    ("git push --all origin", "code/onfeature", MAIN),
    ("git -C {h}/code/service push -q", "tmp", MAIN),
    ("cd {h}/code/onfeature && git checkout main && git push", "tmp", MAIN),
    ("make && git push origin main && echo sent", "code/service", MAIN),
    ("git push --force origin feat/x", "code/service", FORCE),
    ("git push -fu origin feat/x", "code/service", FORCE),
    ("git push -f", "code/onfeature", FORCE),
    ("git push origin +feat/x", "code/service", FORCE),
    ("git push --force-with-lease --force origin feat/x", "code/service", FORCE),
    # a repository that the line makes is judged by the remotes that the line names
    (f"git init x && cd x && git remote add origin {URL} && git push --force origin main", "tmp", FORCE),
    (f"git init x && git -C x remote add -f up {URL} && git -C x push up +feat/x", "tmp", FORCE),
    (f"git init x && cd x && git push {URL} main", "tmp", MAIN),
    (f"git init x && cd x && git remote add origin {URL} && git pull origin main && git push origin main", "tmp", MAIN),
    (f"git clone {URL} x && cd x && git commit -am a && git push", "tmp", MAIN),
    (f"git clone --depth 1 {URL} && cd service && git push origin HEAD", "tmp", MAIN),
    (f"git clone -b feat/x {URL} x && cd x && git push -f", "tmp", FORCE),
])
def test_a_direct_and_a_forced_push_are_refused(home, command, cwd, way):
    why = run(home, command, cwd=cwd)
    assert why and why.endswith(way)


@pytest.mark.parametrize("command, cwd", [
    ("git push", "code/onfeature"),
    ("git push -u origin feat/x", "code/service"),
    ("git push origin HEAD", "code/onfeature"),
    ("git push origin HEAD:feat/main", "code/service"),
    ("git push --force-with-lease origin feat/x", "code/service"),
    ("git push --force-with-lease", "code/onfeature"),
    ("git push origin v1.0", "code/service"),
    ("git push --tags", "code/service"),
    ("git push --dry-run origin main", "code/service"),
    ("git push -u origin main", "code/new"),
    ("git push origin main", "tmp/trial"),
    ("git push --force origin main", "tmp/trial"),
    ("git checkout -b fix/y && git commit -m a && git push -u origin HEAD", "code/service"),
    ("git switch -c fix/z; git push origin HEAD", "code/service"),
    ("D=$(mktemp -d); cd $D && git init && git push origin main", "code/service"),
    ("git -C $NOBODY_SET_THIS push origin main", "code/service"),
    ("git remote add up git@example.org:example-org/new.git && git push -u up main", "code/service"),
    ("gh repo create example-org/new --private && git remote add origin git@example.org:example-org/new.git; git push -u origin main", "tmp/x"),
    ("git init -q -b main && git add a && git remote add origin git@example.org:a/new.git && git push -u origin main", "tmp/around/outer/inner"),
    ("git init {h}/tmp/around/outer/inner; git -C {h}/tmp/around/outer/inner push -u origin main", "tmp"),
    ("git init --bare b.git && git init x && cd x && git remote add origin ../b.git && git push --force origin main", "tmp"),
    ("git init --bare {h}/tmp/b.git && git clone {h}/tmp/b.git x && cd x && git push --force origin main", "tmp"),
    (f"git clone {URL} x && cd x && git checkout -b fix/y && git commit -am a && git push -u origin HEAD", "tmp"),
    (f"git clone {URL} x && cd x && git switch feat/x && git push", "tmp"),
    (f"git clone -q --branch feat/x {URL} x && cd x && git push", "tmp"),
    (f"git init x && cd x && git remote add origin {URL} && git push origin feat/x", "tmp"),
    ("git fetch origin main && git log origin/main", "code/service"),
    ("git commit -m 'git push --force origin main'", "code/service"),
])
def test_other_pushes_go_through(home, command, cwd):
    assert run(home, command, cwd=cwd) is None


@pytest.mark.parametrize("command, way", [
    ("gh repo edit example-org/service --visibility public --accept-visibility-change-consequences", "words first."),
    ("gh repo edit --visibility=public", "words first."),
    ("gh repo edit example-org/service --description 'a tool' --visibility \"public\"", "words first."),
    ("gh repo edit -h https://example.org --visibility public", "words first."),
    ("gh repo create example-org/new --description 'a --private tool' --public", "words first."),
    ("gh repo create example-org/new --public --source .", "words first."),
    ("gh api -X PATCH repos/example-org/service -f private=false", "words first."),
    ("gh api --method PATCH /repos/example-org/service -F visibility=public", "words first."),
    ("gh api repos/example-org/service -XPATCH --input - <<'X'\n{\"private\": false}\nX", "words first."),
    ("gh api user/repos -f name=new", "words first."),
    ("gh repo delete example-org/service --yes", "Archive it."),
    ("gh api -X DELETE repos/example-org/service", "Archive it."),
    ("gh api -X PUT repos/example-org/service/contents/a.md -f message=a -f content=eA==", MAIN),
    ("gh api -X PUT repos/example-org/service/contents/a.md -f branch=main -f content=eA==", MAIN),
    ("gh api -X PATCH repos/example-org/service/git/refs/heads/main -f sha=0", MAIN),
    ("gh api repos/example-org/service/merges -f base=main -f head=feat/x", MAIN),
])
def test_githubs_own_calls_are_refused(home, command, way):
    why = run(home, command)
    assert why and why.endswith(way)


@pytest.mark.parametrize("command", [
    "gh repo view example-org/service --json visibility",
    "gh repo edit example-org/service --description 'now public'",
    "gh repo edit example-org/service --visibility private",
    "gh repo edit example-org/service --description 'how to set --visibility public later'",
    "gh repo edit example-org/service -d '--visibility=public'",
    "gh repo edit example-org/service --description --visibility --homepage public",
    "gh repo create example-org/new --private --description 'made with --public in mind'",
    "gh repo create example-org/new --private --description --public",
    "gh repo create example-org/new --private --public=false",
    "gh repo create example-org/new --private",
    "gh repo list --visibility public",
    "gh repo delete --help",
    "gh api repos/example-org/service",
    "gh api -X PATCH repos/example-org/service -f description=x",
    "gh api user/repos -f name=new -F private=true",
    "gh api -X DELETE repos/example-org/service/issues/comments/5",
    "gh api repos/example-org/service/contents/a.md",
    "gh api -X PUT repos/example-org/service/contents/a.md -f branch=feat/x -f content=eA==",
    "gh api -X DELETE repos/example-org/service/git/refs/heads/feat/x",
    "gh pr create --title 'Make it public' --body x",
    "gh pr merge 5 --merge",
])
def test_githubs_other_calls_go_through(home, command):
    assert run(home, command) is None


@pytest.mark.parametrize("tool, given, refused", [
    ("mcp__github__push_files", {"branch": "main", "files": []}, True),
    ("mcp__github__delete_file", {"branch": "master", "path": "a"}, True),
    ("mcp__github__create_or_update_file", {"branch": "feat/x", "path": "a"}, False),
    ("mcp__github__create_repository", {"name": "new", "private": False}, True),
    ("mcp__github__create_repository", {"name": "new"}, True),
    ("mcp__github__create_repository", {"name": "new", "private": True}, False),
    ("mcp__github__create_branch", {"branch": "main"}, False),
])
def test_the_github_tools(home, tool, given, refused):
    assert bool(hook.check({"tool_name": tool, "tool_input": given}, settings(home))) is refused


def test_only_what_the_settings_name_is_guarded(home):
    acts = ["rm -rf {h}/papers", "dropdb production", "gh repo delete a/b", "gh repo create a/b --public"]
    assert not [a for a in acts if run(home, a, cfg={"kept": []})]
    assert not hook.check({"tool_name": "Bash", "tool_input": {"command": "git push -f origin main"}, "cwd": str(home / "code/service")}, {"kept": []})


def test_the_program_refuses_and_lets_go(home, tmp_path):
    (tmp_path / "c.json").write_text(json.dumps(settings(home)))

    def ends(command):
        call = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(home)})
        return subprocess.run([sys.executable, "-m", "claude_ops.hooks.no_way_back", "--config", str(tmp_path / "c.json")],
                              input=call, capture_output=True, text=True, check=False)
    got = ends(f"rm -rf {home}/papers")
    assert got.returncode == 2 and got.stderr.startswith("Blocked: ") and (home / "papers/tax").is_dir()
    assert ends("ls").returncode == 0
