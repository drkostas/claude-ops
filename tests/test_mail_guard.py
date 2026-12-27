"""The mail-guard hook: drafts pass and are logged, a send passes only for a rule or a one-time approval."""
import hashlib
import io
import json
import sys
from datetime import datetime, timedelta, timezone

import pytest

from claude_ops.hooks import mail_guard as mg

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
SEND, DRAFT = "mcp__mail__send_email", "mcp__mail__create_draft"


@pytest.fixture()
def cfg(tmp_path):
    (tmp_path / "approvals").mkdir()
    return {"mode": "enforce", "send_tools": [SEND], "draft_tools": [DRAFT, "mcp__mail__update_draft"],
            "rules": [{"name": "weekly report", "account": "work", "thread": "t1",
                       "recipients": ["reports@example.org"]}],
            "approvals": str(tmp_path / "approvals"), "log": str(tmp_path / "log.jsonl")}


def call(tool=SEND, **ti):
    base = {"account": "work", "to": "reports@example.org", "thread_id": "t1", "subject": "Week 2", "body": "Hello"}
    base.update(ti)
    return {"tool_name": tool, "tool_input": {k: v for k, v in base.items() if v is not None}}


def approve(cfg, name, *, to=("someone@example.org",), body="Hello", thread="", account="work", minutes=30):
    rec = {"account": account, "recipients": list(to), "thread": thread,
           "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
           "expires": (NOW + timedelta(minutes=minutes)).isoformat()}
    path = f"{cfg['approvals']}/{name}.json"
    with open(path, "w") as f:
        json.dump(rec, f)
    return path


def test_a_send_to_an_unknown_address_is_refused(cfg):
    decision, why = mg.decide(cfg, call(to="stranger@example.net"), NOW)
    assert decision == "refused"
    assert "stranger@example.net" in why


def test_a_send_under_a_rule_passes(cfg):
    assert mg.decide(cfg, call(), NOW) == ("rule", "weekly report")


def test_a_rule_does_not_cover_an_extra_recipient_another_thread_or_account(cfg):
    assert mg.decide(cfg, call(cc="other@example.org"), NOW)[0] == "refused"
    assert mg.decide(cfg, call(bcc="Other <other@example.org>"), NOW)[0] == "refused"
    assert mg.decide(cfg, call(thread_id="t2"), NOW)[0] == "refused"
    assert mg.decide(cfg, call(thread_id=None), NOW)[0] == "refused"
    assert mg.decide(cfg, call(account="home"), NOW)[0] == "refused"


def test_recipients_are_read_from_names_and_lists():
    ti = {"to": "A <A@Example.org>; b@example.org", "cc": "a@example.org", "bcc": ""}
    assert mg.recipients(ti) == ["a@example.org", "b@example.org"]


def test_a_draft_passes_whoever_it_is_for_and_is_logged(cfg, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call(DRAFT, to="stranger@example.net"))))
    monkeypatch.setattr(mg, "load", lambda argv: cfg)
    assert mg.main([]) == 0
    line = json.loads(open(cfg["log"]).read().splitlines()[-1])
    assert line["decision"] == "draft" and line["recipients"] == ["stranger@example.net"]
    assert line["body_sha256"] == hashlib.sha256(b"Hello").hexdigest()


def test_an_approval_lets_one_exact_message_through_once(cfg):
    approve(cfg, "a1")
    msg = call(to="someone@example.org", thread_id=None)
    assert mg.decide(cfg, msg, NOW) == ("approval", "a1.json")
    assert mg.decide(cfg, msg, NOW)[0] == "refused", "an approval is used once"


def test_an_approval_does_not_cover_another_body_recipient_or_a_late_send(cfg):
    approve(cfg, "a1")
    assert mg.decide(cfg, call(to="someone@example.org", thread_id=None, body="Changed"), NOW)[0] == "refused"
    assert mg.decide(cfg, call(to="someone@example.org, x@example.org", thread_id=None), NOW)[0] == "refused"
    assert mg.decide(cfg, call(to="someone@example.org", thread_id=None), NOW + timedelta(hours=1))[0] == "refused"


