from claude_ops.mailsort import (Sorter, address, contact_of, domain, gitguardian_incidents, is_automated, is_bulk,
                                 matches, neon_usage, vercel_deploy_failed)

SORTER = Sorter(kinds={"scanner": ["gitguardian.com"], "platform": ["neon.tech", "vercel.com"]},
                names={"widget": ["widget-cli"], "gadget": []},
                has_reader=["github.com", "watcher@example.net"], own=["me@example.org"])


def test_address_and_domain():
    assert address("Ana Example <Ana@Example.ORG>") == "ana@example.org"
    assert domain('"Alerts" <alerts@email.example.com>') == "email.example.com"
    assert address("") == "" and domain("nobody") == ""


def test_a_kind_sender_wins_and_subdomains_count():
    got = SORTER.sort({"From": "Neon Alerts <alerts@email.neon.tech>", "Subject": "Compute"}, "nothing")
    assert (got.kind, got.names) == ("platform", [])
    got = SORTER.sort({"from": "security@gitguardian.com", "subject": "acme/widget - 1 incident"}, "")
    assert (got.kind, got.names) == ("scanner", ["widget"])


def test_a_person_naming_a_project():
    got = SORTER.sort({"From": "Ana <ana@example.com>", "Subject": "About widget-cli"}, "Hi, I tried it.")
    assert (got.kind, got.names, got.sender) == ("person", ["widget"], "ana@example.com")


def test_names_are_whole_words():
    assert SORTER.names_in("widgetry and gadgets") == []
    assert SORTER.names_in("the widget.") == ["widget"]
    assert SORTER.names_in("Gadget and WIDGET") == ["widget", "gadget"]
    assert SORTER.names_in("see widget.io for more") == []


def test_left_alone():
    assert SORTER.sort({"From": "me@example.org", "Subject": "widget"}).why == "the user's own mail"
    assert SORTER.sort({"From": "GitHub <notifications@github.com>", "Subject": "widget"}).kind is None
    assert SORTER.sort({"From": "watcher@example.net", "Subject": "widget"}).kind is None
    assert SORTER.sort({"From": "ana@example.com", "Subject": "lunch?"}).kind is None
    news = {"From": "Weekly <news@example.com>", "Subject": "lunch news"}
    assert SORTER.sort(news).kind is None


def test_automated_mail_naming_a_project_is_a_mention():
    pitch = {"From": "Bo <bo@mail.example.net>", "Subject": "widget commit 0a1b2c3",
             "List-Unsubscribe": "<https://mail.example.net/u>"}
    got = SORTER.sort(pitch, "I read your commit")
    assert (got.kind, got.names) == ("mention", ["widget"])


def test_is_automated():
    assert is_automated({"From": "no-reply@example.com"})
    assert is_automated({"From": "notifications+abc@example.com"})
    assert is_automated({"From": "ana@example.com", "List-Unsubscribe": "<mailto:x@example.com>"})
    assert is_automated({"From": "ana@example.com", "Precedence": "bulk"})
    assert is_automated({"From": "ana@example.com", "Auto-Submitted": "auto-generated"})
    assert not is_automated({"From": "ana@example.com", "Auto-Submitted": "no"})
    assert not is_automated({"From": "Ana <ana@example.com>"})


def test_a_no_reply_word_anywhere_in_the_local_part_is_automated():
    for sender in ("star.notifier.noreply@example.com", "github-noreply@example.com",
                   "alerts.noreply@example.com", "app_do-not-reply@example.com", "a+no.reply@example.com"):
        assert is_automated({"From": sender}), sender
    for sender in ("replyguy@example.com", "noreplyfan@example.com", "jane.team@example.com",
                   "ana.reply@example.com"):
        assert not is_automated({"From": sender}), sender
    # a known contact is judged by the headers alone
    assert not is_automated({"From": "star.notifier.noreply@example.com"}, by_name=False)


def test_is_bulk():
    assert is_bulk(["INBOX", "CATEGORY_PROMOTIONS"])
    assert not is_bulk(["INBOX", "CATEGORY_UPDATES"]) and not is_bulk(None)


def test_neon_usage_compute():
    full = ("Your compute limit is exceeded Your project quiet-river-123 ( https://console.example ) has used "
            "100% of its 100 CU-hour monthly compute allowance. Apps for this project may fail to connect.")
    assert neon_usage("You've used all your monthly compute allowance", full) == {
        "project": "quiet-river-123", "metric": "compute", "pct": 100.0, "used": None, "allowance": 100.0,
        "unit": "CU-hours"}
    near = ("You're almost out of compute Your project demo-db ( <url> ) has used 80% (80.2 CU-hours) of its "
            "100 CU-hour monthly compute allowance.")
    assert neon_usage("You've used 80% of your monthly compute allowance", near)["used"] == 80.2
    assert neon_usage("Neon Changelog", "Realtime is here") is None


