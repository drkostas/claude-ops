"""claimed_times: a sentence that says something already happened at a time the clock has not reached is found,
and a plan, a quote, a report of somebody else's wrong time and an earlier day are not."""
import datetime as dt

import pytest

from claude_ops import claimed_times as ct
from claude_ops.hooks import clock_ahead as ca

NOW = dt.datetime(2026, 3, 9, 13, 17, 30)


def found(text, now=NOW, **kw):
    return [c.time for c in ct.claims(text, now, **kw)]


@pytest.mark.parametrize("text", [
    # the writer's own act, with a date or without one
    "I measured the queue at 14:02 and it was empty.",
    "I restarted the worker on 9 Mar at 14:02, with the same settings.",
    "I timed 18 of those reads, read only, on 9 March 2026 at 14:02 at a high load.",
    "I had already sent it and I also checked it at about 14:02.",
    # the opening word of a report
    "Checked on 9 Mar 2026 at 14:02. The spike is real.",
    "Read at 14.02 on 9 Mar 2026: both pull requests are open.",
    "Read from the log at 14:02.",
    # anybody's act, when the day is said to be this one
    "Lines 3 and 4 were corrected on 9 March 2026 at 14:02.",
    "The build, started again at 14:02 on 9 Mar 2026, is still running.",
    "I read it at 14:02 on 9 March 2026 with the list command.",
])
def test_a_past_act_at_a_time_still_to_come_is_found(text):
    assert found(text) in (["14:02"], ["14.02"])


@pytest.mark.parametrize("text", [
    # ⛔ each is a near miss: the same words as above with the one thing changed that makes the sentence good
    "I measured the queue at 13:02 and it was empty.",
    "I restarted the worker on 8 Mar at 14:02, with the same settings.",
    "I measured the queue at 14:02 UTC.",
    "I answered it at 14:02 that evening.",
    # a quoted time, and a letter about a wrong time
    'The note held "I measured the queue at 14:02 on 9 March 2026".',
    "The note held `I measured the queue at 14:02`.",
    "I sent two notes whose texts said that I had read something at 14:02.",
    "I stamped it at 14:02, which was wrong.",
    # a plan, in the words plans are written in
    "I read the result at 14:02 for the report.",
    "The next group is read at 14:02 on 9 March.",
    "I started the job that ends after 14:02.",
    "It was not started before the stop at about 14:02 on 9 Mar.",
    "I armed a timer for 14:02 to take the second reading.",
    "Read the answer to the question, asked on 9 March at 14:02.",
    "The job ended at 14:02.",
])
def test_a_good_sentence_is_left_alone(text):
    assert found(text) == []


def test_the_window_ends_where_times_of_the_day_before_begin():
    assert found("I stopped it at 14:47.") == ["14:47"]
    assert found("I stopped it at 14:48.") == []
    assert found("I stopped it at 14:48.", max_minutes=120) == ["14:48"]
    assert found("I stopped it at 13:18.") == []
    # just after midnight, about the evening before
    assert found("I stopped it at 23:58.", now=dt.datetime(2026, 3, 9, 0, 5)) == []


def test_each_claim_says_how_far_ahead_it_is():
    [claim] = ct.claims("I stopped it at 13:47.", NOW)
    assert (claim.time, claim.minutes) == ("13:47", 29.5)


@pytest.mark.parametrize("text, sentence", [
    ("The queue was full. I stopped it at 13:47. It is empty now.", "I stopped it at 13:47."),
    ("- a list\n- I stopped `the. worker` at 13:47\n- more", "- I stopped `the. worker` at 13:47"),
    ("I stopped it at 13:47", "I stopped it at 13:47"),
])
def test_a_claim_carries_its_sentence_as_it_was_written(text, sentence):
    [claim] = ct.claims(text, NOW)
    assert claim.sentence == sentence


def test_a_very_long_sentence_is_cut_before_its_time():
    [claim] = ct.claims("word " * 200 + "and I stopped it at 13:47 " + "word " * 200, NOW)
    assert claim.sentence.startswith("...") and "I stopped it at 13:47" in claim.sentence
    assert len(claim.sentence) < 2 * ct.SHOWN + 20


def test_a_time_written_twice_is_judged_in_each_place():
    text = "The batch is due at 14:02. I ran the first half at 14:02 and I ran the second at 14:05."
    assert found(text) == ["14:02", "14:05"]


def test_the_words_a_configuration_adds_are_used():
    text = "I restarted the check, re-armed at 14:02."
    assert found(text) == ["14:02"]
    assert found(text, cfg=ca.Config({"forward_words": ["re-armed"]})) == []


def test_the_window_of_the_hook_stays_its_own():
    cfg = ca.Config()
    assert ca.ahead("I stopped it at 13:47.", NOW, cfg) == []
    assert ca.ahead("I stopped it at 13:27.", NOW, cfg) == [("13:27", 9.5)]


def test_a_clock_rounded_to_its_nearest_five_minutes_is_left_alone():
    # 13:20 is the nearest five minutes to 13:17:30, and "about" says that it is rounded
    assert found("Read at about 13:20 on 9 Mar 2026.") == []
    # the same time without the word, a time that is not rounded, and one that is not the nearest
    assert found("Read at 13:20 on 9 Mar 2026.") == ["13:20"]
    assert found("Read at about 13:19 on 9 Mar 2026.") == ["13:19"]
    assert found("Read at about 13:20 on 9 Mar 2026.", now=dt.datetime(2026, 3, 9, 13, 17, 20)) == ["13:20"]


@pytest.mark.parametrize("text", [
    # the time belongs to a second verb
    "I checked that the release starts at 14:02.",
    "I checked the release starts at 14:02.",
    "I approved it, and the release starts at 14:02.",
    "I merged it and the deploy starts at 14:02.",
    "I told them that the build ends at 14:02.",
    "I found that the usage resets at 14:02.",
    "I changed the job to start at 14:02.",
    "I restarted the job, which ends at 14:02.",
    "I fixed the clock, it ends at 14:02.",
    "I restarted the worker, the backup starts at 14:02.",
    "I changed the start of the job at 14:02.",
    "I copied the time of the train, at 14:02.",
    "Checked that the release starts at 14:02.",
    "Sent them the link for the call at 14:02.",
    # the verb makes a plan
    "I scheduled the second look at 14:02.",
    "I asked them to call at 14:02.",
    "I promised them an answer at 14:02.",
    "I need it at 14:02.",
    "I booked a table at 14:02 on 9 Mar 2026.",
    "The meeting planned at 14:02 on 9 Mar 2026 has a new room.",
    # the thing has a time of its own
    "I removed the reminder at 14:02.",
    "I deleted the run at 14:02 on 9 March 2026.",
])
def test_a_time_that_belongs_to_something_else_is_left_alone(text):
    assert found(text) == []
    assert found(text.replace(" at 14:02", " on 9 Mar 2026 at 14:02").replace(" on 9 Mar 2026 on 9 Mar", " on 9 Mar")) == []


@pytest.mark.parametrize("text", [
    "I checked that the queue was empty, and I restarted it at 14:02.",
    "I need a second look, so I measured it at 14:02.",
])
def test_the_act_nearest_to_the_time_is_the_one_that_counts(text):
    assert found(text) == ["14:02"]
