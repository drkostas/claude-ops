from claude_ops.mail_facts import (
    amounts_in,
    facts_of,
    matches,
    organisation_of,
    topics_in,
)


def rec(frm, subject, preview="", mailbox="work", mid="m1", known=(), **extra):
    return facts_of({"From": frm, "Subject": subject, "Date": "Mon, 07 Dec 2026 10:00:00 +0000", **extra},
                    preview, mailbox=mailbox, message_id=mid, thread_id="t1", known=known)


def test_organisation_from_the_domain_and_not_from_a_mail_service():
    assert organisation_of("billing.example.co.uk") == "Example"
    assert organisation_of("acme.com") == "Acme"
    assert organisation_of("gmail.com") is None
    assert organisation_of("mail.com") is None
    assert organisation_of("localhost") is None


def test_amounts_read_both_number_styles_and_need_a_currency():
    assert amounts_in("Total $20.00, tax included") == [{"value": "20.00", "currency": "USD"}]
    assert amounts_in("Ποσό: 1.580,00 EUR") == [{"value": "1580.00", "currency": "EUR"}]
    assert amounts_in("€1,580.50 and 12 EUR") == [{"value": "1580.50", "currency": "EUR"},
                                                  {"value": "12.00", "currency": "EUR"}]
    # near misses: an order number and a year are numbers with no currency
    assert amounts_in("Order 1234 placed in 2026") == []


def test_topics_and_their_near_misses():
    assert topics_in("Your receipt from Acme #2041-7734") == ["receipt"]
    assert topics_in("Your payment failed") == ["payment failed"]
    assert topics_in("Your card was declined") == ["card declined"]
    # near misses: "declined" with no card, and "statement" of intent is still a statement word,
    # so only the card one is checked as a miss
    assert "card declined" not in topics_in("We declined your meeting invitation")
    assert topics_in("Lunch on Friday?") == []


def test_a_caller_adds_its_own_topic():
    assert topics_in("Your parcel has shipped", topics={"shipping": [r"\bshipped\b"]}) == ["shipping"]


def test_a_record_holds_references_and_no_message_text():
    r = rec("Acme Billing <invoice+statements@acme.com>", "Your receipt from Acme",
            "Amount paid $20.00 for the Pro plan, card ending 4242")
    assert r["ref"] == {"mailbox": "work", "id": "m1", "thread": "t1"}
    assert r["organisations"] == ["Acme"] and r["amounts"] == [{"value": "20.00", "currency": "USD"}]
    assert r["topics"] == ["receipt"]
    flat = repr(r)
    assert "Pro plan" not in flat and "4242" not in flat  # the preview's words are not kept


def test_an_automated_sender_on_a_mail_platform_still_names_its_organisation():
    r = rec("Acme <no-reply@mailer.sendservice.net>", "Your payment failed", "We could not charge $20.00")
    assert r["organisations"][0] == "Acme" and r["automated"] is True


def test_searching_one_company_finds_each_kind_of_its_mail_and_nothing_else():
    work = [
        rec("Acme <invoice+statements@acme.com>", "Your receipt from Acme #1", "$20.00", mid="a1"),
        rec("Acme <no-reply@acme.com>", "Your payment failed", "$20.00", mid="a2"),
        rec("Bank Alerts <alerts@bank.example>", "Card declined", "Your card payment to ACME was declined",
            mid="a3", known=["Acme"]),
        rec("Other Co <billing@other.example>", "Your receipt", "€5.00", mid="o1"),
    ]
    # the card decline names Acme only in its text, and the known list finds it there
    found = [r["ref"]["id"] for r in work if matches(r, "acme")]
    assert found == ["a1", "a2", "a3"]
    assert [r["ref"]["id"] for r in work if matches(r, "card declined")] == ["a3"]
    # a near miss for the search: a person whose name holds the term is found as a person, not missed
    assert matches(rec("Jo Acmeson <jo@gmail.com>", "Lunch?"), "acme")
    assert not matches(rec("Jo Smith <jo@gmail.com>", "Lunch?"), "acme")


def test_people_carry_their_role_and_a_bad_address_is_left_out():
    r = rec("Ana <ana@example.org>", "Hello", To="Bo <bo@example.net>, undisclosed-recipients:;",
            Cc="cara@example.com")
    assert [(p["address"], p["role"]) for p in r["people"]] == [
        ("ana@example.org", "from"), ("bo@example.net", "to"), ("cara@example.com", "cc")]


def test_a_known_name_is_matched_as_a_whole_word_only():
    assert "Acme" in rec("Bank <alerts@bank.example>", "Card declined", "payment to Acme Ltd", known=["Acme"])["organisations"]
    # near miss: the name inside a longer word is not the organisation
    assert "Acme" not in rec("Bank <alerts@bank.example>", "Card declined", "payment to Acmeworks", known=["Acme"])["organisations"]
