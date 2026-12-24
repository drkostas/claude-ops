"""Find a sentence that says something already happened at a time that has not come yet.

A session that reports its work often writes a time from memory ("I measured it at 14:40") while the clock
reads 13:55. The `clock-ahead` hook refuses any time a few minutes ahead of the clock, and its window is short
on purpose: a time further ahead is more often a plan than a slip, and the digits alone do not say which. This
module reads the verb as well. A claim about the past with a time still to come is wrong however the sentence
is meant, so it can look further ahead. It is meant for the program that stores a text, which sees every text
whatever way it was written.

    from claude_ops import claimed_times
    claimed_times.claims("I measured it at 14:40.", now)    # [Claim('14:40', 45.0, 'I measured it at 14:40.')]
    claimed_times.claims("I read it at 14:40.", now)        # [], since this is as often a plan

A time counts as claimed when it lies more than one minute and at most `max_minutes` (90) ahead of `now`, and

- the writer did something then ("I ran it at 14:40"), or
- the sentence opens with what was done ("Checked on 9 Mar at 14:40"), or
- anybody did something then, and the date beside the time is the day of `now` ("the job ended at 14:40 on
  9 Mar"). "I read" needs that date too, since the present and the past of "read" are written alike.

The time has to be the time of that very act. "I checked that the release starts at 14:40" has a second verb, so it is
left alone, and so are the verbs that make a plan ("I scheduled it at 14:40").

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
#: how much of a long sentence a claim shows before its time, in characters
SHOWN = 140
#: how far before a time its own sentence is read, in characters
BACK = 220

#: acts that are over once they are told. ⛔ A list and not every word in -ed: "I scheduled", "I need" and "the call
#: planned at 14:40" speak of a time to come, and "I found" or "I confirmed" mostly take a fact about one
_DID = (r"(?:ran|re-?ran|began|ended|started|restarted|stopped|finished|completed|checked|rechecked|measured|timed|"
        r"counted|tested|verified|compared|looked|queried|sampled|sent|wrote|answered|replied|merged|pushed|pulled|"
        r"built|rebuilt|deployed|installed|committed|killed|deleted|removed|fixed|repaired|corrected|changed|edited|"
        r"closed|landed|failed|crashed|passed|copied|saved|loaded|recorded|judged|tried|published|posted|updated|"
        r"cleared|drained|came|went|gave|arrived|delivered)")
_DAY = r"(?:\d{1,2} [A-Z][a-z]{2,8}(?: \d{4})?|\d{4}-\d{2}-\d{2})"
#: what stands between the act and the time: "at", "at about", "on 9 Mar at", or a date alone
_AT = rf"(?:\s(?:on {_DAY},? )?at (?:about )?|\s{_DAY},? (?:at (?:about )?)?)$"
_LITTLE = r"(?: (?:had|have|also|then|just|first|only|already))*"
_I_DID = re.compile(rf"\bI{_LITTLE} {_DID}\b(?P<gap>[^;:]{{0,120}}?){_AT}")
_I_READ = re.compile(rf"\bI{_LITTLE} read\b(?P<gap>[^;:]{{0,120}}?)\sat (?:about )?$")
#: a report's opening word. "Read" opens a report only before one of these words ("Read at 14:40", "Read from the
#: log at 14:40"). Before anything else it tells the reader to read something
_READ = r"Read(?= (?:at|on|from|and)\b)"
_OPENING = re.compile(rf"^\W*(?:{_READ}|(?:Checked|Measured|Started|Counted|Looked|Verified|Tested|Answered|Sent)\b)"
                      rf"(?P<gap>[^,;:]{{0,70}}?){_AT}")
_SOMEBODY_DID = re.compile(rf"\b{_DID}\b(?P<gap>[^,;:]{{0,60}}?)\sat (?:about )?$")
#: a second clause between the act and the time, so the time can be the time of something else ("I checked that the
#: release starts at 14:40", "I approved it, and the release starts at 14:40", "I changed it to start at 14:40")
_CLAUSE = re.compile(r"\b(?:that|and|but|or|so|because|since|which|who|whose|what|when|where|whether|if|how|why|as|while|"
                     r"to|for|than|until|till|before|after|next|is|are|be|has|will|would|can|could|must|may|might|shall|"
                     r"should)\b|,\s(?:it|this|they|he|she|we|you|there|the|its|their)\s\w+"
                     r"|\b(?:start|end|time|date|hour|day)\sof\b", re.I)
#: a clause with no word to mark it ends in its verb ("I checked the release starts at 14:40"), and only these acts
#: take one
_TAKES_CLAUSE = re.compile(r"\b(?:checked|rechecked|verified|tested|answered|replied|wrote|judged|read)\b[^;:]*\b\w+[^\Ws]s$", re.I)
#: a thing that has a time of its own, just before it ("I removed the reminder at 14:40")
_EVENT = re.compile(r"\b(?:meeting|call|appointment|reminder|alarm|wake|timer|slot|run|look|start|end|release|deploy|restart|"
                    r"reset|event|flight|train|visit|deadline|one)$", re.I)
_ITS_DAY = re.compile(rf",?\s(?:on )?{_DAY},?\s*$")
_INSTRUCTION = re.compile(rf"^\W*(?:\d+\.\s*)?(?!{_READ})(?:Read|Check|Tell|Ask|Look|Send|Close|If|When|Whether)\b")
_STILL_TO_COME = re.compile(
    r"\b(?:is|are|be|to|can|must|may|would|should|will|needs?|asks?|opens|closes|starts|runs)\b[^,;:]*$", re.I)
_REPORTED = re.compile(
    r"\b(?:said|says|wrote|writes|written|states|stated|claims?|claimed|called|wrong|ahead)\b", re.I)
_BOUND = re.compile(r"\b(?:before|until|till|after|not|never|nothing)\b", re.I)
_EARLIER_DAY = re.compile(r"^\s+(?:that|the same|the previous|the next) (?:day|morning|afternoon|evening|night)\b", re.I)
_SENTENCE_END = re.compile(r"[.!?;]\s|\n")


class Claim(NamedTuple):
    time: str
    minutes: float
    #: the sentence that holds it, as it was written, cut to SHOWN characters before the time
    sentence: str = ""


def _told(pattern: re.Pattern, sentence: str) -> bool:
    """Whether `sentence` ends in an act of `pattern` and the time that follows is the time of that very act."""
    at = 0
    while m := pattern.search(sentence, at):
        gap = _ITS_DAY.sub("", m.group("gap")).rstrip()
        act = sentence[m.start():m.start("gap")] + gap
        if not (_CLAUSE.search(gap) or _EVENT.search(gap) or _TAKES_CLAUSE.search(act)):
            return True
        at = m.start() + 1    # a later act of the same sentence can be the one the time belongs to
    return False


def _claimed(before: str, after: str, today: dt.date) -> bool:
    """Whether the sentence around a time says that something already happened then."""
    sentence = _SENTENCE_END.split(before)[-1]
    rest = _SENTENCE_END.split(after)[0]
    if _REPORTED.search(sentence + " " + rest) or _BOUND.search(sentence[-70:]) or _EARLIER_DAY.match(rest):
        return False
    if _told(_I_DID, sentence) or _told(_OPENING, sentence):
        return True
    near = before[-clock_ahead.LOOKBACK:]
    if not (clock_ahead.dated(near, today) or clock_ahead.dated_after(after, today)):
        return False
    return _told(_I_READ, sentence) or (_told(_SOMEBODY_DID, sentence) and not _INSTRUCTION.search(sentence)
                                        and not _STILL_TO_COME.search(sentence))


def _rounded(before: str, time: str, minutes: float) -> bool:
    """Whether a time still to come is the clock rounded to its nearest five minutes, after the word about."""
    return minutes <= ROUNDED_MINUTES and before.endswith("about ") and bool(re.fullmatch(r"\d{1,2}[:.]\d[05]", time))


def _sentence(text: str, clean: str, time: re.Match) -> str:
    """The sentence around a time on one line. `clean` marks where it begins and ends, so a full stop inside a quote or
    code ends nothing, and `text` gives the words as they were written while both have the same length."""
    start = max([0] + [m.end() for m in _SENTENCE_END.finditer(clean, 0, time.start())])
    end = _SENTENCE_END.search(clean, time.end())
    shown = text if len(text) == len(clean) else clean
    first = max(start, time.start() - SHOWN)
    return ("..." if first > start else "") + " ".join(shown[first:end.start() + 1 if end else time.end() + SHOWN].split())


def claims(text: str, now: dt.datetime, cfg: clock_ahead.Config | None = None,
           max_minutes: float = MAX_MINUTES) -> list[Claim]:
    """Each time in `text` that the text says is past and that `now` (the writer's local clock, with no zone)
    has not reached, in the order they stand."""
    cfg = cfg or clock_ahead.Config()
    clean = clock_ahead.prose(text, cfg)
    return [Claim(m.group(0), minutes, _sentence(text, clean, m))
            for m, minutes in clock_ahead.ahead_in(clean, now, cfg, MIN_MINUTES, max_minutes)
            if not _rounded(clean[:m.start()], m.group(0), minutes)
            and _claimed(clean[max(0, m.start() - BACK):m.start()], clean[m.end():m.end() + clock_ahead.LOOKBACK],
                         now.date())]
