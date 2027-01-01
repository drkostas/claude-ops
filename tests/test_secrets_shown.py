"""A key in a text and a secret on the screen are held, their near misses pass, and no answer shows a value."""
import json
import random
import string
from pathlib import Path

import pytest

from claude_ops.hooks import flows, secrets_shown

CONFIG = flows.load(str(Path(__file__).parent / "data" / "secrets_shown.json"))
# made while the test runs, so that no file of this repository holds the form of a key
VALUE = "".join(random.Random(7).choices(string.ascii_letters + string.digits, k=40))
GITHUB = "gh" + "p_" + VALUE
AWS = "AK" + "IA" + "QWERTYUIOPASDFGH"
AWS_IN_THE_DOCS = "AK" + "IA" + "IOSFODNN7EXAMPLE"


def says(flow, tool, **given):
    got, hold = flows.outcome(CONFIG, flow, {"tool_name": tool, "tool_input": given, "cwd": "/tmp"})
    return got, hold.say if hold else ""


@pytest.mark.parametrize("tool, given, field", [
    ("Write", {"file_path": "/a.py", "content": f"x = 1\nT = '{GITHUB}'\n"}, "content, line 2"),
    ("Edit", {"file_path": "/a.py", "old_string": "a", "new_string": AWS}, "new_string, line 1"),
    ("Bash", {"command": f"curl -H 'Authorization: Bearer {GITHUB}' https://example.org"}, "command, line 1"),
    ("Write", {"file_path": "/a.env", "content": "URL=postgres" + "://me:" + "Qw3rty9u" + "@192.0.2.5/x"}, "content, line 1"),
    ("mcp__chat__send", {"message": {"parts": [{"text": f"the key is {AWS}"}]}}, "message, line 1"),
])
def test_a_key_is_named_by_kind_and_field_and_never_shown(tool, given, field):
    got, said = says("key", tool, **given)
    assert got == "held" and field in said
    assert VALUE[:6] not in said and "QWERTY" not in said


@pytest.mark.parametrize("tool, given", [
    ("Edit", {"file_path": "/a.py", "old_string": f"T = '{GITHUB}'", "new_string": "T = os.environ['T']"}),  # taking it out
    ("Write", {"file_path": "/a.md", "content": f"aws_access_key_id = {AWS_IN_THE_DOCS}"}),
    ("Write", {"file_path": "/a.md", "content": "A GitHub token begins with gh" + "p_ and has 36 letters after it."}),
    ("Write", {"file_path": "/a.md", "content": "password: see the keychain item deploy-2024"}),
    ("Write", {"file_path": "/a.md", "content": "postgres" + "://me:$PASSWORD" + "@192.0.2.5/x"}),
    ("Bash", {"command": "git show 5d41402abc4b2a76b9719d911017c592aaaaaaaa"}),
    ("Bash", {"command": "psql postgres" + "://dev:dev12345" + "@localhost:5433/x"}),
])
def test_what_only_looks_like_a_key_passes(tool, given):
    assert says("key", tool, **given)[0] == "none"


def test_a_name_with_a_value_counts_only_when_the_settings_say_so():
    call = {"tool_name": "Write", "tool_input": {"content": "db_pass" + "word: " + VALUE}}
    named = {**CONFIG, "flows": {"key": {**CONFIG["flows"]["key"], "settings": {"named": True}}}}
    assert flows.outcome(CONFIG, "key", call)[0] == "none"
    assert flows.outcome(named, "key", call)[0] == "held"


@pytest.mark.parametrize("command", [
    "security find-generic-password -s item -w", "security find-internet-password -gs example.org",
    "bw get password example.org", "bw --raw get item x", "rbw get example.org", "gh auth token", "env", "printenv",
    "cat .env", "cd app && cat .env.local", "head -3 /srv/vault/secrets.json", "bash -c 'gh auth token'", "echo a; printenv",
    "grep API_KEY .env", "sed -n '1,20p' .env", "cat .env | grep KEY | sort", "printenv GITHUB_TOKEN", "env | sort", "env | grep TOKEN",
    "echo $(gh auth token)", 'echo "it is $(gh auth token)"', "gcloud secrets versions access latest --secret=x",
    "jq . /srv/vault/secrets.json", "if true; then gh auth token; fi", "{ gh auth token; }", "cat \\\n .env", "gh auth token | tee /tmp/x", "(cd x && gh auth token)", "bash -c env", "T=$(cat <<E\nit's\nE\n)\ncat .env\necho 'a)'", 'diff <(echo ")") <(cat .env)', 'bash -c "cat <(gh auth token)"', "bash -c 'diff <(sort .env) b'", "sort .env", "diff <(sort .env) <(sort .env.local)", "cat <(cat .env)", "cat < <(gh auth token)", "diff .env.old .env", "xxd .env", "od -c .env", "strings .env", "base64 .env", "gh auth token | base64", "echo TOKEN=$(gh auth token)", 'echo "export TOKEN=$(gh auth token)" | cat', "cat < .env",
    "gh auth token | tr -d '\\n'",
])
def test_a_secret_on_the_screen_is_held(command):
    assert says("printed", "Bash", command=command)[0] == "held"


