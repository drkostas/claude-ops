"""The days banks work, so that a payment due date can be moved off a day when no bank moves money.

    from claude_ops import bank_days
    bank_days.is_banking_day(datetime.date(2027, 3, 25), country="GR")    # False, a public holiday
    bank_days.last_banking_day(datetime.date(2027, 1, 1), country="GR")   # datetime.date(2026, 12, 31)

A banking day is a day on which a payment to another bank is carried out. It is a weekday on which the banks of the
country are not closed for such payments. An instant payment is not bound to these days. The only country so far is
Greece ("GR"), where the banks send nothing on the national holidays and also on the days the European payment
system TARGET is closed, among them Good Friday and Easter Monday of the Western Easter.
Another one is a function from a date to "is this a bank holiday", added to CALENDARS under its two letters.

The holidays are the ones that come every year. A holiday that a government moves or adds for a single year is
not known here. In Greece that can be 1 May when it falls in the days around Orthodox Easter: the day it is moved
to still counts as a banking day.
"""
from __future__ import annotations

import datetime

#: Greece, (month, day): the holidays on the same date every year
GREEK_FIXED = {(1, 1), (1, 6), (3, 25), (5, 1), (8, 15), (10, 28), (12, 25), (12, 26)}
#: Greece, days from Orthodox Easter Sunday: Clean Monday, Good Friday, Easter Monday, Whit Monday
GREEK_FROM_EASTER = {-48, -2, 1, 50}
#: days from Western Easter Sunday on which TARGET is closed: Good Friday, Easter Monday
TARGET_FROM_EASTER = {-2, 1}


def orthodox_easter(year: int) -> datetime.date:
    """Orthodox Easter Sunday in the Gregorian calendar, by Meeus' Julian rule. ValueError outside 1900 to 2099,
    where the 13 days between the two calendars do not hold."""
    if not 1900 <= year <= 2099:
        raise ValueError(f"Orthodox Easter is known here from 1900 to 2099, not for {year}")
    d = (19 * (year % 19) + 15) % 30
    e = (2 * (year % 4) + 4 * (year % 7) - d + 34) % 7
    month, day = divmod(d + e + 114, 31)
    return datetime.date(year, month, day + 1) + datetime.timedelta(days=13)


def western_easter(year: int) -> datetime.date:
    """Western Easter Sunday in the Gregorian calendar, by the Meeus, Jones and Butcher rule."""
    a, (b, c) = year % 19, divmod(year, 100)
    d, e = divmod(b, 4)
    h = (19 * a + b - d - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    i, k = divmod(c, 4)
    n = (32 + 2 * e + 2 * i - h - k) % 7
    month, day = divmod(h + n - 7 * ((a + 11 * h + 22 * n) // 451) + 114, 31)
    return datetime.date(year, month, day + 1)


def _greek_holiday(d: datetime.date) -> bool:
    return ((d.month, d.day) in GREEK_FIXED or (d - orthodox_easter(d.year)).days in GREEK_FROM_EASTER
            or (d - western_easter(d.year)).days in TARGET_FROM_EASTER)


CALENDARS = {"GR": _greek_holiday}


def is_banking_day(d: datetime.date, country: str) -> bool:
    """True when the banks of `country` work on `d`. ValueError for a country with no calendar here. TypeError for
    anything but a plain date. A datetime is refused too, because its day depends on a time zone only the caller knows."""
    if isinstance(d, datetime.datetime) or not isinstance(d, datetime.date):
        raise TypeError(f"bank_days needs a datetime.date, not a {type(d).__name__}"
                        + (", so pass its .date()" if isinstance(d, datetime.datetime) else ""))
    holiday = CALENDARS.get(country)
    if holiday is None:
        raise ValueError(f"no bank calendar for {country!r}, there is one for {', '.join(sorted(CALENDARS))}")
    return d.weekday() < 5 and not holiday(d)


def last_banking_day(d: datetime.date, country: str) -> datetime.date:
    """`d` when the banks of `country` work on it, else the closest banking day before it, which can lie in the
    month or the year before."""
    while not is_banking_day(d, country):
        d -= datetime.timedelta(days=1)
    return d