def test_a_changed_body_is_refused_saying_the_body_differs(cfg):
    approve(cfg, "a1", body="Dear Ana,\nthe invoice is attached.")
    decision, why = mg.decide(cfg, call(to="someone@example.org", thread_id=None, body="Dear Ana, the invoice is attached."), NOW)
    assert decision == "refused" and "this body is not the approved one" in why
    assert mg.decide(cfg, call(to="someone@example.org", thread_id=None, body="Dear Ana,\nthe invoice is attached."),
                     NOW) == ("approval", "a1.json"), "the approval is still there for the approved body"


def test_another_recipient_or_a_used_approval_is_not_called_a_changed_body(cfg):
    approve(cfg, "a1")
    _, other = mg.decide(cfg, call(to="else@example.org", thread_id=None, body="Changed"), NOW)
    assert "no unused approval matches this exact message" in other
    assert mg.decide(cfg, call(to="someone@example.org", thread_id=None), NOW)[0] == "approval"
    _, used = mg.decide(cfg, call(to="someone@example.org", thread_id=None, body="Changed"), NOW)
    assert "no unused approval matches this exact message" in used


def test_observe_mode_refuses_nothing_and_keeps_the_approval(cfg):
    cfg["mode"] = "observe"
    path = approve(cfg, "a1")
    assert mg.decide(cfg, call(to="stranger@example.net"), NOW)[0] == "would-refuse"
    assert mg.decide(cfg, call(to="someone@example.org", thread_id=None), NOW)[0] == "approval"
    assert "used" not in json.load(open(path))


def test_main_refuses_with_blocked_and_logs_it(cfg, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call(to="stranger@example.net"))))
    monkeypatch.setattr(mg, "load", lambda argv: cfg)
    assert mg.main([]) == 2
    assert capsys.readouterr().err.startswith("Blocked: ")
    assert json.loads(open(cfg["log"]).read().splitlines()[-1])["decision"] == "refused"


def test_a_tool_the_guard_does_not_cover_passes_unlogged(cfg, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})))
    monkeypatch.setattr(mg, "load", lambda argv: cfg)
    assert mg.main([]) == 0
    with pytest.raises(FileNotFoundError):
        open(cfg["log"])


def test_no_configuration_checks_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_OPS_MAIL_GUARD_CONFIG", str(tmp_path / "missing.json"))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call(to="stranger@example.net"))))
    assert mg.main([]) == 0


def test_a_log_that_cannot_be_written_still_refuses(cfg, monkeypatch, tmp_path):
    cfg["log"] = str(tmp_path / "a-file" / "log.jsonl")
    (tmp_path / "a-file").write_text("not a folder")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call(to="stranger@example.net"))))
    monkeypatch.setattr(mg, "load", lambda argv: cfg)
    assert mg.main([]) == 2


def files(tmp_path, **contents):
    """Files in a folder of their own, by name, and the {name, sha256} list an approval records for them."""
    folder = tmp_path / "files"
    folder.mkdir(exist_ok=True)
    paths, listed = {}, []
    for name, data in contents.items():
        path = folder / name
        path.write_bytes(data)
        paths[name] = str(path)
        listed.append({"name": name, "sha256": hashlib.sha256(data).hexdigest()})
    return paths, listed


def approve_with_files(cfg, name, listed, **kw):
    path = approve(cfg, name, **kw)
    with open(path) as f:
        rec = json.load(f)
    rec["attachments"] = listed
    with open(path, "w") as f:
        json.dump(rec, f)
    return path


def send_with(*paths, **ti):
    return call(to="someone@example.org", thread_id=None, attachments=list(paths), **ti)


def test_an_approval_with_files_lets_those_files_through_in_any_order(cfg, tmp_path):
    paths, listed = files(tmp_path, **{"invoice.pdf": b"%PDF invoice", "notes.txt": b"notes"})
    approve_with_files(cfg, "a1", listed)
    msg = send_with(paths["notes.txt"], {"path": paths["invoice.pdf"], "filename": "Invoice.pdf"})
    assert mg.decide(cfg, msg, NOW) == ("approval", "a1.json")