def test_neon_usage_transfer():
    full = "Your project demo-db ( <url> ) has used 100% of its monthly 5 GB network transfer allowance."
    assert neon_usage("You've used all your monthly public network transfer", full) == {
        "project": "demo-db", "metric": "transfer", "pct": 100.0, "used": None, "allowance": 5.0, "unit": "GB"}
    near = "Your project demo-db ( <url> ) has used 96% (4.8 GB) of its 5 GB monthly public network transfer allowance."
    got = neon_usage("You've used 96% of your monthly public network transfer", near)
    assert (got["metric"], got["pct"], got["used"], got["allowance"]) == ("transfer", 96.0, 4.8, 5.0)


def test_vercel_deploy_failed():
    text = ("Production deployment failed Hello, ana. The production deployment for project widget-web "
            "failed on branch main at commit 7b7bc90. Git provider error")
    assert vercel_deploy_failed("Production deployment failed for widget-web", text) == {
        "project": "widget-web", "target": "production", "branch": "main", "commit": "7b7bc90"}
    assert vercel_deploy_failed("Preview deployment failed for w", "")["commit"] is None
    assert vercel_deploy_failed("Watch the livestream", text) is None


def test_gitguardian_incidents():
    one = ("GitGuardian security alert 1 internal secret incident detected! Generic Password "
           "2026-01-10 09:58:27 AM (UTC) See on GitGuardian acme/​widget (commit cf72ea4) See on GitHub "
           "GitGuardian is an automated secrets detection service.")
    assert gitguardian_incidents("acme/widget - 1 internal incident detected", one) == [
        {"kind": "Generic Password", "repo": "acme/widget", "commit": "cf72ea4"}]
    two = ("GitGuardian security alert 2 internal secret incidents detected! Generic Password 2026-01-12 "
           "11:51:34 AM (UTC) See on GitGuardian acme/widget (commit f539d3b) See on GitHub acme/widget "
           "(commit 0a1b2c3) See on GitHub And 2 other occurrences Username Password 2026-01-12 11:51:34 AM "
           "(UTC) See on GitGuardian acme/gadget (commit 1234abc) See on GitHub")
    assert gitguardian_incidents("acme/widget - 2 internal incidents detected", two) == [
        {"kind": "Generic Password", "repo": "acme/widget", "commit": "f539d3b"},
        {"kind": "Generic Password", "repo": "acme/widget", "commit": "0a1b2c3"},
        {"kind": "Username Password", "repo": "acme/gadget", "commit": "1234abc"}]
    assert gitguardian_incidents("Historical Scan Report - 0 Secrets", one) == []


CONTACTS = [{
    "name": "the firm",
    "senders": ["firm.example", "ana@partner.example"],
    "people": ["info@small.example"],
    "except_senders": ["accounts@firm.example"],
    "except_subjects": ["Monthly statement"],
    "except_text": ["forward the matching invoice"],
}]


def test_matches_takes_an_address_a_domain_and_a_subdomain():
    assert matches("Ana <ana@mail.firm.example>", ["firm.example"])
    assert matches("ana@partner.example", ["ana@partner.example"])
    assert not matches("bob@partner.example", ["ana@partner.example"])


def test_a_contact_who_writes_names_no_project_and_still_counts():
    assert contact_of({"From": "Sam <sam.lee@firm.example>", "Subject": "Quick question"}, CONTACTS) is CONTACTS[0]
    assert contact_of({"From": "Ana <ana@partner.example>", "Subject": "Hello"}, CONTACTS) is CONTACTS[0]


def test_a_stranger_the_users_own_mail_and_bulk_labels_do_not_count():
    assert contact_of({"From": "bob@elsewhere.example", "Subject": "Hello"}, CONTACTS) is None
    assert contact_of({"From": "me@firm.example", "Subject": "Hello"}, CONTACTS, own=["me@firm.example"]) is None
    assert contact_of({"From": "sam@firm.example", "Subject": "Offer"}, CONTACTS, labels=["CATEGORY_PROMOTIONS"]) is None


def test_automated_mail_at_a_contacts_domain_does_not_count():
    assert contact_of({"From": "noreply@firm.example", "Subject": "Hello"}, CONTACTS) is None
    assert contact_of({"From": "sam@firm.example", "Subject": "News", "List-Unsubscribe": "<mailto:x@y>"}, CONTACTS) is None
    assert contact_of({"From": "sam@firm.example", "Subject": "Re", "Auto-Submitted": "auto-replied"}, CONTACTS) is None


