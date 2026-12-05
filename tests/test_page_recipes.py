"""page_recipes: European amounts and dates, and a runner in which a figure that could not be read is
unknown and never zero."""
from decimal import Decimal

from claude_ops import page_recipes as R


def test_a_european_amount_is_read_exactly():
    assert R.parse_amount("Total 1.234,56 €") == Decimal("1234.56")
    assert R.parse_amount("0,00 €") == Decimal("0.00")
    assert R.parse_amount("-12,50") == Decimal("-12.50")
    assert R.amounts("a 1,00 b 2.000.000,10") == [Decimal("1.00"), Decimal("2000000.10")]


def test_text_with_no_amount_is_none_not_zero():
    assert R.parse_amount("") is None
    assert R.parse_amount(None) is None
    assert R.parse_amount("no figures here") is None


def test_the_other_way_of_writing_is_no_amount_rather_than_a_wrong_one():
    assert R.parse_amount("1,234.56") is None
    assert R.parse_amount("12,345") is None


def test_dates_are_iso_and_a_non_day_is_none():
    assert R.parse_date("due 05/12/2026") == "2026-12-05"
    assert R.parse_date("due 5.1.2027.") == "2027-01-05"
    assert R.parse_date("due 31/02/2026") is None
    assert R.parse_date("nothing") is None


def test_after_takes_the_last_marker_and_none_when_missing():
    assert R.after("a|M|b|M|c", "M") == "|c"
    assert R.after("a b", "M") is None


def test_a_labelled_amount_is_on_its_line_or_the_next():
    text = "Overdue 10,00 €\nPenalties\n3,50 €\nOther"
    assert R.labelled_amount(text, "Overdue") == Decimal("10.00")
    assert R.labelled_amount(text, "Penalties") == Decimal("3.50")
    assert R.labelled_amount(text, "Missing") is None


def recipe():
    def debts(text):
        body = R.after(text, "More")
        if body is None:
            raise R.Unreadable("the page has no More marker")
        return {"amount": R.labelled_amount(body, "Overdue")}
    return R.Recipe("example.org", [R.Page("debts", "/d"), R.Page("refunds", "/r")],
                    {"debts": debts, "refunds": lambda t: {"amount": R.parse_amount(t)}})


def reader(pages):
    return lambda page: pages[page.name]


def test_every_page_read_gives_a_total():
    got = R.run(recipe(), reader({"debts": {"ok": True, "text": "More\nOverdue 10,00 €"},
                                  "refunds": {"ok": True, "text": "0,00 €"}}))
    assert got["unknown"] == [] and got["total_owed"] == "10.00"
    assert got["sections"]["debts"] == {"status": "read", "amount": "10.00"}


def test_a_zero_the_page_said_is_zero():
    got = R.run(recipe(), reader({"debts": {"ok": True, "text": "More\nOverdue 0,00 €"},
                                  "refunds": {"ok": True, "text": "0,00 €"}}))
    assert got["total_owed"] == "0.00"


def test_a_page_that_did_not_load_is_unknown_and_the_total_is_none():
    got = R.run(recipe(), reader({"debts": {"ok": False, "why": "signed out"},
                                  "refunds": {"ok": True, "text": "0,00 €"}}))
    assert got["sections"]["debts"] == {"status": "unknown", "why": "signed out"}
    assert got["unknown"] == ["debts"] and got["total_owed"] is None


def test_a_changed_page_is_unknown_not_empty():
    got = R.run(recipe(), reader({"debts": {"ok": True, "text": "Overdue 10,00 €"},
                                  "refunds": {"ok": True, "text": "0,00 €"}}))
    assert got["sections"]["debts"]["status"] == "unknown" and got["total_owed"] is None


def test_a_page_with_no_amount_where_one_is_expected_is_unknown():
    got = R.run(recipe(), reader({"debts": {"ok": True, "text": "More\nOverdue"},
                                  "refunds": {"ok": True, "text": "0,00 €"}}))
    assert got["sections"]["debts"]["status"] == "unknown" and got["total_owed"] is None


def test_a_reader_that_raises_or_a_broken_step_is_unknown():
    def boom(page):
        raise RuntimeError("tab gone")
    got = R.run(recipe(), boom)
    assert set(got["unknown"]) == {"debts", "refunds"} and got["total_owed"] is None
    bad = R.Recipe("x", [R.Page("p", "/")], {"p": lambda t: 1 / 0})
    assert R.run(bad, lambda p: {"ok": True, "text": "t"})["sections"]["p"]["status"] == "unknown"
    nostep = R.Recipe("x", [R.Page("p", "/")], {})
    assert R.run(nostep, lambda p: {"ok": True, "text": "t"})["unknown"] == ["p"]
