"""The helper-acts hook: an act that belongs to the session is refused in a helper, and near misses go through.

Everything here is invented, and no command is run: the hook only judges."""
import json
import subprocess

import pytest

from claude_ops.hooks import helper_acts as hook

CFG = {"acts": [
    {"what": "sends a message", "commands": [r"^notify\.sh (?!list\b)\w", r"^python -m notes\.send\b"], "but": [r" --help\b"],
     "tools": "mcp__chat__.*", "but_tools": "mcp__chat__(?:list|read)_.*"},
    {"what": "changes the live database", "databases": ["production"], "connections": ["LIVE_DSN"],
     "commands": [r"^migrate\.sh\b"], "but": [r"\bSTAGE=test\b", r"\bPGOPTIONS=[^=]*default_transaction_read_only=on"]},
    {"what": "stops a service", "commands": [r"^launchctl bootout\b"]},
    {"what": "makes a commit", "trusted_may": True, "commands": [r"^git (?:commit|merge)(?![\w-])"], "but": [r" --dry-run\b"]},
    {"what": "opens a pull request", "trusted_may": True, "commands": [r"^gh pr create\b"], "tools": "mcp__github__create_pull_request"},
    {"what": "deletes a file", "trusted_may": True, "deletes_outside": ["{tmp}/scratch"]},
    {"what": "changes a setting", "trusted_may": True, "replaces_inside": ["{tmp}/settings"]}],
    "trusted": {"kinds": ["general-purpose"], "models": "^claude-(?:opus|fable)-"}, "way": "Write it in your last message."}