def test_a_changed_file_is_refused_naming_it_and_the_approval_stays(cfg, tmp_path):
    paths, listed = files(tmp_path, **{"invoice.pdf": b"%PDF invoice"})
    approve_with_files(cfg, "a1", listed)
    other = tmp_path / "files" / "other.pdf"
    other.write_bytes(b"%PDF invoice, one byte more")
    decision, why = mg.decide(cfg, send_with(str(other)), NOW)
    assert decision == "refused" and str(other) in why and "not one of the approved files" in why
    assert "this body exists" in why, "the body was right, so the refusal says the files are what differ"
    assert mg.decide(cfg, send_with(paths["invoice.pdf"]), NOW) == ("approval", "a1.json")


def test_an_extra_or_a_missing_file_is_refused_by_count(cfg, tmp_path):
    paths, listed = files(tmp_path, **{"a.txt": b"a", "b.txt": b"b"})
    approve_with_files(cfg, "a1", listed[:1])
    decision, why = mg.decide(cfg, send_with(paths["a.txt"], paths["b.txt"]), NOW)
    assert decision == "refused" and "lists 1 file(s) and the send attaches 2" in why
    decision, why = mg.decide(cfg, send_with(), NOW)
    assert decision == "refused" and "lists 1 file(s) and the send attaches 0" in why


def test_the_same_file_twice_is_not_two_approved_files(cfg, tmp_path):
    paths, listed = files(tmp_path, **{"a.txt": b"a", "b.txt": b"b"})
    approve_with_files(cfg, "a1", listed)
    decision, why = mg.decide(cfg, send_with(paths["a.txt"], paths["a.txt"]), NOW)
    assert decision == "refused" and "not one of the approved files" in why


def test_a_file_that_cannot_be_read_is_refused(cfg, tmp_path):
    _, listed = files(tmp_path, **{"a.txt": b"a"})
    approve_with_files(cfg, "a1", listed)
    gone = str(tmp_path / "files" / "gone.txt")
    decision, why = mg.decide(cfg, send_with(gone), NOW)
    assert decision == "refused" and f"{gone} cannot be read" in why


def test_an_empty_list_approves_a_message_with_no_files_only(cfg, tmp_path):
    paths, _ = files(tmp_path, **{"a.txt": b"a"})
    approve_with_files(cfg, "a1", [])
    assert mg.decide(cfg, send_with(paths["a.txt"]), NOW)[0] == "refused"
    assert mg.decide(cfg, call(to="someone@example.org", thread_id=None), NOW) == ("approval", "a1.json")


def test_an_approval_without_the_field_does_not_look_at_attachments(cfg, tmp_path):
    paths, _ = files(tmp_path, **{"a.txt": b"a"})
    approve(cfg, "a1")
    assert mg.decide(cfg, send_with(paths["a.txt"]), NOW) == ("approval", "a1.json")


def test_attachments_are_read_in_every_shape_the_send_tool_takes(cfg, tmp_path):
    paths, listed = files(tmp_path, **{"a.txt": b"a"})
    assert mg.attachment_paths({"attachments": json.dumps([{"path": paths["a.txt"]}])}) == [paths["a.txt"]]
    assert mg.attachment_paths({"attachments": paths["a.txt"]}) == [paths["a.txt"]]
    assert mg.attachment_paths({"attachments": ""}) == [] and mg.attachment_paths({}) == []
    assert mg.attachment_paths({"attachments": "[not json"}) is None
    assert mg.attachment_paths({"attachments": [{"filename": "a.txt"}]}) is None
    approve_with_files(cfg, "a1", listed)
    msg = call(to="someone@example.org", thread_id=None, attachments=json.dumps([paths["a.txt"]]))
    assert mg.decide(cfg, msg, NOW) == ("approval", "a1.json")


