"""Find a sentence that says something already happened at a time that has not come yet.

A session that reports its work often writes a time from memory ("I measured it at 14:40") while the clock
reads 13:55. The `clock-ahead` hook refuses any time a few minutes ahead of the clock, and its window is short
on purpose: a time further ahead is more often a plan than a slip, and the digits alone do not say which. This
module reads the verb as well. A claim about the past with a time still to come is wrong however the sentence
is meant, so it can look further ahead. It is meant for the program that stores a text, which sees every text
whatever way it was written.

    from claude_ops import claimed_times
    claimed_times.claims("I measured it at 14:40.", now)    # [Claim(time='14:40', minutes=45.0)]
    claimed_times.claims("I read it at 14:40.", now)        # [], since this is as often a plan

A time counts as claimed when it lies more than one minute and at most `max_minutes` (90) ahead of `now`, and

- the writer did something then ("I ran it at 14:40"), or
- the sentence opens with what was done ("Checked on 9 Mar at 14:40"), or
- anybody did something then, and the date beside the time is the day of `now` ("the job ended at 14:40 on
  9 Mar"). "I read" needs that date too, since the present and the past of "read" are written alike.

It would rather miss a wrong time than refuse a good sentence. What `clock_ahead` leaves alone is left alone
here (code, quotes, another date, a zone, a word such as after or until before the time), and so is a sentence
that reports what somebody said or wrote, that calls a time wrong, that holds before, until, after or not, that
tells the reader to do something, or whose time belongs to an earlier evening ("at 19:30 that evening"). A clock
rounded to its nearest five minutes ("at about 14:40", written at 14:38) is left alone too. Past 90
minutes a time with no date is mostly one of the day before. The words are English.

`cfg` is a `clock_ahead.Config`, for its forward words, zones and `allow` patterns. Its window is not used.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import NamedTuple

from .hooks import clock_ahead

MIN_MINUTES, MAX_MINUTES = 1.0, 90.0
#: "about 14:40" is a rounded clock when the clock is at most this many minutes before it, half of five
ROUNDED_MINUTES = 2.5
#: how far before a time its own sentence is read, in characters
BACK = 220

_DID = (r"(?:was|were|had|ran|wrote|began|went|came|took|found|got|made|gave|told|sent|saw|looked|ended|"
        r"\w{2,}ed)")
_DAY = r"(?:\d{1,2} [A-Z][a-z]{2,8}(?: \d{4})?|\d{4}-\d{2}-\d{2})"
#: what stands between the act and the time: "at", "at about", "on 9 Mar at", or a date alone
_AT = rf"(?:\s(?:on {_DAY},? )?at (?:about )?|\s{_DAY},? (?:at (?:about )?)?)$"
_LITTLE = r"(?: (?:had|have|also|then|just|first|only))*"
_I_DID = re.compile(rf"\bI{_LITTLE} {_DID}\b[^;:]{{0,120}}?{_AT}")
_I_READ = re.compile(rf"\bI{_LITTLE} read\b[^;:]{{0,120}}?\sat (?:about )?$")
#: a report's opening word. "Read" opens a report only before one of these words ("Read at 14:40", "Read from the
#: log at 14:40"). Before anything else it tells the reader to read something
_READ = r"Read(?= (?:at|on|from|and)\b)"
_OPENING = re.compile(rf"^\W*(?:{_READ}|(?:Checked|Measured|Started|Counted|Looked|Verified|Tested|Answered|Sent)\b)"
                      rf"[^,;:]{{0,70}}?{_AT}")
_SOMEBODY_DID = re.compile(rf"\b{_DID}\b[^,;:]{{0,60}}\sat (?:about )?$")
_INSTRUCTION = re.compile(rf"^\W*(?:\d+\.\s*)?(?!{_READ})(?:Read|Check|Tell|Ask|Look|Send|Close|If|When|Whether)\b")
_STILL_TO_COME = re.compile(
    r"\b(?:is|are|be|to|can|must|may|would|should|needs?|asks?|opens|closes|starts|runs)\b[^,;:]*$", re.I)
_REPORTED = re.compile(
    r"\b(?:said|says|wrote|writes|written|states|stated|claims?|claimed|called|wrong|ahead)\b", re.I)
_BOUND = re.compile(r"\b(?:before|until|till|after|not)\b", re.I)
_EARLIER_DAY = re.compile(r"^\s+(?:that|the same|the previous|the next) (?:day|morning|afternoon|evening|night)\b", re.I)
_SENTENCE_END = re.compile(r"[.!?;]\s|\n")


class Claim(NamedTuple):
    time: str
    minutes: float


def _claimed(before: str, after: str, today: dt.date) -> bool:
    """Whether the sentence around a time says that something already happened then."""
    sentence = _SENTENCE_END.split(before)[-1]
    rest = _SENTENCE_END.split(after)[0]
    if _REPORTED.search(sentence + " " + rest) or _BOUND.search(sentence[-70:]) or _EARLIER_DAY.match(rest):
        return False
    if _I_DID.search(sentence) or _OPENING.search(sentence):
        return True
    near = before[-clock_ahead.LOOKBACK:]
    if not (clock_ahead.dated(near, today) or clock_ahead.dated_after(after, today)):
        return False
    return bool(_I_READ.search(sentence) or _SOMEBODY_DID.search(sentence)
                and not _INSTRUCTION.search(sentence) and not _STILL_TO_COME.search(sentence))


def _rounded(before: str, time: str, minutes: float) -> bool:
    """Whether a time still to come is the clock rounded to its nearest five minutes, after the word about."""
    return minutes <= ROUNDED_MINUTES and before.endswith("about ") and bool(re.fullmatch(r"\d{1,2}[:.]\d[05]", time))


def claims(text: str, now: dt.datetime, cfg: clock_ahead.Config | None = None,
           max_minutes: float = MAX_MINUTES) -> list[Claim]:
    """Each time in `text` that the text says is past and that `now` (the writer's local clock, with no zone)
    has not reached, in the order they stand."""
    cfg = cfg or clock_ahead.Config()
    clean = clock_ahead.prose(text, cfg)
    return [Claim(m.group(0), minutes)
            for m, minutes in clock_ahead.ahead_in(clean, now, cfg, MIN_MINUTES, max_minutes)
            if not _rounded(clean[:m.start()], m.group(0), minutes)
            and _claimed(clean[max(0, m.start() - BACK):m.start()], clean[m.end():m.end() + clock_ahead.LOOKBACK],
                         now.date())]
