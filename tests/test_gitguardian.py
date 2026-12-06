import json

import pytest

from claude_ops import gitguardian as gg

TOKEN = "gg" + "_pat_" + "x" * 20
SECRET = "made-up-value-" + "7" * 12


class Fake:
    """GitGuardian answering from a table; records every request."""

    def __init__(self, answers=None, incident=None):
        self.calls = []
        self.answers = answers or {}
        self.doc = incident or {
            "id": 42, "status": "IGNORED", "ignore_reason": "test_credential", "ignored_at": "2026-01-01T10:00:00Z",
            "severity": "low", "validity": "invalid", "occurrences_count": 1,
            "gitguardian_url": "https://dashboard.gitguardian.com/workspace/1/incidents/42",
            "secret_hash": "h" * 64, "occurrences": [{"matches": [{"match": SECRET}]}]}

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        step = url.rsplit("/", 1)[-1] if method == "POST" else "read"
        if step in self.answers:
            return self.answers[step], None
        if step == "notes":
            return 201, {"id": 17, "comment": json.loads(body)["comment"]}
        if step == "ignore":
            return 200, {"id": 42, "status": "IGNORED"}
        return 200, self.doc


def test_ignore_adds_the_note_then_ignores_then_reads_back():
    f = Fake()
    r = gg.ignore(TOKEN, 42, "test_credential", "made-up value in a test fixture", send=f)
    assert [(m, u.split("/v1/")[1]) for m, u, _h, _b in f.calls] == [
        ("POST", "incidents/secrets/42/notes"), ("POST", "incidents/secrets/42/ignore"),
        ("GET", "incidents/secrets/42")]
    assert json.loads(f.calls[0][3]) == {"comment": "made-up value in a test fixture"}
    assert json.loads(f.calls[1][3]) == {"ignore_reason": "test_credential"}
    assert r["ok"] and r["ignored"] and r["note_id"] == 17
    assert set(r["incident"]) <= set(gg.FIELDS) and r["incident"]["status"] == "IGNORED"


def test_the_answer_never_carries_the_secret_its_hash_or_the_token():
    f = Fake()
    r = gg.ignore(TOKEN, 42, "test_credential", "made-up value", send=f)
    text = json.dumps(r) + json.dumps(gg.incident(TOKEN, 42, send=f))
    assert SECRET not in text and "h" * 64 not in text and TOKEN not in text
    for _m, url, headers, body in f.calls:
        assert TOKEN not in url and TOKEN not in (body or b"").decode()
        assert headers["Authorization"] == f"Token {TOKEN}"


@pytest.mark.parametrize("reason,note", [
    ("test_cred", "a note"), ("resolved", "a note"), ("", "a note"),
    ("test_credential", ""), ("test_credential", "   "), ("test_credential", "x" * (gg.NOTE_MAX + 1))])
def test_a_wrong_reason_or_a_missing_note_sends_nothing(reason, note):
    f = Fake()
    with pytest.raises(gg.Refused):
        gg.ignore(TOKEN, 42, reason, note, send=f)
    assert f.calls == []


@pytest.mark.parametrize("token,base,incident", [
    ("", gg.API, 42), ("has space", gg.API, 42), ("tab\there", gg.API, 42), ("café", gg.API, 42),
    (TOKEN, "http://api.gitguardian.com", 42), (TOKEN, "https://u:p@api.gitguardian.com", 42),
    (TOKEN, "https://api.gitguardian.com/v1", 42),
    (TOKEN, gg.API, 0), (TOKEN, gg.API, -3), (TOKEN, gg.API, "42/../7"), (TOKEN, gg.API, "x")])
def test_a_bad_token_address_or_id_sends_nothing_and_never_names_the_value(token, base, incident):
    f = Fake()
    with pytest.raises(gg.Refused) as e:
        gg.ignore(token, incident, "test_credential", "a note", base=base, send=f)
    assert f.calls == []
    assert not token or token not in str(e.value)


def test_a_failed_note_stops_before_the_ignore():
    f = Fake({"notes": 403})
    r = gg.ignore(TOKEN, 42, "low_risk", "a note", send=f)
    assert r == {"ok": False, "ignored": False, "step": "note", "status": 403}
    assert len(f.calls) == 1


def test_a_failed_ignore_names_its_step_and_keeps_the_note_id():
    f = Fake({"ignore": 404})
    r = gg.ignore(TOKEN, 42, "low_risk", "a note", send=f)
    assert r == {"ok": False, "ignored": False, "step": "ignore", "status": 404, "note_id": 17}
    assert len(f.calls) == 2


def test_a_read_back_that_disagrees_is_not_ignored():
    f = Fake(incident={"id": 42, "status": "TRIGGERED", "ignore_reason": None})
    r = gg.ignore(TOKEN, 42, "false_positive", "a note", send=f)
    assert r["ok"] and not r["ignored"] and r["incident"]["status"] == "TRIGGERED"
    f = Fake()   # ignored, but for another reason than the one asked
    r = gg.ignore(TOKEN, 42, "false_positive", "a note", send=f)
    assert r["ok"] and not r["ignored"]


def test_a_failed_read_is_named():
    f = Fake({"read": 503})
    assert gg.ignore(TOKEN, 42, "test_credential", "a note", send=f)["step"] == "read"
    assert gg.incident(TOKEN, 42, send=f) == {"ok": False, "step": "read", "status": 503}


def test_the_eu_address_is_used_when_given():
    f = Fake()
    gg.incident(TOKEN, 42, base=gg.API_EU, send=f)
    assert f.calls[0][1] == "https://api.eu1.gitguardian.com/v1/incidents/secrets/42"


def test_the_command_line_refuses_without_a_token(monkeypatch, capsys):
    monkeypatch.delenv("GITGUARDIAN_API_KEY", raising=False)
    assert gg.main(["ignore", "42", "test_credential", "a note"]) == 2
    assert "refused" in capsys.readouterr().err
    assert gg.main(["ignore", "42"]) == 2