def test_an_unreadable_attachments_argument_matches_no_approval_with_files(cfg, tmp_path):
    _, listed = files(tmp_path, **{"a.txt": b"a"})
    approve_with_files(cfg, "a1", listed)
    decision, why = mg.decide(cfg, call(to="someone@example.org", thread_id=None, attachments={"path": "x"}), NOW)
    assert decision == "refused" and "cannot be read as a list of files" in why


def test_observe_mode_says_a_file_differs_and_keeps_the_approval(cfg, tmp_path):
    cfg["mode"] = "observe"
    paths, listed = files(tmp_path, **{"a.txt": b"a", "b.txt": b"b"})
    path = approve_with_files(cfg, "a1", listed[:1])
    assert mg.decide(cfg, send_with(paths["b.txt"]), NOW)[0] == "would-refuse"
    with open(path) as f:
        assert "used" not in json.load(f)


def test_the_log_line_carries_each_attached_file_and_its_digest(cfg, tmp_path, monkeypatch):
    paths, listed = files(tmp_path, **{"a.txt": b"a"})
    approve_with_files(cfg, "a1", listed, minutes=60 * 24 * 365 * 20)   # main() reads the real clock
    monkeypatch.setattr(mg, "load", lambda argv: cfg)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(send_with(paths["a.txt"]))))
    assert mg.main([]) == 0
    with open(cfg["log"]) as f:
        line = json.loads(f.read().splitlines()[-1])
    assert line["decision"] == "approval"
    assert line["attachments"] == [{"path": paths["a.txt"], "sha256": listed[0]["sha256"]}]


def test_a_relative_path_is_refused_since_its_folder_is_unknown(cfg, tmp_path, monkeypatch):
    paths, listed = files(tmp_path, **{"a.txt": b"a"})
    approve_with_files(cfg, "a1", listed)
    monkeypatch.chdir(tmp_path / "files")
    decision, why = mg.decide(cfg, send_with("a.txt"), NOW)
    assert decision == "refused" and "a.txt is not an absolute path" in why
    assert mg.decide(cfg, send_with(paths["a.txt"]), NOW) == ("approval", "a1.json")


def _verifier(tmp_path, body: str) -> list[str]:
    """A verify command: a Python script whose behaviour is `body`, given the request as `req`."""
    script = tmp_path / "verify.py"
    script.write_text("import json, sys\nreq = json.load(sys.stdin)\n"
                      f"open({str(tmp_path / 'asked.json')!r}, 'w').write(json.dumps(req))\n" + body)
    return [sys.executable, str(script)]


def test_with_verify_a_hand_written_approval_file_lets_nothing_through(cfg, tmp_path):
    approve(cfg, "written-by-the-session")
    cfg["verify"] = _verifier(tmp_path, "print('no'); sys.exit(1)\n")
    decision, why = mg.decide(cfg, call(to="someone@example.org", thread_id=None), NOW)
    assert decision == "refused" and "approval check did not allow this exact message" in why
    assert not json.loads(open(f"{cfg['approvals']}/written-by-the-session.json").read()).get("used")


def test_with_verify_a_yes_lets_the_exact_message_through_and_says_what_it_asked(cfg, tmp_path):
    cfg["verify"] = _verifier(tmp_path, "print('allow')\n")
    decision, _why = mg.decide(cfg, call(to="someone@example.org", thread_id=None, body="Hi there"), NOW)
    assert decision == "approval"
    asked = json.loads((tmp_path / "asked.json").read_text())
    assert asked["recipients"] == ["someone@example.org"] and asked["account"] == "work" and asked["thread"] == ""
    assert asked["body_sha256"] == hashlib.sha256(b"Hi there").hexdigest() and asked["spend"] is True


