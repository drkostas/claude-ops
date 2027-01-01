import datetime

import pytest

from claude_ops import bank_days

D = datetime.date


def test_orthodox_easter_of_known_years():
    assert [bank_days.orthodox_easter(y) for y in (2024, 2025, 2027, 2030)] == [
        D(2024, 5, 5), D(2025, 4, 20), D(2027, 5, 2), D(2030, 4, 28)]


def test_orthodox_easter_refuses_a_year_the_rule_does_not_hold_for():
    for year in (1899, 2100):
        with pytest.raises(ValueError):
            bank_days.orthodox_easter(year)


def test_a_weekend_is_no_banking_day():
    assert [bank_days.is_banking_day(D(2027, 6, n), country="GR") for n in (4, 5, 6, 7)] == [True, False, False, True]


@pytest.mark.parametrize("day", [D(2027, 1, 1), D(2027, 1, 6), D(2027, 3, 25), D(2028, 5, 1), D(2028, 8, 15),
                                 D(2027, 10, 28), D(2028, 12, 25), D(2028, 12, 26)])
def test_a_fixed_holiday_on_a_weekday_is_no_banking_day(day):
    assert day.weekday() < 5
    assert not bank_days.is_banking_day(day, country="GR")


def test_the_holidays_that_follow_easter():
    # Easter Sunday 2027 is 2 May: Clean Monday, Good Friday, Easter Monday and Whit Monday
    for day in (D(2027, 3, 15), D(2027, 4, 30), D(2027, 5, 3), D(2027, 6, 21)):
        assert not bank_days.is_banking_day(day, country="GR"), day
    # the days next to them are ordinary ones
    # (the Tuesday after Easter is taken from 2028, because in 2027 a government may move the holiday of 1 May to it)
    for day in (D(2027, 3, 12), D(2027, 3, 16), D(2027, 4, 29), D(2028, 4, 18), D(2027, 6, 22)):
        assert bank_days.is_banking_day(day, country="GR"), day


def test_western_easter_of_known_years():
    assert [bank_days.western_easter(y) for y in (2024, 2025, 2026, 2027)] == [
        D(2024, 3, 31), D(2025, 4, 20), D(2026, 4, 5), D(2027, 3, 28)]


def test_the_days_the_european_payment_system_is_closed():
    # Good Friday, the holiday before it and Easter Monday of the Western Easter of 2027
    for day in (D(2027, 3, 26), D(2027, 3, 29)):
        assert bank_days.last_banking_day(day, country="GR") == D(2027, 3, 24)
    for day in (D(2027, 3, 24), D(2027, 3, 30)):
        assert bank_days.last_banking_day(day, country="GR") == day
    for day in (D(2026, 4, 3), D(2026, 4, 6)):
        assert not bank_days.is_banking_day(day, country="GR"), day


def test_a_banking_day_stays_where_it_is():
    assert bank_days.last_banking_day(D(2027, 6, 4), country="GR") == D(2027, 6, 4)


def test_a_date_moves_back_over_a_weekend_and_holidays():
    assert bank_days.last_banking_day(D(2027, 6, 5), country="GR") == D(2027, 6, 4)
    # Easter Monday, the weekend before it and Good Friday
    assert bank_days.last_banking_day(D(2027, 5, 3), country="GR") == D(2027, 4, 29)


def test_a_date_moves_back_into_the_year_before():
    assert bank_days.last_banking_day(D(2027, 1, 1), country="GR") == D(2026, 12, 31)


def test_a_country_with_no_calendar_is_refused_by_name():
    with pytest.raises(ValueError, match="'XX'.*GR"):
        bank_days.is_banking_day(D(2027, 6, 4), country="XX")
    with pytest.raises(ValueError):
        bank_days.last_banking_day(D(2027, 6, 5), country="gr")


@pytest.mark.parametrize("ask", [bank_days.is_banking_day, bank_days.last_banking_day])
def test_anything_but_a_plain_date_is_refused_with_what_is_wanted(ask):
    # a Friday and a Saturday, because a weekend is answered before the holidays are looked at
    for day in (4, 5):
        with pytest.raises(TypeError, match=r"datetime\.date, not a datetime, so pass its \.date\(\)"):
            ask(datetime.datetime(2027, 6, day, 12), country="GR")
    with pytest.raises(TypeError, match=r"datetime\.date, not a str$"):
        ask("2027-06-04", country="GR")