@pytest.mark.parametrize("command", [
    "security find-generic-password -s item", "security find-generic-password -s item -w > /tmp/x",
    "security find-generic-password -s item -w | pbcopy", "T=$(security find-generic-password -s item -w) tool",
    'curl -H "X: $(gh auth token)" https://example.org', "gh auth status", "bw status", "bw list folders", "rbw unlock",
    "printenv HOME", "env A=1 make", "env | cut -d= -f1", "cat .env.example", "cat .envrc.md", "ls -la .env",
    "grep -c . .env", "cat /srv/vault/secrets.json.md", "echo 'gh auth token'",
])
def test_what_keeps_the_secret_off_the_screen_passes(command):
    assert says("printed", "Bash", command=command)[0] == "none"


def sign_in(**payload):
    return secrets_shown.sign_in_first(flows.Call({"hook_event_name": "PostToolUse", "tool_name": "mcp__mail__read", **payload}))


@pytest.mark.parametrize("payload", [
    {"tool_response": {"isError": True, "content": [{"type": "text", "text": "Error: invalid_grant"}]}},
    {"tool_response": "Token has been expired or revoked."}, {"error": "401 Unauthorized"},
    {"tool_response": [{"type": "text", "text": 'Account "work" not found'}]},
    {"error": "x" * 5000 + " please re-authenticate"},
])
def test_an_ended_sign_in_comes_first(payload):
    assert "Sign in again" in sign_in(**payload).say


@pytest.mark.parametrize("payload", [
    {"tool_response": {"messages": []}}, {"tool_response": None}, {},
    {"tool_response": "How to handle invalid_grant. " + "Long page. " * 400},      # a text about the error
    {"tool_response": "401 results"}, {"error": "403 rate limit exceeded"}, {"error": "timed out"},
])
def test_another_answer_says_nothing(payload):
    assert sign_in(**payload) is None


def test_the_log_holds_no_letter_of_the_key(tmp_path):
    config = {"log": str(tmp_path / "log"), "flows": {"k": {**CONFIG["flows"]["key"], "mode": "holds", "meant": False}}}
    refusals, _, _ = flows.judge(config, {"tool_name": "Bash", "tool_input": {"command": f"echo {GITHUB} # meant so: a trial"}})
    assert refusals and VALUE[:6] not in json.dumps(refusals) + next(tmp_path.glob("log*")).read_text()


@pytest.mark.parametrize("command", [
    "{ gh auth token; } | wc -c", 'export T="$(gh auth token)"\nnpm publish\necho done', 'if [ -z "$(gh auth token)" ]; then echo missing; fi',
    'P="$(security find-generic-password -s a -w)" psql -c "select 1"; echo $?', "T=$(set -e; gh auth token)", "T=$(cd x && cat .env | head -1)",
    'echo start; curl -H "Authorization: Bearer $(gh auth token)" https://example.org', "T=$(cd x && gh auth token)",
    "T=$(security find-generic-password -s a -w 2>/dev/null || security find-generic-password -s b -w)", "printenv SSH_AUTH_SOCK",
    "jq -r 'to_entries[].key' /srv/vault/secrets.json", "T=$(\n gh auth token\n)", "T=$(gh auth token)", "git add \\\n env", "grep -c KEY .env", "grep PORT .env",
    "env | grep LANG", "env | cut -d= -f1", "printenv HOME", "jq keys /srv/vault/secrets.json", "sed 's/=.*//' .env", "cat .env | wc -l",
    "echo 'run $(gh auth token)'", "gcloud secrets versions access latest --secret=x > /tmp/y", "cat .env | grep KEY > /tmp/y",
    "gh auth token | docker login -u me --password-stdin", "echo env", "diff <(cut -d= -f1 .env) <(cut -d= -f1 .env.example)", "diff <(sed 's/=.*//' .env) b", "cat <(grep -c KEY .env)",
    "wc -l <(cat .env)", "bash -c 'diff <(cut -d= -f1 .env) b'", "while read -r l; do :; done < <(cat .env)", "diff <(git show a:x) <(git show b:x)", "diff -q .env.old .env", "diff a.py b.py", "base64 < /tmp/p.png", "gh auth token | base64 | pbcopy", "xxd .env.example", "echo hi\nT=$(gh auth token)\necho ok", 'env | grep -i -E "playwright|chrom"; ls', "cat > v.py <<'E'\nx = 1\nenv\nE\npython3 v.py",
    "norm(){ grep '^ *FAIL' $1 | sed 's#a#b#'; }", "python3 - <<'E'\ns = 1\nenv | sort\nE", "env | sort > /tmp/y", 'echo "hello $(date)"',
])
def test_what_shows_no_value_passes(command):
    assert says("printed", "Bash", command=command)[0] == "none"


def test_a_field_named_like_a_key_is_not_repeated():
    key = "gh" + "p_" + VALUE[:25]
    _, said = says("key", "chat", **{key: GITHUB})
    assert VALUE[:6] not in said


@pytest.mark.parametrize("part", ["a-", "ab.", "sk-", "ab:", "x://a:", "<(", "$(", '"$(', "{ a; ", "env | "])
def test_a_long_text_without_a_space_is_read_soon(part):
    import time
    began = time.process_time()
    says("key", "Write", content=part * (60_000 // len(part)))
    says("printed", "Bash", command="env " + part * (20_000 // len(part)))
    assert time.process_time() - began < 3