@pytest.mark.parametrize("body", [
    "print('allow but late'); sys.exit(0)\n",       # a first line that is not exactly allow
    "print('allow'); sys.exit(3)\n",                 # allow with a failing exit
    "raise SystemExit('crashed')\n",                 # a crash
    "import time; time.sleep(30)\n",                 # no answer in time
])
def test_with_verify_anything_but_a_clean_allow_refuses(cfg, tmp_path, monkeypatch, body):
    from claude_ops.hooks import permission_request
    monkeypatch.setattr(permission_request, "VERIFY_S", 1.0)
    cfg["verify"] = _verifier(tmp_path, body)
    assert mg.decide(cfg, call(to="someone@example.org", thread_id=None), NOW)[0] == "refused"


def test_with_verify_observe_mode_asks_without_spending_and_refuses_nothing(cfg, tmp_path):
    cfg["mode"], cfg["verify"] = "observe", _verifier(tmp_path, "print('no'); sys.exit(1)\n")
    assert mg.decide(cfg, call(to="someone@example.org", thread_id=None), NOW)[0] == "would-refuse"
    assert json.loads((tmp_path / "asked.json").read_text())["spend"] is False


def test_with_verify_a_rule_still_passes_without_asking(cfg, tmp_path):
    cfg["verify"] = _verifier(tmp_path, "print('no'); sys.exit(1)\n")
    assert mg.decide(cfg, call(), NOW) == ("rule", "weekly report")
    assert not (tmp_path / "asked.json").exists()


@pytest.mark.parametrize("command", [None, [], "", ["/path/to/nothing"], [1]])
def test_a_verify_that_names_no_command_refuses_and_never_opens_the_folder(cfg, command):
    approve(cfg, "written-by-the-session")
    cfg["verify"] = command
    assert mg.decide(cfg, call(to="someone@example.org", thread_id=None), NOW)[0] == "refused"


def test_verify_is_told_every_attached_file_and_is_not_asked_when_one_cannot_be_read(cfg, tmp_path):
    cfg["verify"] = _verifier(tmp_path, "print('allow')\n")
    asked, bill = tmp_path / "asked.json", tmp_path / "bill.pdf"
    bill.write_bytes(b"a bill")

    def send(attachments):
        asked.unlink(missing_ok=True)
        return mg.decide(cfg, call(to="someone@example.org", thread_id=None, attachments=attachments), NOW)

    assert send([str(bill)])[0] == "approval"
    assert json.loads(asked.read_text())["attachments"] == [
        {"path": str(bill), "sha256": hashlib.sha256(b"a bill").hexdigest(), "options": {}}]
    assert send(None)[0] == "approval" and json.loads(asked.read_text())["attachments"] == []
    for attachments, words in ((["bill.pdf"], "not an absolute path"), ([str(tmp_path / "gone")], "cannot be read"),
                               ("[not json", "cannot be read as a list")):
        decision, why = send(attachments)
        assert decision == "refused" and words in why and not asked.exists()


@pytest.mark.parametrize("name", ["to", "cc", "bcc", "subject", "in_reply_to", "references"])
@pytest.mark.parametrize("line_break", ["\n", "\r\n", "\r"])
def test_a_line_break_in_a_header_argument_is_refused_whatever_allows_the_send(cfg, tmp_path, name, line_break):
    value = {"to": "reports@example.org", "subject": "Week 43"}.get(name, "reports@example.org")
    ti = call(**{name: f"{value}{line_break}Bcc: reports@example.org"})
    decision, why = mg.decide(cfg, ti, NOW)                 # a rule allows every address in it
    assert decision == "refused" and f"the argument {name} holds a line break" in why
    cfg["verify"] = _verifier(tmp_path, "print('allow')\n")
    assert mg.decide(cfg, ti, NOW)[0] == "refused" and not (tmp_path / "asked.json").exists()
    cfg["mode"] = "observe"
    assert mg.decide(cfg, ti, NOW)[0] == "would-refuse"