@pytest.fixture
def place(tmp_path):
    """A folder with a scratch folder, a file to lose, and a session with one helper on each of two models."""
    (tmp_path / "scratch/a").mkdir(parents=True)
    (tmp_path / "keep.txt").write_text("x\n")
    (tmp_path / "scratch/old.txt").write_text("x\n")
    folder = tmp_path / "s1/subagents"
    (folder / "workflows/wf_1").mkdir(parents=True)
    for ident, model in (("big1", "claude-opus-9-9"), ("small1", "claude-haiku-9-9"), ("workflows/wf_1/agent-flow1", "claude-fable-9")):
        name = ident if "/" in ident else f"agent-{ident}"
        lines = [{"type": "user", "message": {"content": '"model":"claude-opus-1" "assistant"'}},
                 {"type": "assistant", "message": {"model": model, "content": []}},
                 {"type": "assistant", "message": {"model": "<synthetic>", "content": []}}]
        (folder / f"{name}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines) + '{"type":"assistant","mess')
    return tmp_path


def ask(place, command=None, tool="Bash", ident="small1", kind="general-purpose", cfg=None, model=None, **given):
    payload = {"tool_name": tool, "tool_input": {"command": command} if command is not None else given, "cwd": str(place),
               "transcript_path": str(place / "s1.jsonl")}
    if ident:
        payload.update(agent_id=ident, agent_type=kind)
    if model is not None:
        payload["model"] = model
    text = json.dumps(CFG if cfg is None else cfg).replace("{tmp}", str(place))
    return hook.check(payload, json.loads(text))


REFUSED = {
    "a script by its path": "/opt/x/notify.sh send --text hi",
    "a script behind a shell": "bash /opt/x/notify.sh send --text hi",
    "a script behind options of the shell": "bash -x /opt/x/notify.sh send",
    "a script whose own option is -n": "bash /opt/x/notify.sh send -n",
    "a module": "cd /opt && PYTHONPATH=. /usr/bin/python3 -P -m notes.send hi",
    "after another command": "ls && notify.sh send hi",
    "inside a string for a shell": "bash -c 'notify.sh send hi'",
    "a line given to a shell": "echo 'notify.sh send hi' | bash",
    "a loop": "for t in a b; do notify.sh send $t; done",
    "a wrapper in front": "timeout 5 nohup notify.sh send hi",
    "a command that goes on by itself": "claude-ops detach -- notify.sh send hi",
    "a script the line writes": "cat > x.sh <<'E'\nnotify.sh send hi\nE\nbash x.sh",
    "a program that starts it": "python3 - <<'E'\nimport subprocess\nsubprocess.run(['notify.sh', 'send', 'hi'])\nE",
    "a program that starts it as a text": "python3 -c 'import os; os.system(\"notify.sh send hi\")'",
    "a statement that writes": "psql -d production -c 'update t set a=1'",
    "a statement in a here-document": "psql production <<'E'\nselect 1;\ninsert into t values (1);\nE",
    "a statement behind a pipe": "echo 'delete from t where a=1' | psql -d production",
    "a write inside a reading statement": "psql -d production -c 'with g as (delete from t returning a) select * from g'",
    "a new table from a select": "psql -d production -c 'select a into b from t'",
    "the database by its address": "psql postgresql://u@h/production -c 'create table x(a int)'",
    "the database in a variable": "PGDATABASE=production psql -c 'drop table t'",
    "dropping it": "dropdb production",
    "a statement in a program": "python3 - <<'E'\nimport psycopg\nwith psycopg.connect('dbname=production') as c:\n    c.execute('update t set a=1')\nE",
    "a statement over a known connection": "python3 - <<'E'\nfrom app import LIVE_DSN\nimport psycopg\npsycopg.connect(LIVE_DSN).execute(f'delete from {t}')\nE",
    "a migration": "./migrate.sh",
    "a service": "launchctl bootout gui/501/org.example.x",
    "a commit": "git -C /opt/x -c user.name=t commit -m 'a change'",
    "a merge": "git merge feat/x",
    "a pull request with the repository in front": "gh -R o/r pr create --title x",
    "a file": "rm keep.txt",
    "a file by a loop": "for f in keep.txt; do rm -f $f; done",
    "a file by its pattern": "rm keep.*",
    "a file nobody can name": "rm -rf \"$WHERE\"",
    "a file by find": "find . -name '*.txt' -delete",
    "the scratch folder itself": "rm -rf scratch",
    "a file whose name is piped in": "ls | xargs rm",
    "a file that find hands to a shell": "find . -type f -exec sh -c 'rm $1' _ {} \\;",
    "a file by a program": "python3 -c 'import shutil; shutil.rmtree(\"keep.txt\")'",
    "a file by a name in a program": "python3 - <<'E'\nimport os\np = 'keep.txt'\nos.remove(p)\nE",
    "a command behind xargs": "echo 5 | xargs -n 1 notify.sh send",
    "a command behind find": "find . -name x -exec notify.sh send {} +",
    "a command behind another starter": "uv run --with x python -c 'import os; os.system(\"notify.sh send hi\")'",
    "a file through pathlib": "python3 -c \"import pathlib; pathlib.Path('keep.txt').unlink()\"",
    "a file by a path that a program puts together": "python3 - <<'E'\nfrom pathlib import Path\np = Path.home() / 'zz' / 'keep.txt'\np.unlink(missing_ok=True)\nE",
    "a folder through pathlib": "python3 -c 'from pathlib import Path; Path(\"~/zz\").expanduser().rmdir()'",
    "a command in backticks inside a double quote in a word": "echo --note=\"`notify.sh send hi`\"",
    "a command in backticks": "echo \"it is `notify.sh send hi`\"",
    "an option that only the message names": "git commit -m 'explain --dry-run'",
    "a message about the help": "notify.sh send 'say what --help prints'",
    "a statement a program holds in a name": "python3 - <<'E'\nimport psycopg\nq = 'delete from t'\npsycopg.connect('dbname=production').execute(q)\nE",
    "a way out of the scratch folder": "rm scratch/../keep.txt",
}
PASSES = {
    "reading messages": "/opt/x/notify.sh list --all",
    "the help": "notify.sh send --help",
    "a text about it": "echo 'run notify.sh send hi' > scratch/plan.txt",
    "a search for it": "grep -rn 'notify.sh send' .",
    "reading the database": "psql -d production -c \"select 'update t set a=1' from t -- delete from t\"",
    "reading in a transaction": "psql -d production -c 'begin; set statement_timeout=5; explain select 1; rollback; unlisten *' -c '\\timing on'",
    "a common table": "psql -d production -c 'with g as (select 1) select * from g'",
    "another database": "psql -d try_test -c 'update t set a=1'",
    "a connection that cannot write": "PGOPTIONS='-c default_transaction_read_only=on' psql -d production -c 'create temp table x(a int)'",
    "a program that reads": "python3 - <<'E'\nfrom app import LIVE_DSN\nimport psycopg\npsycopg.connect(LIVE_DSN).execute('select 1')\nE",
    "a program that edits such a program": "python3 - <<'E'\ns = open('a.py').read()\nopen('a.py', 'w').write(s.replace('LIVE_DSN', "
                                          "\"execute('delete from t')\"))\nE",
    "a program that puts its statement together": "python3 - <<'E'\nimport subprocess\nsubprocess.run(['psql', '-d', 'production', '-c', q])\nE",
    "a migration of a copy": "STAGE=test ./migrate.sh",
    "a migration of a copy, set before": "export STAGE=test; ./migrate.sh",
    "looking at a service": "launchctl print gui/501/org.example.x",
    "a word of git that begins the same": "git merge-base --is-ancestor a b",
    "a commit that is only tried": "git commit --dry-run",
    "reading git": "git status && git log --grep=commit",
    "a program with the same beginning": "git-commit-count",
    "a pull request": "gh pr view 5 -R o/r",
    "a file in the scratch folder": "rm -rf scratch/a scratch/old.txt",
    "a file in the scratch folder by its pattern": "rm -f scratch/*.txt scratch/none-*",
    "a file whose end is not known": "rm -f scratch/a/$NAME",
    "a text with backticks": "echo 'run `notify.sh send hi` for it' > scratch/plan.txt",
    "a text with backticks whose quote begins inside a word": "git log --grep='`notify.sh send hi`'",
    "a file of the scratch folder through pathlib": "python3 -c 'from pathlib import Path; (Path(\"scratch\") / \"old.txt\").unlink()'",
    "a path that a program is given": "python3 -c 'import sys; from pathlib import Path; Path(sys.argv[1]).exists(); print(Path(\"keep.txt\").read_text())'",
    "a text with backticks in a document": "cat > scratch/plan.md <<'E'\nrun `notify.sh send hi`\nE",
    "a text with backticks behind a backslash": "echo \"run \\`notify.sh send hi\\` for it\"",
    "a file of the scratch folder by a program": "python3 -c 'import os; os.remove(\"scratch/old.txt\")'",
    "a list that loses a text": "python3 -c 'names = [\"keep.txt\"]; names.remove(\"keep.txt\")'",
    "a script that is only checked for mistakes": "bash -n /opt/x/notify.sh send; /bin/zsh -xn notify.sh send",
    "reading behind xargs": "ls | xargs grep -l send",
    "finding files and reading them": "find . -name '*.txt' -exec cat {} +",
    "finding files": "find . -name '*.txt'",
}


@pytest.mark.parametrize("name", REFUSED)
def test_a_helper_is_refused(name, place):
    why = ask(place, REFUSED[name])
    assert why and why.startswith("this ") and why.endswith("Write it in your last message.")


@pytest.mark.parametrize("name", PASSES)
def test_a_near_miss_goes_through(name, place):
    assert ask(place, PASSES[name]) is None


@pytest.mark.parametrize("name", REFUSED)
def test_the_session_itself_is_never_judged(name, place):
    assert ask(place, REFUSED[name], ident="") is None
    assert ask(place, REFUSED[name], ident="", cfg={"acts": 5}) is None


def test_a_tool_is_judged_by_its_whole_name(place):
    assert ask(place, tool="mcp__chat__send")
    assert ask(place, tool="mcp__chat__list_rooms") is None
    assert ask(place, tool="mcp__chat__list") and ask(place, tool="mcp__chats__send") is None
    assert ask(place, tool="Write", file_path="/x") is None


KEPT = ["echo x > settings/a.json", "cd settings && cp ../keep.txt a.json", "cp -t settings keep.txt", "mv settings/a.json /tmp/",
        "mv keep.txt settings/", "ln -sf /x settings/a.json", "echo x | tee -a settings/a.json", "sed -i '' s/a/b/ settings/a.json",
        "S=settings; install -m 600 keep.txt $S/a.json", "for f in a b; do cp $f settings/$f; done", "curl -s https://example.org -o settings/a.json",
        "dd if=/dev/null of=settings/a.json", "touch settings/a.json", "bash -c 'echo x > settings/a.json'",
        "python3 -c 'open(\"settings/a.json\", \"w\").write(\"x\")'", "python3 -c 'import os; os.replace(\"x\", \"settings/a.json\")'",
        "python3 -c 'from pathlib import Path; (Path.cwd() / \"settings\" / \"a.json\").write_text(\"x\")'",
        "python3 -c 'from pathlib import Path; p = Path.cwd() / \"settings/a.json\"; open(p, \"w\").write(\"x\")'",
        "python3 -c 'from pathlib import Path; (Path.cwd() / \"settings/a.json\").open(\"a\")'",
        "curl -so settings/a.json https://example.org", "curl -sSLosettings/a.json https://example.org", "wget -qO settings/a.json https://example.org",
        "cd settings && curl -sO https://example.org/a.json", "plutil -replace a -string b settings/a.plist", "tar -xzf x.tgz -C settings",
        "tar xzf x.tgz -C settings", "cd settings && tar -xf ../x.tar", "unzip -qo x.zip -d settings", "chmod 600 settings/a.json"]
LEFT = ["cp settings/a.json scratch/b.json", "cp -R settings /tmp/zz", "cat settings/a.json > scratch/b.json", "sed -n 1p settings/a.json",
        "ln -s settings/a.json", "grep x settings/a.json 2>/dev/null", "echo 'x > settings/a.json'", "echo x > settings-of-mine.json",
        "T=$(mktemp -d); cp keep.txt $T/a.json", "python3 -c 'print(open(\"settings/a.json\").read())'",
        "python3 -c 'from pathlib import Path; print((Path.cwd() / \"settings/a.json\").read_text(), open(Path.cwd() / \"settings/a.json\"))'",
        "curl -s -H settings/a.json https://example.org", "curl -sHosettings/a.json https://example.org", "curl -so scratch/a.json -d @settings/a.json https://example.org",
        "plutil -p settings/a.plist", "tar -czf scratch/x.tgz -C settings .", "tar -tzf settings/x.tgz", "unzip -l settings/x.zip", "unzip settings/x.zip -d scratch"]


def test_a_file_in_a_kept_folder_is_not_replaced(place):
    (place / "settings").mkdir()
    for line in KEPT:
        assert "changes a setting" in (ask(place, line) or ""), line
        assert ask(place, line, ident="big1") is None and ask(place, line, ident="") is None, line
    for line in LEFT:
        assert ask(place, line) is None, line


def test_the_tools_that_change_a_file_are_read_too(place):
    (place / "settings").mkdir()
    for tool, field in (("Write", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"), ("NotebookEdit", "notebook_path")):
        inside, outside = str(place / "settings/new/a.json"), str(place / "settings-of-mine.json")
        assert "changes a setting" in (ask(place, tool=tool, **{field: inside}) or ""), tool
        assert "changes a setting" in (ask(place, tool=tool, **{field: "settings/a.json"}) or ""), tool
        assert ask(place, tool=tool, ident="big1", **{field: inside}) is None and ask(place, tool=tool, ident="", **{field: inside}) is None, tool
        assert ask(place, tool=tool, **{field: outside}) is None and ask(place, tool=tool, **{field: 7}) is None, tool
    assert ask(place, tool="Read", file_path=str(place / "settings/a.json")) is None


RO = "PGOPTIONS='-c default_transaction_read_only=on'"
OPENED = {"acts": [{"what": "opens the live record for writing", "trusted_may": True, "opened_to_write": ["production"], "connections": ["LIVE_DSN"]}],
          "trusted": CFG["trusted"]}


def test_a_live_database_is_opened_for_reading_only(place):
    """A function and a file can write behind words that read, so the server itself has to refuse it."""
    (place / "a.sql").write_text("select 1;\n")
    (place / "b.sql").write_text("set transaction read write;\nselect f();\n")
    code = "python3 - <<'E'\nimport psycopg\nfrom env import LIVE_DSN\n%s\nE"
    for line in ("psql -d production -c 'select f()'", "psql production -f gone.sql", "psql production < a.sql", "psql production", "psql -d production -c \"$Q\"",
                 "PGDATABASE=production psql -c 'select 1'", "psql postgresql://u@h/production -c 'select 1'", "psql -d try_test -c '\\c production'",
                 "PGOPTIONS='-c statement_timeout=5' psql -d production -c 'select 1'", "PGOPTIONS='-c default_transaction_read_only=off' psql -d production",
                 "PGOPTIONS='-c default_transaction_read_only=on -c default_transaction_read_only=off' psql -d production",
                 "PGOPTIONS='-c default_transaction_read_only=on'; psql -d production -c 'select 1'", RO + " psql -d try_test; psql -d production -c 'select 1'",
                 RO + " psql \"dbname=production options='-c statement_timeout=5'\" -c 'select 1'",
                 RO + " psql -d production -c 'set default_transaction_read_only=off' -c 'select f()'", RO + " psql -d production -c 'begin read write; select f()'",
                 RO + " psql -d production -c \"select set_config('transaction_read_only', 'off', true)\"", RO + " psql -d production -f b.sql",
                 "psql -d production -c 'set default_transaction_read_only=on; select f()'", "psql -d production -c 'set default_transaction_read_only=on'",
                 "psql -d production -c 'select f()' -c 'set default_transaction_read_only=on'", "psql -1 -d production <<'E'\nset default_transaction_read_only=on;\nselect f();\nE",
                 "psql -d production <<'E'\nselect f();\nset default_transaction_read_only=on;\nE", "psql -d production <<'E'\nset default_transaction_read_only=off;\nselect f();\nE",
                 "psql -d production <<'E'\n-- set default_transaction_read_only=on;\nselect f();\nE",
                 "psql -d try_test <<'E'\nset default_transaction_read_only=on;\n\\c production\nselect f();\nE",
                 *("psql -d production <<'E'\nset default_transaction_read_only=on;\n%s\nselect f();\nE" % lost for lost in
                   ("\\c production", "\\c -", "\\connect", "discard all;", "reset all;", "reset default_transaction_read_only;", "set default_transaction_read_only to default;")),
                 code % "import os, subprocess\nsubprocess.run(['psql', '-d', 'production', '-c', q], env={**os.environ, 'PGOPTIONS': '-c statement_timeout=5'})",
                 code % "psycopg.connect(LIVE_DSN).execute('select f()')", code % "psycopg.connect('dbname=production').execute(q)",
                 RO + " " + code % "c = psycopg.connect(LIVE_DSN)\nc.execute('set transaction read write')"):
        assert "opens the live record" in (ask(place, line, cfg=OPENED) or ""), line
        assert ask(place, line, cfg=OPENED, ident="big1") is None and ask(place, line, cfg=OPENED, ident="") is None, line
    for line in (RO + " psql -d production -c 'select f()'", RO + " psql production -f gone.sql", RO + " psql -d production -f a.sql", f"env {RO} psql production",
                 f"export {RO}; psql -d production -c 'select 1'", f"export {RO}\nfor i in 1 2; do psql -d production -c \"select $i\"; done",
                 f"PGOPTIONS='-c default_transaction_read_only=on'\nexport PGOPTIONS\npsql -d production", f"{RO} bash -c 'psql -d production -c \"select 1\"'",
                 "PGOPTIONS='-c statement_timeout=5 -c default_transaction_read_only=on' psql -d production -c 'select 1'",
                 "psql \"dbname=production options='-c default_transaction_read_only=on'\" -c 'select 1'",
                 "psql 'postgresql://h/production?options=-c%20default_transaction_read_only%3Don' -c 'select 1'",
                 "psql -d production -c 'set default_transaction_read_only=on' -c 'select f()'", "psql -d production -c 'SET default_transaction_read_only TO on;' -f a.sql",
                 *(RO + " psql -d production <<'E'\n%s\nselect f();\nE" % kept for kept in ("\\c production", "\\c -", "discard all;", "reset all;", "-- not read write")),
                 "psql -d production <<'E'\nset default_transaction_read_only=on;\nselect 1 as c; -- reset\nselect f();\nE",
                 "psql -d production <<'E'\n\\timing on\nset statement_timeout='5s';\nset default_transaction_read_only=on;\nselect f();\nE",
                 "echo 'set session characteristics as transaction read only; select f()' | psql -d production",
                 "psql -d try_test -c 'select f()'", "psql -d production_try -f a.sql", "psql --version", "pg_dump production", "grep -rn 'psql -d production' .",
                 RO + " " + code % "psycopg.connect(LIVE_DSN).execute(q)", code % "c = psycopg.connect(LIVE_DSN)\nc.read_only = True\nc.execute(q)",
                 code % "psycopg.connect('dbname=production', options='-c default_transaction_read_only=on').execute(q)",
                 code % "import os, subprocess\nsubprocess.run(['psql', '-d', 'production', '-c', q], env=dict(os.environ, PGOPTIONS='-c default_transaction_read_only=on'))",
                 code % "print(LIVE_DSN)", code % "psycopg.connect('dbname=try_test')"):
        assert ask(place, line, cfg=OPENED) is None, line


LIVE_BY_DEFAULT = {"acts": [
    {"what": "runs live code", "trusted_may": True, "imports": ["shop"], "commands": [r"^python -m shop\."],
     "but": [r"\bSTAGE=test\b", r"\bPGOPTIONS=[^=]*default_transaction_read_only=on"]},
    {"what": "prints the environment", "trusted_may": True, "commands": [r"^env(?: -0)?$", r"^printenv\b"]}],
    "trusted": CFG["trusted"], "from_session": ["STAGE"]}


def test_code_that_is_live_by_default_needs_the_variable_that_says_otherwise(place, monkeypatch):
    monkeypatch.delenv("STAGE", raising=False)
    (place / "own.py").write_text("import shop.orders\nshop.orders.send()\n")
    code = "python3 - <<'E'\n%s\nE"
    live = ["python3 -m shop.orders", "python3 -c 'from shop import orders; orders.send()'", code % "import shop", "python3 own.py",
            code % "import importlib\nimportlib.import_module('shop.orders').send()", code % "import runpy\nrunpy.run_module('shop.orders')",
            "bash -c 'python3 -m shop.orders'", "ls | xargs python3 -m shop.orders"]
    for line in live:
        for way in ("%s", "STAGE=live %s", "STAGE=test; %s", "STAGE=test true; %s", "(export STAGE=test); %s", "export STAGE=test; unset STAGE; %s",
                    "export STAGE=test; export -n STAGE; %s", "export STAGE=test; STAGE=live %s", "export STAGE=test; env -u STAGE %s",
                    "export STAGE=test; env -i PATH=/bin %s", "export OTHER=1; STAGE=test; %s", "echo STAGE=test; %s"):
            if "|" in line and way == "export STAGE=test; STAGE=live %s":
                continue                                          # there the variable stands in front of `ls`
            assert "runs live code" in (ask(place, way % line, cfg=LIVE_BY_DEFAULT) or ""), way % line
        assert ask(place, line, cfg=LIVE_BY_DEFAULT, ident="big1") is None and ask(place, line, cfg=LIVE_BY_DEFAULT, ident="") is None, line
        for way in ("export STAGE=test; %s", "STAGE=test\nexport STAGE\n%s", "set -a; STAGE=test; %s", "export STAGE=test && cd . && %s",
                    "export STAGE=test; unset OTHER; %s", "export STAGE=test; env -u OTHER %s", f"export {RO}; %s"):
            assert ask(place, way % line, cfg=LIVE_BY_DEFAULT) is None, way % line
        if "|" not in line:                                       # there the variable would stand in front of `ls`
            assert ask(place, "STAGE=test " + line, cfg=LIVE_BY_DEFAULT) is None, line
    for line in ("grep -rn 'import shop' .", "python3 -c 'import shopping'", "python3 -m shopping.x", code % "print('import shop')", code % "from . import shop",
                 "cat own.py", "python3 -m json.tool shop.json"):
        assert ask(place, line, cfg=LIVE_BY_DEFAULT) is None, line


def test_a_variable_of_the_session_counts_when_the_settings_name_it(place, monkeypatch):
    line = "python3 -m shop.orders"
    monkeypatch.setenv("STAGE", "test")
    assert ask(place, line, cfg=LIVE_BY_DEFAULT) is None and ask(place, "STAGE=test; " + line, cfg=LIVE_BY_DEFAULT) is None
    assert ask(place, 'STAGE="$STAGE" ' + line, cfg=LIVE_BY_DEFAULT) is None and ask(place, 'export STAGE="$STAGE"; ' + line, cfg=LIVE_BY_DEFAULT) is None
    for way in ("STAGE=live; %s", "STAGE=live %s", 'STAGE="$OTHER" %s', "unset STAGE; %s", "env -u STAGE %s", "env -i %s"):
        assert ask(place, way % line, cfg=LIVE_BY_DEFAULT), way
    assert ask(place, line, cfg={**LIVE_BY_DEFAULT, "from_session": []}), "a variable that the settings do not name"


def test_a_name_with_a_number_of_the_shell_is_deleted_below_a_link(place):
    (place / "link").symlink_to(place / "scratch")
    cfg = json.loads(json.dumps(CFG).replace("{tmp}/scratch", "{tmp}/link"))
    for line in ("rm {}/link/x_$$.txt", "rm {}/scratch/x_$$.txt", "rm -f {}/link/$RANDOM", "T={}/link/x_$$; rm $T", "rm {}/link/a$$/b"):
        assert ask(place, line.format(place), cfg=cfg) is None, line
    for line in ("rm {}/x_$$", "rm {}/link/$X/../../keep.txt", "rm {}/scratch/a$$/../../keep.txt", "rm {}/link", "rm $X", "rm {}/other/$X"):
        assert "deletes a file" in (ask(place, line.format(place), cfg=cfg) or ""), line


def test_a_committed_file_counts_for_what_it_imports(place, monkeypatch):
    monkeypatch.delenv("STAGE", raising=False)
    repo = place / "repo"
    repo.mkdir()
    (repo / "send.py").write_text("import subprocess\nimport shop\nsubprocess.run('notify.sh send hi', shell=True)\n")
    (repo / "calm.py").write_text("import subprocess\nsubprocess.run('notify.sh send hi', shell=True)\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.org"]
    for step in (["init", "-q"], ["add", "send.py", "calm.py"], ["commit", "-q", "-m", "a"]):
        subprocess.run([*git, *step], check=True)
    cfg = {**LIVE_BY_DEFAULT, "acts": [*CFG["acts"][:1], *LIVE_BY_DEFAULT["acts"]]}
    assert "runs live code" in ask(place, "python3 repo/send.py", cfg=cfg) and ask(place, "python3 repo/send.py", cfg=cfg, ident="big1") is None
    assert ask(place, "STAGE=test python3 repo/send.py", cfg=cfg) is None and ask(place, "python3 repo/calm.py", cfg=cfg) is None


def test_a_line_inside_a_substitution_is_judged(place):
    send = "notify.sh send hi"
    for line in ("echo $(%s)", 'echo "$(%s)"', "for i in $(%s); do ls; done", 'echo "a $(ls; %s) b"', "diff <(%s) x", "ls | tee >(%s)", "x=$(echo $(%s))",
                 'echo "$(echo ")" "$(%s)")"', "echo 'a' \"it's $(%s)\"", "echo $(ls) $(%s)", "if [ -n \"$(%s)\" ]; then ls; fi", "echo $(\n%s\n)", "ls # it's\necho $(%s)",
                 "cat <<'E' > x\nit's\nE\necho $(%s)"):
        assert "sends a message" in (ask(place, line % send) or ""), line
        assert ask(place, line % "notify.sh list") is None, line
    for line in ("echo '$(%s)'", "echo \\$(%s\\)", "cat <<'E'\n$(%s)\nE", "echo $((1 + 2)) '%s'", "git log --grep '$(%s)'"):
        assert ask(place, line % send) is None, line
    assert ask(place, "cd scratch && echo $(rm old.txt)") is None and ask(place, "T=scratch; echo $(rm $T/old.txt)") is None
    assert "deletes a file" in ask(place, "cd scratch && echo $(rm ../keep.txt)")
    assert ask(place, "STAGE=test; echo $(migrate.sh)") and ask(place, "export STAGE=test; echo $(migrate.sh)") is None
    line = "echo $(a); echo $(b)"
    assert hook.substituted(line) == [("", "a"), ("echo $(a)", "b")] and hook.substituted(line, 10) == [("echo $(a)", "b")], "each one is judged once"
    assert ask(place, "echo " + " ".join(["$(ls)"] * 60 + [f"$({send})"])), "many of them"


def test_env_alone_prints_every_variable(place):
    for line in ("env", "env | sort", "/usr/bin/env > x", "A=1 env", "ls && env -0", "command env", "echo $(env)", "printenv HOME"):
        assert "prints the environment" in (ask(place, line, cfg=LIVE_BY_DEFAULT) or ""), line
    for line in ("env A=1 ls", "env python3 x.py", "echo env", "env --help", "cat <<'E'\nenv\nE", "ls env", "cd env"):
        assert ask(place, line, cfg=LIVE_BY_DEFAULT) is None, line


def test_a_connection_that_is_handed_on_counts_as_opened(place):
    code = "python3 - <<'E'\nimport psycopg, orders\nfrom env import LIVE_DSN\n%s\nE"
    for line in ("orders.add(psycopg.connect('dbname=production'))", "orders.add(psycopg.connect(LIVE_DSN))", "orders.add(psycopg.connect(conninfo=LIVE_DSN))",
                 "dsn = 'dbname=production'\nwith psycopg.connect(dsn) as c:\n    orders.add(c)"):
        assert "opens the live record" in (ask(place, code % line, cfg=OPENED) or ""), line
    for line in ("orders.add(psycopg.connect('dbname=try_test'))", "orders.add(LIVE_DSN)", "c = psycopg.connect(LIVE_DSN, options='-c default_transaction_read_only=on')\norders.add(c)"):
        assert ask(place, code % line, cfg=OPENED) is None, line


def test_only_a_trusted_helper_may_do_what_is_open_to_it(place):
    commit = "git commit -m x"
    assert ask(place, commit, ident="big1") is None and ask(place, commit, ident="flow1") is None
    assert ask(place, commit, ident="small1"), "the kind is right and the model is not"
    assert ask(place, commit, ident="big1", kind="Explore"), "the model is right and the kind is not"
    assert ask(place, commit, ident="gone1"), "a helper whose model cannot be read"
    assert ask(place, commit, ident="../s1/subagents/agent-big1"), "a number that is no number"
    assert ask(place, tool="mcp__github__create_pull_request", ident="big1") is None


def test_the_model_named_in_the_call_comes_before_the_transcript(place):
    commit = "git commit -m x"
    assert ask(place, commit, ident="gone1", model="claude-opus-9-9") is None, "the first call, when no answer is written yet"
    assert ask(place, commit, ident="gone1", model="claude-opus-9-9[1m]") is None
    assert ask(place, commit, ident="gone1", model="claude-haiku-9-9")
    assert ask(place, commit, ident="big1", model="claude-haiku-9-9"), "a helper that goes on with a smaller model"
    assert ask(place, commit, ident="small1", model="claude-opus-9-9") is None
    for nothing in ("", 7, {"id": "claude-opus-9-9"}):
        assert ask(place, commit, ident="big1", model=nothing) is None and ask(place, commit, ident="small1", model=nothing)


def test_a_trusted_helper_is_still_kept_from_the_rest(place):
    assert "sends a message" in ask(place, "git commit -m x && notify.sh send hi", ident="big1")
    assert ask(place, "launchctl bootout x", ident="big1")


def test_an_unread_model_fits_no_pattern(place):
    for models in (".*", "", ["opus", ".*"]):
        assert ask(place, "git commit -m x", ident="gone1", cfg={**CFG, "trusted": {"models": models, "kinds": ["general-purpose"]}})


def test_a_python_file_reads_as_its_module(place):
    package = place / "app/tools"
    package.mkdir(parents=True)
    for folder in (place / "app", package):
        (folder / "__init__.py").write_text("")
    (package / "send.py").write_text("print(1)\n")
    (place / "lone.py").write_text("print(1)\n")
    cfg = {"acts": [{"what": "sends", "commands": [r"^python -m app\.tools\.send now\b", r"^lone\.py now\b"]}]}
    for line in ("python3 app/tools/send.py now", "cd app/tools && python3 -P send.py now", "python3 -m app.tools.send now",
                 "app/tools/send.py now", "python3 -X dev lone.py now", "./lone.py now"):
        assert ask(place, line, cfg=cfg), line
    for line in ("python3 app/tools/send.py later", "python3 -c 1 lone.py now", "cat lone.py now"):
        assert ask(place, line, cfg=cfg) is None, line


def test_nobody_is_trusted_without_a_word_on_who(place):
    for who in ({}, None, {"kinds": []}, [], {"models": "["}):
        assert ask(place, "git commit -m x", ident="big1", cfg={**CFG, "trusted": who})
    assert ask(place, "git commit -m x", ident="big1", kind="any", cfg={**CFG, "trusted": {"models": "opus"}}) is None


def test_a_script_counts_unless_a_commit_holds_it(place):
    repo = place / "repo"
    repo.mkdir()
    (repo / "go.sh").write_text("notify.sh send hi\n")
    (repo / "go.py").write_text("import subprocess\nsubprocess.run('notify.sh send hi', shell=True)\n")
    for line in ("bash repo/go.sh", "python3 repo/go.py", "cd repo && . ./go.sh"):
        assert ask(place, line)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.org"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "go.sh", "go.py"], check=True)
    assert ask(place, "bash repo/go.sh"), "nobody has read what is only added"
    subprocess.run([*git, "commit", "-q", "-m", "a"], check=True)
    for line in ("bash repo/go.sh", "python3 repo/go.py"):
        assert ask(place, line) is None


def test_it_does_nothing_without_settings_and_says_when_they_cannot_be_read(place, monkeypatch, capsys):
    call = json.dumps({"tool_name": "Bash", "tool_input": {"command": "notify.sh send hi"}, "cwd": str(place), "agent_id": "a1"})

    def run(*args):
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO(call))
        return hook.main(list(args))
    monkeypatch.setenv(hook.CONFIG_ENV, "")
    monkeypatch.setattr(hook, "DEFAULT_CONFIG", str(place / "none.json"))
    assert run() == 0 and not hasattr(run(), "why")
    (place / "bad.json").write_text("[1]")
    assert run("--config", str(place / "bad.json")).why
    (place / "good.json").write_text(json.dumps(CFG))
    assert run("--config", str(place / "good.json")) == 2
    assert capsys.readouterr().err.startswith("Blocked: this sends a message, and a helper leaves that to the session")


def test_a_long_line_of_many_commands_is_judged_soon():
    import time
    line = "\n".join(f"A{n}=x; echo $(ls {n}) > /dev/null; grep -c 'some text that is long' file{n}.txt" for n in range(60)) + "\nexport A1"
    acts = [{"what": f"act {n}", "commands": [rf"^never{n}\b"], "but": ["PGOPTIONS"]} for n in range(25)]
    began = time.process_time()
    assert hook.check({"tool_name": "Bash", "tool_input": {"command": line}, "cwd": "/tmp", "agent_id": "a"}, {"acts": acts}) is None
    assert time.process_time() - began < 1.5                       # it took 3 s when each command searched the whole line


@pytest.mark.parametrize("patterns", [[r"^git push\b"], [r"(git) push \1?", r"^x"], [r"(?i)^GIT PUSH"], [r"(", r"^git push\b"], [r"^git push\b", "a{99999999999999999999}"], r"^git push\b"])
def test_each_way_to_write_a_pattern_is_asked(patterns):
    acts = [{"what": "pushes", "commands": patterns}, {"what": "never", "commands": [r"^never$"]}]
    said = hook.check({"tool_name": "Bash", "tool_input": {"command": "ls; git push origin"}, "cwd": "/tmp", "agent_id": "a"}, {"acts": acts})
    assert said and "pushes" in said
