from __future__ import annotations

import threading

import pytest

from claude_ops import same_ask
from claude_ops.same_ask import Asks, Forgotten, NoAnswer, OtherAsk, StillRunning


def test_only_a_call_without_an_answer_is_sent_again():
    sent = []

    def sender(*answers):
        left = list(answers)
        sent.clear()

        def send(first_at):
            sent.append(first_at)
            return left.pop(0)
        return send

    lost = lambda got: got is None   # noqa: E731
    assert same_ask.once_more(sender(None, "done"), lost) == "done" and sent[0] is None and sent[1] > 0
    assert same_ask.once_more(sender("refused", "done"), lost) == "refused" and len(sent) == 1
    # twice at most, so a server that answers nobody is not asked for ever
    assert same_ask.once_more(sender(None, None, "done"), lost) is None and len(sent) == 2


def test_the_second_with_a_key_gets_the_answer_of_the_first():
    asks, done = Asks(), []
    first = asks.begin("k", "order 1")
    assert first.first and asks.state("k") == "running"
    got = []
    again = threading.Thread(target=lambda: got.append(asks.begin("k", "order 1").wait(10)))
    again.start()
    with first:
        done.append("order 1")
        first.answer({"id": 7})
        assert not got      # the answer alone lets nobody go: the first may still be writing
    again.join(10)
    assert got == [{"id": 7}] and done == ["order 1"] and asks.state("k") == "ended"
    assert asks.begin("k", "order 1").wait(0) == {"id": 7}
    assert asks.answer("k") == {"id": 7}
    asks.begin("runs")
    for none in ("runs", "never seen"):
        with pytest.raises(NoAnswer):
            asks.answer(none)


def test_another_request_under_the_same_key_is_refused():
    asks = Asks()
    asks.begin("k", "order 1")
    with pytest.raises(OtherAsk):
        asks.begin("k", "order 2")
    assert asks.begin("other", "order 2").first


def test_one_that_still_runs_and_one_that_failed_say_so():
    asks = Asks()
    first = asks.begin("k")
    with pytest.raises(StillRunning):
        asks.begin("k").wait(0.01)
    with pytest.raises(ZeroDivisionError):
        with first:
            1 / 0
    with pytest.raises(NoAnswer):
        asks.begin("k").wait(0)


def test_an_answer_stands_though_the_handler_fails_after_it():
    asks = Asks()
    first = asks.begin("k")
    with pytest.raises(ZeroDivisionError):
        with first:
            first.answer("done")
            first.answer("an error page")
            1 / 0
    assert asks.begin("k").wait(0) == "done"


def test_an_ended_one_is_forgotten_and_a_running_one_never_is():
    now = [0.0]
    asks = Asks(keep_s=60, most=2, clock=lambda: now[0])
    asks.begin("runs")
    for n in range(4):
        now[0] += 1
        with asks.begin(f"k{n}") as a:
            a.answer(n)
    assert asks.begin("k3").wait(0) == 3 and asks.state("k0") is None and asks.state("k1") is None
    now[0] += 59
    assert not asks.begin("k3").first           # kept for 59 of its 60 seconds
    now[0] += 1
    assert asks.begin("k3").first and not asks.begin("runs").first


def test_a_key_that_is_none_is_refused():
    for key in ("", "x" * (same_ask.KEY_MAX + 1)):
        with pytest.raises(ValueError):
            Asks().begin(key)
    assert Asks().begin("x" * same_ask.KEY_MAX).first
    assert same_ask.new_key() != same_ask.new_key()


def test_a_second_send_is_carried_out_only_when_the_first_surely_never_came():
    now = [1000.0]
    asks = Asks(keep_s=60, clock=lambda: now[0])
    with pytest.raises(Forgotten):          # the first request of a new server was sent to the one before it
        asks.begin("lost", first_at=999.0)
    assert asks.state("lost") is None       # nothing was begun, so asking again says the same
    now[0] = 1010.0
    assert asks.begin("never came", first_at=1005.0).first
    with asks.begin("old") as a:
        a.answer(1)
    now[0] = 1071.0                         # "old" is forgotten here, and with it every request up to its time
    asks.begin("other")
    for sent in (1005.0, 1010.0):
        with pytest.raises(Forgotten):
            asks.begin("old", first_at=sent)
    assert asks.begin("new", first_at=1010.5).first


def test_two_servers_side_by_side_vouch_for_nothing_in_that_time():
    now = [1000.0]
    asks = Asks(overlap_s=30, clock=lambda: now[0])
    asks.begin("one of ours")
    now[0] = 1090.0
    with pytest.raises(Forgotten):          # sent while the server before this one still took requests
        asks.begin("maybe theirs", first_at=1030.0)
    assert asks.begin("ours alone", first_at=1030.5).first


def test_the_headers_say_what_they_were_given():
    assert same_ask.read(same_ask.headers("k")) == ("k", None)
    assert same_ask.read(same_ask.headers("k", 1700000000.123456)) == ("k", 1700000000.123456)
    assert same_ask.read({}) == (None, None)
    for wrong in ("yesterday", "", "nan"):
        assert same_ask.read({same_ask.HEADER: "k", same_ask.FIRST_SENT: wrong}) == ("k", 0.0)