def test_a_person_with_an_automated_looking_address_counts_unless_the_headers_say_automated():
    assert is_automated({"From": "info@small.example"})
    assert contact_of({"From": "info@small.example", "Subject": "Your question"}, CONTACTS) is CONTACTS[0]
    assert contact_of({"From": "info@small.example", "Subject": "Digest", "Precedence": "bulk"}, CONTACTS) is None
    assert not is_automated({"From": "info@small.example"}, by_name=False)


def test_a_contacts_own_routine_notices_are_left_out():
    assert contact_of({"From": "accounts@firm.example", "Subject": "Approved"}, CONTACTS) is None
    assert contact_of({"From": "sam@firm.example", "Subject": "Monthly statement for May"}, CONTACTS) is None
    assert contact_of({"From": "sam@firm.example", "Subject": "Invoice"}, CONTACTS,
                      text="Please Forward the Matching Invoice to us") is None
    assert contact_of({"From": "sam@firm.example", "Subject": "Invoice"}, CONTACTS, text="the invoice is attached") is CONTACTS[0]


# --- configured notices ---------------------------------------------------------------------------
import datetime as dt  # noqa: E402

from claude_ops.mailsort import iso_week, notice_of  # noqa: E402

NOTICES = [
    {"name": "approved", "from": ["billing@example.com"], "subject": "Timesheet Approved",
     "find": "Approved At: (?P<at>[0-9/]+ [0-9:]+)", "date": "at", "formats": ["%d/%m/%Y %H:%M"]},
    {"name": "paid", "from": ["example.net"], "subject": "Payment statement"},
    {"name": "sent", "from": ["me@example.org"], "to": ["payroll@example.net"],
     "find": "week ending (?P<we>[0-9]{1,2} [A-Z][a-z]+)", "date": "we", "formats": ["%d %B"]},
]
AT = dt.datetime(2026, 12, 2, 10, 0, tzinfo=dt.timezone.utc)


def test_a_notice_with_a_dated_pattern():
    got = notice_of({"From": "billing@example.com", "Subject": "Timesheet Approved"},
                    "Timesheet ID: 1<br/><strong>Approved At</strong>: 27/11/2026 15:32<br/>", NOTICES, AT)
    assert got["groups"] == {"at": "27/11/2026 15:32"}   # inline markup is taken out, a <br/> ends a word
    got = notice_of({"From": "billing@example.com", "Subject": "timesheet approved"},
                    "Timesheet ID: 1 Approved At: 27/11/2026 15:32", NOTICES, AT)
    assert got == {"name": "approved", "groups": {"at": "27/11/2026 15:32"},
                   "day": dt.date(2026, 11, 27), "week": "2026-W48"}


def test_a_notice_without_a_date_is_the_day_it_was_sent():
    got = notice_of({"From": "Pay Team <pay@mail.example.net>", "Subject": "Payment statement"}, "", NOTICES, AT)
    assert (got["name"], got["day"], got["week"]) == ("paid", dt.date(2026, 12, 2), "2026-W49")
    assert notice_of({"From": "pay@example.net", "Subject": "Payment statement"}, "", NOTICES)["day"] is None


def test_a_sent_notice_needs_its_recipient_and_a_yearless_date_takes_the_nearest_year():
    hdr = {"From": "Me <me@example.org>", "To": '"Payroll, Team" <payroll@example.net>', "Subject": "Re: Invoice"}
    got = notice_of(hdr, "Attaching my invoice for the week ending 29 November, thanks", NOTICES, AT)
    assert (got["name"], got["day"], got["week"]) == ("sent", dt.date(2026, 11, 29), "2026-W48")
    new_year = dt.datetime(2026, 12, 30, tzinfo=dt.timezone.utc)
    assert notice_of(hdr, "week ending 3 January", NOTICES, new_year)["day"] == dt.date(2027, 1, 3)
    assert notice_of({**hdr, "To": "someone@example.com"}, "week ending 29 November", NOTICES, AT) is None


def test_an_unreadable_date_is_unknown_never_guessed():
    got = notice_of({"From": "billing@example.com", "Subject": "Timesheet Approved"},
                    "Approved At: 31/02/2026 10:00", NOTICES, AT)
    assert got["name"] == "approved" and got["day"] is None and got["week"] is None
    assert notice_of({"From": "other@example.com", "Subject": "Timesheet Approved"}, "", NOTICES, AT) is None
    assert iso_week(dt.date(2027, 1, 1)) == "2026-W53"