def test_what_is_said_about_a_file_may_hold_no_line_break_and_a_body_may(cfg, tmp_path):
    bill = tmp_path / "bill.pdf"
    bill.write_bytes(b"a bill")
    named = [{"path": str(bill), "filename": "a.pdf\nBcc: eve@example.org"}]
    for given in (named, json.dumps(named)):
        decision, why = mg.decide(cfg, call(attachments=given), NOW)
        assert decision == "refused" and "the argument attachments holds" in why
    plain = call(body="One.\n\nBcc: is a word here.\r\n", attachments=[{"path": str(bill), "filename": "a.pdf"}, str(bill)])
    assert mg.decide(cfg, plain, NOW)[0] == "rule"


HIDDEN = "\nBcc: eve@example.org"


@pytest.mark.parametrize("name, value", [
    ("subject", ["Week 43" + HIDDEN]),
    ("references", ["<a@example.org>", "<b@example.org>" + HIDDEN]),
    ("subject", {"text": "Week 43" + HIDDEN}),
    ("to", json.dumps(["reports@example.org" + HIDDEN])),
    ("attachments", [{"path": "/tmp/a.pdf", "filename": ["a.pdf" + HIDDEN]}]),
    ("attachments", {"path": "/tmp/a.pdf", "filename": "a.pdf" + HIDDEN}),
    ("attachments", json.dumps({"path": "/tmp/a.pdf", "content_type": "text/plain" + HIDDEN})),
    ("attachments", "/tmp/a.pdf" + HIDDEN),
    ("attachments", [{"path": "/tmp/a.pdf", "filename" + HIDDEN: "a.pdf"}]),
    ("subject", {"Week 43" + HIDDEN: 1}),
])
def test_a_line_break_is_found_inside_a_list_or_an_object(cfg, name, value):
    decision, why = mg.decide(cfg, call(**{name: value}), NOW)
    assert decision == "refused" and f"the argument {name} holds a line break" in why


@pytest.mark.parametrize("sign", ["\x00", "\x0b", "\x0c", "\x1b", "\x7f", "\x85", "\u2028", "\u2029"])
def test_another_control_character_is_refused_and_a_tab_or_another_script_is_not(cfg, sign):
    assert mg.decide(cfg, call(subject=f"Week{sign}43"), NOW)[0] == "refused"
    for subject in ("Week\t43", "\u0395\u03b2\u03b4\u03bf\u03bc\u03ac\u03b4\u03b1 43", "Week 43 \U0001f600", "Week\u00a043", "[1] a \\n b"):
        assert mg.decide(cfg, call(subject=subject), NOW)[0] == "rule"


def test_a_draft_may_not_hold_a_hidden_header_either(cfg, monkeypatch, capsys):
    monkeypatch.setattr(mg, "load", lambda argv: cfg)
    for tool in cfg["draft_tools"]:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call(tool, subject="Week 43" + HIDDEN))))
        assert mg.main([]) == 2 and "the argument subject holds a line break" in capsys.readouterr().err
    assert mg.decide(cfg, call(DRAFT, subject="Week 43", body="One.\nTwo."), NOW) == ("draft", "")
    cfg["mode"] = "observe"
    assert mg.decide(cfg, call(DRAFT, subject="Week 43" + HIDDEN), NOW)[0] == "would-refuse"


@pytest.mark.parametrize("tool, mode, code", [(SEND, "enforce", 2), (SEND, "observe", 0), (DRAFT, "enforce", 0),
                                              ("mcp__mail__search", "enforce", 0)])
def test_a_send_the_guard_cannot_read_is_refused_and_no_other_call_is(cfg, monkeypatch, capsys, tool, mode, code):
    cfg["mode"] = mode
    monkeypatch.setattr(mg, "load", lambda argv: cfg)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_name": tool, "tool_input": ["a private word"]})))
    assert mg.main([]) == code
    said = capsys.readouterr().err
    assert ("could not read this send" in said) == (code == 2) and "private" not in said


def test_a_refusal_stands_when_its_log_line_cannot_be_made(cfg, monkeypatch):
    monkeypatch.setattr(mg, "load", lambda argv: cfg)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call(subject="a" + HIDDEN, body="\ud800"))))
    assert mg.main([]) == 2


