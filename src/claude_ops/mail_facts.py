"""Name the facts in a message without keeping the message: who, which organisation, how much, what about.

An index of a mailbox is useful ("every receipt from one company, with its amount") and risky, since
a copy of every message is a second mailbox to protect. This module reads one message's headers and a
short preview (Gmail's snippet, or the first lines of the text) and returns only references: the
people and organisations it names, the amounts it states, the topics it is about, and where the
message is (mailbox, id, thread). The text it read is not returned, so an index built from these
records holds no message text.

    from claude_ops.mail_facts import facts_of, matches
    rec = facts_of({"From": "Example Billing <billing@example.org>", "Subject": "Your receipt #1234",
                    "Date": "Mon, 07 Dec 2026 10:00:00 +0000"},
                   "Total paid $20.00", mailbox="work", message_id="18c...", thread_id="18c...")
    rec["organisations"]   # ["Example"]
    rec["amounts"]         # [{"value": "20.00", "currency": "USD"}]
    rec["topics"]          # ["receipt"]
    matches(rec, "example")   # True

The topics and the free-mail domains are configuration with defaults, so a caller adds its own
(`topics={"shipping": [r"\\bshipped\\b"]}`). Which mailboxes are indexed at all is the caller's
decision, and nothing here reads a mailbox (see `claude_ops.gmail`) or writes anything.
"""
from __future__ import annotations

import re
from email.utils import getaddresses, parseaddr

from .mailsort import is_automated

#: what a message is about, each a list of patterns read from the subject and the preview
TOPICS: dict[str, list[str]] = {
    "receipt": [r"\breceipt\b", r"\bpayment (?:received|confirmation|successful)\b", r"\bthanks? for your (?:payment|purchase|order)\b"],
    "invoice": [r"\binvoice\b"],
    "payment failed": [r"\bpayment (?:failed|failure|was unsuccessful|could not be processed|declined)\b",
                       r"\bunable to (?:charge|process (?:your )?payment)\b", r"\bfailed payment\b"],
    "card declined": [r"\bcard (?:was |has been )?declined\b", r"\bdeclined\b.*\bcard\b"],
    "refund": [r"\brefund(?:ed)?\b"],
    "subscription": [r"\bsubscription\b", r"\brenew(?:al|s|ed)\b"],
    "statement": [r"\bstatement\b"],
}

#: domains of mail services, which say nothing about an organisation
FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com",
             "icloud.com", "me.com", "proton.me", "protonmail.com", "aol.com", "gmx.com", "mail.com"}

#: second-level labels that sit under a country code (example.co.uk names "example")
_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu"}
#: the first label of a sending subdomain, which is a service and not the organisation
_SERVICE_LABELS = {"mail", "email", "e", "em", "info", "news", "billing", "notifications", "accounts",
                   "mailer", "bounce", "send", "app", "my", "support", "messages"}

_CURRENCY = {"$": "USD", "€": "EUR", "£": "GBP", "usd": "USD", "eur": "EUR", "gbp": "GBP", "chf": "CHF"}
_NUMBER = r"\d{1,3}(?:[.,\s]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_AMOUNT = re.compile(
    rf"(?P<pre>[$€£]|\b(?:USD|EUR|GBP|CHF)\b)\s?(?P<a>{_NUMBER})"
    rf"|(?P<b>{_NUMBER})\s?(?P<post>[$€£]|\b(?:USD|EUR|GBP|CHF)\b)", re.IGNORECASE)


def organisation_of(domain: str, free_mail=FREE_MAIL) -> str | None:
    """The organisation a sending domain names, as a capitalised word, or None for a mail service.
    "billing.example.co.uk" is "Example", and "gmail.com" is None."""
    labels = [x for x in domain.lower().strip(".").split(".") if x]
    if len(labels) < 2 or ".".join(labels[-2:]) in free_mail or domain.lower() in free_mail:
        return None
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL:
        core = labels[-3]
    else:
        core = labels[-2]
    if core in _SERVICE_LABELS:
        return None
    return core[:1].upper() + core[1:]


