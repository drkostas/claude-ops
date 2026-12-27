"""Which lines of a text show a password or key. Every value is made here, so that no scanner reads one in this file."""
import io
import json
import time

import pytest

from claude_ops import cli, folder_history, secret_lines as sl

MADE = "Zq7" + "vR2pLk9wTx"
HEX = "0a1b" + "9c8d" * 9
LONG = "a1B2" * 10
PASS, KEY = "pass" + "word", "api_" + "key"
REAL = {
    f"GARMIN_{PASS.upper()}={MADE}": "password or key value",
    f"export {KEY.upper()}='{MADE}'": "password or key value",
    f"db_{PASS}: {MADE}": "password or key value",
    f'  "{KEY}": "{MADE}",': "password or key value",
    f"**{PASS.title()}:** `{MADE}`": "password or key value",
    f"| {PASS.title()} | {MADE} |": "password or key value",
    f"the {PASS} is `{MADE}`": "password or key value",
    f"portfolio, dashboard {PASS} {MADE} project abc": "password or key value",
    f"HEVY_{KEY.upper()}=0d0e0f10-1111-4222-8333-0a1b2c3d4e5f": "password or key value",
    f"postgres://me:{MADE}@db.example.org:5432/x": "password in a web address",
    "gh" + "p_" + LONG: "GitHub token",
    "sb_" + "secret_" + LONG: "Supabase key",
    "cf" + "ut_" + LONG: "Cloudflare token",
    "tv" + "ly-dev-" + LONG: "Tavily key",
    "sk" + "-proj-" + LONG: "API secret key",
    "np" + "m_" + LONG: "npm token",
    "-----BEGIN RSA PRI" + "VATE KEY-----": "private key",
    '  "private_key": "-----BEGIN PRI' + 'VATE KEY-----\\nMIIEvQIBADANBgkqhkiG9w0B",': "private key",
    f"client id 12345 client sec" + f"ret {HEX}": "password or key value",
    f"client se" + f"ret {HEX} access token {HEX}": "password or key value",       # as somebody typed it in a hurry
    f"refresh token {HEX}": "password or key value",
    f"http://localhost/?state=&code={HEX}&scope=read": "password or key value",
    f"mysql -h db --{PASS} {MADE} -e 'select 1'": "password or key value",
    f"deploy --{KEY.replace('_', '-')} '{MADE}'": "password or key value",
    f"curl -s -u ann:{MADE} https://example.org/x": "password or key value",
    f'curl "https://example.org/x" --user "ann:{MADE}"': "password or key value",
    f"  -H 'Authorization: Bearer {LONG}' \\": "password or key value",
    f'"Authorization": "Basic {LONG[:14]}/{LONG[:9]}=="': "password or key value",
}
#: each one looks like one of the lines above and is none
NEAR = [
    f"{PASS.upper()} lives in ~/.env, never here", f"GARMIN_{PASS.upper()}=$(security find-generic-item -s x -w)",
    f"GARMIN_{PASS.upper()}=<the {PASS}>", "The TOKEN is kept in the keychain item cloudflare-workers-token",
    "KEY: see the file secrets.json", "API_KEY=${API_KEY}", "token = get_token1()", f"{KEY}=os.environ['X1']",
    f"{PASS}: your-{PASS}1", "PRIMARY KEY: id2", f"{PASS} manager 1Password", "token: sha256",
    f"the {PASS} was changed on 2026-06-17", "postgres://user:pass@localhost/db", f"{PASS}=changeme1",
    "key: 2026-12-24T10:00", "sk-learn-is-a-library-for-people", "the token count was 250k tokens",
    "secret = secrets.token_urlsafe(32)", f"a {PASS} needs at least 8characters", "apiKey: process.env.KEY1",
    "token: string", "API_KEY=xxxxxxxx1234", f"{PASS}s 12 of 14 changed", "sb_secret_<value>", "npm_config_cache=1",
    "every key file starts with '-----BEGIN RSA PRI" + "VATE KEY-----', see the audit", f"commit {HEX}", f"code {HEX}",
    f"branch feat/new-{PASS} 0d0e0f1a2b (2 commits)", "the token claude-ops-token-for-tests", "a token github-actions-runner-2026-12",
    "<script src='b.js' data-cf-beacon='{\"token\": \"" + HEX[:32] + "\"}'></script>",
    f"| Your portal {PASS.title()} | 19{HEX[:14]} | work | Jun 10 |", "SUPABASE_PUBLISHABLE_KEY=sb_" + "publishable_" + LONG,
    f"| {PASS.title()} | {KEY} |", "| Token | 2026-12-24 |",
    f"mysql --{PASS} \"$DB_PASS1\" -e x", f"login --{PASS} <the {PASS}>", f"add --{PASS} --user ann1 to it", f"--{PASS} takes12 characters or fewer",
    "tool --token-file ~/.config/t0ken", f"use --{PASS} stdin2", "git push --token expires-2026-12-31",
    "curl -u ann:$PW1 https://example.org", "curl -u ann https://example.org:8443/a1b2c3d4", "docker run -u 1000:1000abc x", "curl -u ann:<value1>  x",
    "Authorization: Bearer <token1>", "Authorization: Bearer $TOKEN1", "the header is Authorization: Bearer access_token2", "Authorization: Basic authentication",
    "Authorization: Bearer YOUR_TOKEN_12345", "authorization, token github-actions-runner-2026-12",
]


