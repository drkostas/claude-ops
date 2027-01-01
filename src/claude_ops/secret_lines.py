"""secret_lines: which lines of a text show a real password or key, and of which kind. The value is never printed.

A program that publishes text (a wiki, a site, a history of a folder) asks this first, so that a password somebody
wrote into a note stays out of it:

    claude-ops secret-lines < note.md            # or: claude-ops secret-lines note.md other.md
    claude-ops secret-lines --json < note.md     # [{"line": 12, "kind": "password or key value"}]

Exit 0 when no line shows one, 3 when one does (each as `line 12: a Slack token`), 2 when a file cannot be read. So a
caller can tell "found something" from "could not look", which is every other exit.

A key whose issuer gives it a prefix (GitHub, Slack, Supabase and the rest) counts by its shape alone. A name with a
value (`API_KEY=...`, "the password is `...`") counts when the value looks like one a program made or a person uses:
letters with digits, and no word that says it is a stand-in (example, your, xxx, changeme).

⛔ NOTHING FOUND IS NO PROOF THAT NOTHING IS THERE. A password of letters only, or of digits only, stays silent, because
it reads like any other word. So does one with no name beside it, and one behind a short flag (`mysql -p...`).

⭐ A LINE THAT IS ONLY AN EXAMPLE SAYS SO, WHERE A READER SEES IT. The words "example only" on the line let it through.
Before a block of code they cover the whole block, because a block (JSON, say) may have no place for them. Inside an
HTML comment they do not count: nobody who reads the page would see them.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

#: kind -> pattern. A shape its issuer chose, or a name with a value of 10 characters or more. A value that is a
#: placeholder or a variable does not count.
SECRETS = {
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "AWS access key": r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    "GitHub token": r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})",
    "Google API key": r"\bAIza[0-9A-Za-z_\-]{35}",
    "Google client secret": r"\bGOCSPX-[0-9A-Za-z_\-]{20,}",
    "Slack token": r"\bxox[abposr]-[0-9A-Za-z\-]{20,}",
    "API secret key": r"\bsk-(?=[A-Za-z0-9_\-]{0,200}\d)(?=[A-Za-z0-9_\-]{0,200}[A-Z])[A-Za-z0-9_\-]{24,}",
    "Stripe key": r"\b(?:[sr]k_(?:live|test)|whsec)_[0-9A-Za-z+/=]{16,}",
    "Supabase key": r"\b(?:sb_secret_[0-9A-Za-z_\-]{16,}|sbp_[0-9a-f]{32,})",
    "Cloudflare token": r"\bcf[a-z]{2}_[0-9A-Za-z_\-]{30,}",
    "Tavily key": r"\btvly-(?=[0-9A-Za-z_\-]*\d)[0-9A-Za-z_\-]{20,}",
    "npm token": r"\bnpm_[0-9A-Za-z]{30,}",
    "PyPI token": r"\bpypi-[0-9A-Za-z_\-]{40,}",
    "Hugging Face token": r"\bhf_[0-9A-Za-z]{28,}",
    "Docker token": r"\bdckr_[a-z]{3}_[0-9A-Za-z_\-]{20,}",
    "GitLab token": r"\bglpat-[0-9A-Za-z_\-]{18,}",
    "Notion token": r"\b(?:ntn_|secret_)(?=[0-9A-Za-z]*\d)(?=[0-9A-Za-z]*[A-Z])[0-9A-Za-z]{36,}",
    "Linear key": r"\blin_api_[0-9A-Za-z]{30,}",
    "Figma token": r"\bfigd_[0-9A-Za-z_\-]{30,}",
    "Outline key": r"\bol_api_[0-9A-Za-z]{30,}",
    "SendGrid key": r"\bSG\.[0-9A-Za-z_\-]{16,}\.[0-9A-Za-z_\-]{16,}",
    "Resend key": r"\bre_(?=[0-9A-Za-z_]*\d)(?=[0-9A-Za-z_]*[A-Z])[0-9A-Za-z]{6,}_[0-9A-Za-z]{16,}",
    "DigitalOcean token": r"\bdo[opr]_v1_[0-9a-f]{40,}",
    "Neon key": r"\bnapi_[0-9a-z]{40,}",
    "Groq key": r"\bgsk_[0-9A-Za-z]{40,}",
    "Porkbun key": r"\b[ps]k1_[0-9a-f]{40,}",
    "Telegram bot token": r"\b\d{8,10}:AA[0-9A-Za-z_\-]{30,}",
    "signed token": r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
    "password in a web address": r"\b[a-z][a-z0-9+.\-]{0,30}://[^/\s:@\"'<>{}$*]{1,200}:(?![<{$*])[^/\s@\"'<>{}$*]{6,}@",
    "password or key value": r"(?i)(?:password|passwd|passphrase|secret|api[_\-]?key|token)[\"']?\s*[:=]\s*[\"']?"
                             r"(?=[^\s\"'`,;()]*\d)(?=[^\s\"'`,;()]*[A-Za-z])(?![<{$*\[./~%])[^\s\"'`,;()<>{}]{10,}",
}
COMPILED = {k: re.compile(v) for k, v in SECRETS.items()}
#: the kinds that say nothing by their shape alone: their value is read as well
BY_VALUE = ("password in a web address", "password or key value")

#: a name with a value, a line at a time, with shorter values than above since each value is read
NAMED = (
    # GARMIN_PASSWORD=..., API_KEY: ... (a name in capitals)
    re.compile(r"(?<![A-Za-z0-9])[A-Z0-9_]{0,60}(?:PASSWORD|PASSWD|PASSPHRASE|SECRET|TOKEN|KEY|PASS|PW)[\"'`]*\s*[=:]\s*"
               r"[\"'`]?(?![<{$*\[(~%./|])([^\s\"'`,;()<>{}|]{6,})"),
    # db_password: ..., "apiKey": "...", **Password:** `...`, and the two cells of a table's row (a short hexadecimal
    # number in the second cell is the id of a message or a commit)
    re.compile(r"(?i)(?<![a-z0-9])[a-z0-9_.\-]{0,60}(?:password|passwd|passphrase|passcode|secret|token|api[_\- ]?key)[\"'`*]*\s*"
               r"(?:[=:]|\|(?!\s*`?[0-9a-f]{7,31}\b))[\"'`*\s]{0,6}(?![<{$*\[(~%./|])([^\s\"'`,;()<>{}|]{6,})"),
    # the password is `...`, and "portfolio password ..." with no sign at all
    re.compile(r"(?i)\b(?:password|passcode|passphrase)\b[^\n`\"]{0,25}?\b(?:is|was)\s+[`\"']?([^\s`\"'<>{}$,;()]{6,})"),
    re.compile(r"(?i)(?<![\w/.\-])(?:password|passcode|passphrase)\s+[`\"']?([^\s`\"'<>{}$,;()|]{8,})"),
    # access token ..., client secret ..., code=... (long and with no sign, as people write them down for themselves)
    re.compile(r"(?i)\b(?:token|sec?ret|sec?ret[ _\-]key)s?\s+[`\"']?([A-Za-z0-9_\-]{20,})(?![\w./\-])"),
    re.compile(r"(?i)\bcode=([0-9a-f]{32,64})\b"),
    # mysql --password ..., deploy --api-key ... (a flag, a space and the value; with a "=" the rows above have it)
    re.compile(r"(?i)(?<![\w\-])--(?:[a-z0-9]{1,20}-){0,3}(?:password|passwd|passphrase|pass|secret|token|(?:api|access|secret)-?key)"
               r"\s+[\"'`]?(?![\-<{$*\[(~%./|])([^\s\"'`,;()<>{}|]{6,})"),
    # curl -u name:..., wget --user name:...
    re.compile(r"(?i)\b(?:curl|wget)\b[^\n]{0,300}?\s(?:-u|--(?:proxy-)?user)[\s=]{0,3}[\"'`]?[^\s:\"'`<>{}$]{1,80}:"
               r"(?![<{$*\[(~%./|])([^\s\"'`,;()<>{}|]{6,})"),
)
#: Authorization: Bearer ... (its value is often base64, so a slash in it does not make it a path)
HEADER = re.compile(r"(?i)\bauthorization[\"'`]{0,2}\s{0,3}[:=,]\s{0,3}[\"'`]{0,2}(?:bearer|basic|token|bot|apikey)\s+"
                    r"(?![<{$*\[(~%./|])([A-Za-z0-9+/_.=~\-]{12,})")
#: a value that says of itself that it is a stand-in
STAND_IN = re.compile(r"(?i)x{3,}|\.{3}|…|example|your[_\-]|changeme|change[_\-]me|placeholder|redacted|dummy|fake|sample|"
                      r"1234567|abc123|(.)\1{5}|^(?:test|my|some|the|not|old|new)[_\-]")
#: a key that a service makes to be shown to everybody
SHOWN = re.compile(r"^(?:sb_publishable|pk_live|pk_test|phc)_")
#: a value that is code, a path, an address or a name and no secret
CODE = re.compile(r"://|^[\w.\-]*/|\.(?:py|js|ts|sh|md|json|toml|ya?ml|sql|env|com|org|net|dev|io)\b|::|->|=>|==|\[|^os\.|^process\.|^env\.")
#: letters and digits as a name has them: words joined by a sign (sha-256, v2_token), a version, a date or a time
WORDS = re.compile(r"(?i)(?:[a-z]+\d{0,3}|\d{1,3}[a-z]{0,3}|\d{4})(?:[_.\-:+/@#][a-z]*\d{0,4}[a-z]{0,3})*|v?\d+(?:[.\-:]\d+)+[a-z]*|\d{4}-\d\d-\d\dT.*")
#: a line without one of these cannot match anything above, so only such lines are read closely
MAYBE = re.compile("(?i)pass|authorization|curl|wget|sec?ret|code=|token|key|pw|akia|asia|gh[pousr]_|github_pat_|aiza|gocspx|xox|sk-|[sr]k_|sb[p_]|cf[a-z]{2}_|tvly|npm_|"
                   "pypi-|hf_|dckr|glpat|ntn_|lin_api|figd|ol_api|sg\\.|re_|do[opr]_v1|napi_|k1_|:aa|eyj|://[^/\\s]+@")
#: a picture written as text, or one very long word: nothing anybody typed
LONG = re.compile(r"data:[a-z]+/[a-z+.\-]+;base64,[A-Za-z0-9+/=]+|[A-Za-z0-9+/=]{400,}")
#: a key itself, and not its first line quoted in a sentence: the line holds nothing else, or the key's text follows
KEY_BEGINS = re.compile(r"^[\s>`\"']*-----BEGIN [A-Z ]*PRIVATE KEY-----[\s`\"']*$|PRIVATE KEY-----(?:\\+[nr]|\s)*[A-Za-z0-9+/]{20,}")
#: a token that every visitor of a web page is sent, so it is no secret
PUBLIC = re.compile(r"data-cf-beacon=[\"']*\{[^}]*\}")
EXAMPLE_ONLY = re.compile(r"(?i)\bexample only\b")
COMMENT = re.compile(r"<!--.*?(?:-->|$)")
FENCE = re.compile(r"\s*(`{3,}|~{3,})")


def looks_real(value: str) -> bool:
    """Pure. Whether a value beside a name like "password" is one: letters and digits, and nothing that says it is a
    stand-in, a piece of code or an ordinary name."""
    v = value.strip("\"'`*.,:;)(")
    if len(v) < 6 or not (re.search(r"\d", v) and re.search(r"[A-Za-z]", v)):
        return False
    return not (STAND_IN.search(v) or SHOWN.search(v) or CODE.search(v) or WORDS.fullmatch(v))


def in_a_header(value: str) -> bool:
    """Pure. Whether the value of an Authorization header is a real one."""
    return bool(re.search(r"\d", value) and re.search(r"[A-Za-z]", value)) and not (
        STAND_IN.search(value) or SHOWN.search(value) or WORDS.fullmatch(value))


def kind_of(line: str) -> str | None:
    """Pure. The kind of secret a line shows, or None."""
    if not MAYBE.search(line):
        return None
    whole, line = line, PUBLIC.sub(" ", LONG.sub(" ", line) if len(line) > 400 else line)
    for kind, rx in COMPILED.items():
        for m in rx.finditer(line):
            value = m.group(0)
            if kind == "password in a web address":
                if looks_real(value.rsplit("@", 1)[0].rsplit(":", 1)[1]):
                    return kind
            elif kind == "private key":
                if KEY_BEGINS.search(whole):
                    return kind
            elif kind not in BY_VALUE and not STAND_IN.search(value):
                return kind
    if any(looks_real(m.group(1)) for rx in NAMED for m in rx.finditer(line)) or \
            any(in_a_header(m.group(1)) for m in HEADER.finditer(line)):
        return "password or key value"
    return None


def secret_lines(text: str) -> list[tuple[int, str]]:
    """Pure. (line number, kind) of each line that shows a secret and does not say that it is an example only."""
    out: list[tuple[int, str]] = []
    fence, covered, before = None, False, False
    for n, line in enumerate(text.splitlines(), 1):
        said = bool(EXAMPLE_ONLY.search(COMMENT.sub(" ", line)))
        m = FENCE.match(line)
        if m and fence is None:
            fence, covered = m.group(1), said or before
        elif m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not line.strip().strip(fence[0]):
            fence, covered = None, False
        if line.strip():
            before = said and fence is None      # the last line before a block of code, over blank lines
        if said or covered:
            continue
        kind = kind_of(line)
        if kind:
            out.append((n, kind))
    return out


HINT = ('A line that is only an example says so on the page: write "example only" on it, or on the line before its '
        "block of code. A real one comes out of the file, with a word on where it is kept.")


def main(argv: list[str] | None = None, stdin=None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops secret-lines", description=__doc__.split("\n")[0])
    ap.add_argument("files", nargs="*", help="files to read; standard input when there is none")
    ap.add_argument("--json", action="store_true", help="print a JSON list and no hint")
    a = ap.parse_args(argv)
    found = []
    try:
        texts = [(f, Path(f).read_text(encoding="utf-8", errors="replace")) for f in a.files] or \
                [("", (stdin or sys.stdin).read())]
    except OSError as e:
        print(f"cannot read it: {e}", file=sys.stderr)
        return 2
    for name, text in texts:
        found += [{**({"file": name} if name else {}), "line": n, "kind": k} for n, k in secret_lines(text)]
    if a.json:
        print(json.dumps(found))
    else:
        for f in found:
            print((f"{f['file']}, " if "file" in f else "") + f"line {f['line']}: a {f['kind']}")
        if found:
            print(HINT)
    return 3 if found else 0


if __name__ == "__main__":
    sys.exit(main())