def _plain(number: str) -> str:
    """"1.580,00", "1,580.00" and "1 580,00" all read as "1580.00"; "20" as "20.00"."""
    n = number.replace(" ", "")
    last_dot, last_comma = n.rfind("."), n.rfind(",")
    dec = max(last_dot, last_comma)
    if dec != -1 and len(n) - dec - 1 in (1, 2):
        whole, frac = n[:dec], n[dec + 1:]
    else:
        whole, frac = n, ""
    whole = re.sub(r"[.,]", "", whole)
    return f"{int(whole or 0)}.{(frac + '00')[:2]}"


def amounts_in(text: str) -> list[dict]:
    """Every amount with a currency in `text`, in order and without repeats, each
    {"value": "1580.00", "currency": "EUR"}. A number with no currency beside it is not an amount."""
    out: list[dict] = []
    for m in _AMOUNT.finditer(text or ""):
        sym = (m.group("pre") or m.group("post")).lower()
        rec = {"value": _plain(m.group("a") or m.group("b")), "currency": _CURRENCY[sym]}
        if rec not in out:
            out.append(rec)
    return out


def topics_in(text: str, topics=None) -> list[str]:
    """The topics whose patterns match `text`, in the order `topics` lists them."""
    table = TOPICS if topics is None else {**TOPICS, **topics}
    return [name for name, pats in table.items()
            if any(re.search(p, text or "", re.IGNORECASE) for p in pats)]


def facts_of(headers: dict, preview: str = "", *, mailbox: str, message_id: str,
             thread_id: str | None = None, topics=None, free_mail=FREE_MAIL, known=()) -> dict:
    """The facts of one message as references, with no text of the message.

    `headers` is a dict of header name to value (From, To, Cc, Subject, Date are read), and `preview`
    is text the caller already has, a snippet or the start of the body. A snippet is often too short to
    hold the amount or the company a bank notice is about, so pass the first part of the body when it
    matters. It is read here and dropped, never returned. The record is {"ref": {"mailbox", "id",
    "thread"}, "date", "people", "organisations", "amounts", "topics", "automated"}. People are
    {"name", "address", "role"} with role from, to or cc. An organisation comes from each sender and
    recipient domain that is not a mail service, and from the sender's display name when the sender is
    automated, so "Example Billing <no-reply@mailer.example-mail.net>" still names "Example".
    `known` lists organisation names to look for in the subject and preview as whole words, for the
    mail that names a company only in its text (a bank's notice that a card payment to it was
    declined). The name is returned as `known` spells it.
    """
    h = {k.lower(): v for k, v in (headers or {}).items()}
    people, orgs = [], []
    for role in ("from", "to", "cc"):
        for name, addr in getaddresses([h.get(role, "")]):
            if not addr or "@" not in addr:
                continue
            people.append({"name": name.strip() or None, "address": addr.lower(), "role": role})
            org = organisation_of(addr.rsplit("@", 1)[1], free_mail)
            if org and org not in orgs:
                orgs.append(org)
    sender_name, _ = parseaddr(h.get("from", ""))
    if sender_name and is_automated(headers):
        first = re.split(r"[\s,]", sender_name.strip())[0]
        if first and first[:1].isupper() and first not in orgs and not any(o.lower() == first.lower() for o in orgs):
            orgs.insert(0, first)
    subject = h.get("subject", "")
    seen = f"{subject}\n{preview or ''}"
    for name in known:
        if name and name not in orgs and re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", seen, re.IGNORECASE):
            orgs.append(name)
    return {
        "ref": {"mailbox": mailbox, "id": message_id, "thread": thread_id},
        "date": h.get("date"),
        "people": people,
        "organisations": orgs,
        "amounts": amounts_in(seen),
        "topics": topics_in(seen, topics),
        "automated": is_automated(headers),
    }


def matches(record: dict, term: str) -> bool:
    """Whether a record names `term`, case aside, as an organisation, a person's name or address, or
    a topic. It never reads message text, since a record holds none."""
    t = term.lower().strip()
    if not t:
        return False
    hay = [*(o.lower() for o in record.get("organisations", [])), *(x.lower() for x in record.get("topics", []))]
    for p in record.get("people", []):
        hay += [(p.get("name") or "").lower(), (p.get("address") or "").lower()]
    return any(t in x for x in hay if x)