def test_verify_is_told_which_field_each_person_is_in(cfg, tmp_path):
    cfg["verify"] = _verifier(tmp_path, "print('allow')\n")

    def asked(**fields):
        assert mg.decide(cfg, call(**{"to": "Ann <ann@example.org>", "thread_id": None, **fields}), NOW)[0] == "approval"
        return json.loads((tmp_path / "asked.json").read_text())

    hidden, shown = asked(bcc="Bo@example.org"), asked(cc="Bo@example.org")
    assert hidden["recipients"] == shown["recipients"] == ["ann@example.org", "bo@example.org"]
    assert (hidden["to"], hidden["cc"], hidden["bcc"]) == (["ann@example.org"], [], ["bo@example.org"])
    assert (shown["to"], shown["cc"], shown["bcc"]) == (["ann@example.org"], ["bo@example.org"], [])
    twice = asked(to="ann@example.org, Ann <ANN@example.org>", bcc="ann@example.org")
    assert twice["to"] == twice["bcc"] == twice["recipients"] == ["ann@example.org"]


def test_verify_is_told_the_subject_and_every_other_argument_as_given(cfg, tmp_path):
    cfg["verify"] = _verifier(tmp_path, "print('allow')\n")
    bill = tmp_path / "bill.pdf"
    bill.write_bytes(b"a bill")
    files = [{"path": str(bill), "filename": "other.pdf"}, str(bill)]
    for given in (files, json.dumps(files)):
        mg.decide(cfg, call(to="ann@example.org", thread_id=None, subject="Re:  Two", html=True, note={"a": [1]},
                            attachments=given), NOW)
        asked = json.loads((tmp_path / "asked.json").read_text())
        assert asked["subject"] == "Re:  Two" and asked["options"] == {"html": True, "note": {"a": [1]}}
        assert [f["options"] for f in asked["attachments"]] == [{"filename": "other.pdf"}, {}]


def test_the_log_names_the_options_and_never_holds_their_text(cfg, tmp_path):
    bill = tmp_path / "bill.pdf"
    bill.write_bytes(b"a bill")
    ti = call(html=True, quote_original=False, in_reply_to="<private words>",
              attachments=[{"path": str(bill), "filename": "private words.pdf"}])
    mg.write_log(cfg, ti, "draft", "", NOW)
    mg.write_log(cfg, call(), "draft", "", NOW)
    text = open(cfg["log"]).read()
    first, second = map(json.loads, text.splitlines())
    assert first["options"] == {"html": True, "quote_original": False, "in_reply_to": "str"}
    assert first["attachments"][0]["options"] == {"filename": "str"}
    assert "private words" not in text and "options" not in second


def test_an_error_s_own_text_is_never_shown_and_broken_settings_are_named(cfg, monkeypatch, capsys):
    def fails(*_a):
        raise KeyError("a private word")

    monkeypatch.setattr(mg, "load", lambda argv: cfg)
    monkeypatch.setattr(mg, "decide", fails)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call())))
    assert mg.main([]) == 2
    said = capsys.readouterr().err
    assert "(KeyError)" in said and "private" not in said and "settings or an approval record" in said


@pytest.mark.parametrize("given", [{"subject": "Hi \ud83d"}, {"note": "\ud83d"}, {"body": "\ud83d"}])
def test_half_a_character_is_never_a_way_past_the_guard(cfg, tmp_path, monkeypatch, capsys, given):
    cfg["verify"] = _verifier(tmp_path, "print('allow')\n")     # it would allow what it is asked about
    monkeypatch.setattr(mg, "load", lambda argv: cfg)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call(to="ann@example.org", thread_id=None, **given))))
    assert mg.main([]) == 2 and capsys.readouterr().err.startswith("Blocked:")


def test_the_log_keeps_the_line_of_a_message_with_half_a_character(cfg):
    mg.write_log(cfg, call(subject="Hi \ud83d"), "rule", "", NOW)
    assert json.loads(open(cfg["log"]).read())["decision"] == "rule"