@pytest.mark.parametrize("line, kind", REAL.items(), ids=list(REAL.values()))
def test_a_line_with_a_real_one(line, kind):
    assert sl.kind_of(line) == kind
    assert sl.secret_lines(f"# A page\n\n{line}\n") == [(3, kind)]


@pytest.mark.parametrize("line", NEAR)
def test_a_near_miss(line):
    assert sl.kind_of(line) is None


def test_an_example_says_so_where_a_reader_sees_it():
    real = f"{KEY.upper()}={MADE}"
    assert sl.secret_lines(f"{real}  (example only)") == []
    assert sl.secret_lines(f"Example only:\n\n```json\n{real}\n{real}\n```\n{real}") == [(7, "password or key value")]
    assert sl.secret_lines(f"~~~ env (example only)\n{real}\n~~~") == []
    # nobody who reads the page sees a comment
    assert sl.secret_lines(f"{real} <!-- example only -->") == [(1, "password or key value")]
    # the words cover the block that follows them, and no later one
    assert sl.secret_lines(f"Example only:\n\nA sentence between.\n\n```\n{real}\n```") == [(6, "password or key value")]
    # a longer fence holds a shorter one
    assert sl.secret_lines(f"example only\n````\n```\n{real}\n```\n{real}\n````") == []


def test_no_line_takes_long():
    for line in ("a" * 200_000, f"{PASS} " * 4000, "key=a1b2;" * 8000, "ab+c.d-" * 20_000, "A_" * 20_000 + "KEY", "curl " * 8000, "curl x -u a" * 4000, "--api-" * 8000, "authorization: bearer " * 2000,
                 "data:image/png;base64," + "Kq3+" * 50_000):
        t = time.process_time()
        assert sl.kind_of(line) is None
        assert time.process_time() - t < 2


def test_the_command(tmp_path, capsys, monkeypatch):
    page = tmp_path / "page.md"
    page.write_text(f"# A page\n\nThe {PASS} is `{MADE}`.\n")
    assert cli.main(["secret-lines", str(page)]) == 3
    out = capsys.readouterr().out
    assert f"{page}, line 3: a password or key value" in out and "example only" in out and MADE not in out
    assert cli.main(["secret-lines", "--json", str(page)]) == 3
    assert json.loads(capsys.readouterr().out) == [{"file": str(page), "line": 3, "kind": "password or key value"}]
    monkeypatch.setattr("sys.stdin", io.StringIO("nothing here\n"))
    assert cli.main(["secret-lines"]) == 0 and capsys.readouterr().out == ""
    monkeypatch.setattr("sys.stdin", io.StringIO(page.read_text()))
    assert cli.main(["secret-lines"]) == 3 and capsys.readouterr().out.startswith("line 3: a password")
    assert cli.main(["secret-lines", str(tmp_path / "none.md")]) == 2


def test_a_folders_history_reads_the_same_list():
    assert set(sl.SECRETS) < set(folder_history.SECRETS)
    assert folder_history.kinds_in("a.md", "sb_" + "secret_" + LONG) == ["Supabase key"]
