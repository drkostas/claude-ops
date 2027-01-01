"""The checks of a text that goes out: what each one holds, and the near misses that must pass."""
import time

import pytest

from claude_ops.hooks import flows, outgoing

FORM = {"texts": {"send": ["subject", "body"], "ask": ["questions"]}, "opens": ["body"], "most_sentences": {"send.body": 2, "ask.questions": 2},
        "most_words": 20, "phrases": [{"regex": r"\blol\b", "say": "Write it plainly."}]}
ORDER = {"texts": {"message": ["text"], "start": ["brief"]}, "starts": ["start"], "signed": ["message"], "prefix": "session-"}


def call(tool, given, settings, **more):
    return flows.Call({"tool_name": tool, "tool_input": given, **more}, settings)


def form(body, **more):
    return outgoing.form(call("send", {"body": body, **more}, FORM))


def doubt(body):
    return outgoing.doubt(call("send", {"body": body}, FORM))


def order(tool, given, chat="garden"):
    return outgoing.order(call(tool, given, ORDER, facts={"chat": chat}))


def holds(answer, words=""):
    return isinstance(answer, flows.Hold) and words in answer.say


@pytest.mark.parametrize("body, words", [
    ("The shop answered. See https://example.org/a/b for it.", "bare web address"),
    ("The shop answered on [https://example.org](https://example.org).", "do not say what opens"),
    ("The shop answered. See www.example.org for it.", "bare web address"),
    ("The shop answered. See shop.example.com/a/0 for it.", "bare web address"),
    ("The shop answered, [click here](https://example.org).", "do not say what opens"),
    ("The change 1234 is in notes/plan.md now.", "begins with a name"),
    ("Commit 1234567 is live.", "begins with a name"),
    ("The change 4f2a9c1e is live now.", "begins with a name"),
    ("Done in /srv/app/config/main and working.", "begins with a name"),
    ("It works. These are ready: #101, #102 and #103.", "row of ids"),
    ("One is here. Two is here. Three is here.", "3 sentences"),
    ("This is a sentence that goes on and on and on and on and on and on and on and on and on.", "One sentence holds one step"),
    ("It is ready lol.", "Write it plainly"),
])
def test_form_names_the_fault(body, words):
    assert holds(form(body), words)


@pytest.mark.parametrize("body", [
    "The shop answered. See [the answer of the shop](https://example.org/a/b).",
    "Your page is live. The change was 4f2a9c1e.",
    "The defaced 1234567 poster is gone.",  # hex letters without a digit, and a number without a letter
    "They wrote \"lol\" and nothing else.",
    "> lol\n\nThat was the whole answer.",
    "Dr. Green comes at 9 a.m. tomorrow. Bring e.g. the keys.",
    "It cost 3.50 euros and/or a coffee.", "Node.js is installed.",
    "Mail from J. Smith came. The U.S. Embassy answered.",
    "They wrote \u201clol\u201d and nothing else.",
    "The command is `open https://example.org` and it works.",
    "```\nlol https://example.org\n```\nThat was the answer.",
    "The [town in Greece](https://example.org/Town_(Greece)) is small.",
    "See [these four](https://example.org/a?ids[]=4&ids[]=5).",
    "See [this long one](https://example.org/" + "a" * 1500 + ").",
    "These are the things that wait for you in the garden now\n- a rake and a spade that belong to the neighbour next door",
    "![a map](https://example.org/map.png)\n\nThe map shows it.",
    "Top words.\n\n## fact\nA. B is one. C is two. D is three. https://example.org",
])
def test_form_lets_a_near_miss_pass(body):
    assert form(body) == flows.Pass()


def test_form_names_all_faults_at_once():
    answer = form("See https://example.org now. Also #101, #102 and #103. And lol.")
    assert all(w in answer.say for w in ("bare web address", "row of ids", "3 sentences", "Write it plainly"))


def test_form_names_each_place_of_a_fault():
    long = " ".join(["word"] * 21)
    answer = form(f"See https://example.org and https://example.com now. First {long}. Second {long}.")
    assert answer.say.count("bare web address") == 2 and answer.say.count("words (") == 2


def test_form_says_which_question():
    questions = [{"text": "Which one?"}, {"text": "See https://example.org?"}]
    assert holds(outgoing.form(call("ask", {"questions": questions}, FORM)), "questions 2 has a bare web address")


def test_the_second_choice_of_one_question_is_no_second_question():
    answer = outgoing.form(call("ask", {"questions": [{"text": "Which?", "choices": ["Yes", "See https://example.org"]}]}, FORM))
    assert holds(answer, "questions has a bare web address")


def test_a_limit_of_sentences_counts_for_each_of_several_questions():
    answer = outgoing.form(call("ask", {"questions": [{"text": "Which?"}, {"text": "One. Two. Three."}]}, FORM))
    assert holds(answer, "questions 2 has 3 sentences")


def test_every_row_and_phrase_is_named_up_to_a_limit():
    row = "These are #101, #102 and #103. "
    assert form("Ready. " + row + "Also lol. " + row.replace("These", "Those") + "And lol.").say.count("row of ids") == 2
    assert form("It is lol and lol.").say.count("Write it plainly") == 1  # the same words are said once
    assert doubt(" ".join(f"It seems {n} is gone." for n in range(700))).say.count("what was checked") == outgoing.MOST_NAMED


def test_a_very_long_text_is_cut_between_words():
    filler = "word " * ((outgoing.MOST_READ - 60) // 5)
    assert "bare web address" not in getattr(form(f"{filler}[a page](https://example.org/{'a' * 200})."), "say", "")
    assert holds(form("Hello.\nSee https://example.org " + "word " * outgoing.MOST_READ), "bare web address")
    assert "example.net" not in form(f"{filler * 2} https://example.net").say


def test_words_have_a_limit_without_a_setting():
    bare = {"texts": {"send": ["body"]}}
    assert outgoing.form(call("send", {"body": " ".join(["word"] * 40)}, bare)) == flows.Pass()
    assert holds(outgoing.form(call("send", {"body": " ".join(["word"] * 41)}, bare)), "41 words")


def test_form_reads_the_texts_inside_a_list_of_questions():
    questions = [{"id": "q1", "text": "Which one?", "choices": ["Yes", {"title": "No", "text": "See https://example.org"}]}]
    assert holds(outgoing.form(call("ask", {"questions": questions}, FORM)), "bare web address")
    questions[0]["choices"][1] = {"title": "No", "picture": "https://example.org/a.png"}
    assert outgoing.form(call("ask", {"questions": questions}, FORM)) == flows.Pass()


@pytest.mark.parametrize("check", [outgoing.form, outgoing.doubt, outgoing.order])
def test_a_tool_that_is_not_named_or_has_no_text_is_no_moment(check):
    assert check(call("other", {"body": "lol"}, FORM)) is None
    assert check(call("send", {"body": " "}, FORM)) is None


@pytest.mark.parametrize("body", [
    "The train is probably late.", "It seems the door is open.", "The file may already be gone.", "I think the test passed.",
])
def test_doubt_without_a_check_is_held(body):
    assert holds(doubt(body), "does not say what was checked")


@pytest.mark.parametrize("body", [
    "The train is probably late. I checked the board and it shows no time.",
    "It seems the door is open, but I could not see it.",
    "I expect you at nine.", "You might like the red one.",
    "I asked the station. The train is probably late.",
    "You may be late if you like.", "The fair is on 5 May and may not open before nine.",
    "She wrote \"it is probably late\" on the card.", "It is late.",
    "This tells me how large it may be.",
    "If the key breaks, the door might stay shut until Monday.",
])
def test_a_doubt_that_names_its_check_passes(body):
    assert doubt(body) == flows.Pass()


def test_every_doubt_is_named():
    assert doubt("It is probably late. The day is long. The sun is high. It seems closed.").say.count("what was checked") == 2


WORK = {"chat": "kitchen", "kind": "work", "subject": "Cut the hedge"}


@pytest.mark.parametrize("tool, given, words", [
    ("message", {**WORK, "text": "From garden: cut the hedge. Do not touch the roses."}, "Not allowed:"),
    ("start", {"brief": "Cut the hedge. Never touch the roses."}, "Not allowed:"),
    ("message", {**WORK, "text": "From garden: cut the hedge.\nNot allowed: touching the roses."}, "who can lift it"),
    ("message", {**WORK, "text": "From garden: cut it, but don\u2019t touch the roses."}, "Not allowed:"),
    ("message", {**WORK, "text": "From garden: cut it. Only the cook may touch the roses."}, "Not allowed:"),
    ("message", {**WORK, "text": "From garden: cut it.\nNot allowed: touching roses. The crane can lift 3 tons."}, "who can lift it"),
    ("message", {**WORK, "text": "Cut the hedge."}, "begins with"),
    ("message", {"chat": "kitchen", "text": "From garden, about item 1a2b3c4d: done."}, "reply_to=1a2b3c4d"),
    ("message", {"chat": "kitchen", "text": "From garden: done.", "subject": "Hedge"}, "subject and kind"),
])
def test_order_names_what_is_missing(tool, given, words):
    assert holds(order(tool, given), words)


@pytest.mark.parametrize("tool, given", [
    ("message", {**WORK, "text": "From garden: cut the hedge.\nNot allowed: touching the roses. Only the owner can lift that."}),
    ("message", {**WORK, "text": "From garden: cut it.\nNot allowed: touching the roses. The owner lifts it."}),
    ("message", {**WORK, "text": "From garden: cut it.\nNot allowed: touching the roses. Only the owner can lift the ban."}),
    ("message", {**WORK, "text": "From garden: cut it.\nNot allowed: touching the roses. This can be lifted only by the owner."}),
    ("message", {**WORK, "text": "From garden: cut the hedge. The sign says \"do not touch\"."}),
    ("message", {**WORK, "reply_to": "1a2b3c4d", "text": "From garden, about item 1a2b3c4d: do not wait for me."}),
    ("message", {**WORK, "text": "From garden: cut the hedge. I do not know its height."}),
    ("message", {**WORK, "text": "From garden: cut the hedge. Don't worry about the roses. Never mind the cat."}),
    ("message", {**WORK, "kind": "note", "text": "From garden: done. Do not water it now."}),
    ("start", {"brief": "Cut the hedge."}),
])
def test_an_order_in_form_passes(tool, given):
    assert order(tool, given) == flows.Pass()


def test_the_search_for_forbidding_words_can_be_left_out():
    settings = {"texts": {"message": ["text"]}, "signed": ["message"], "forbids": False}

    def said(text, **more):
        return outgoing.order(flows.Call({"tool_name": "message", "tool_input": {**WORK, "text": text, **more}, "facts": {"chat": "garden"}}, settings))
    assert said("From garden: cut the hedge. Do not touch the roses.") == flows.Pass()
    assert holds(said("Cut the hedge. Do not touch the roses."), "begins with")
    assert holds(said("From garden: cut it.\nNot allowed: touching the roses."), "who can lift it")


@pytest.mark.parametrize("chat, given", [
    ("garden", {**WORK, "chat": "garden"}), ("garden", {**WORK, "chat": "session-garden"}),  # a reminder to itself
    ("garden", {**WORK, "chat": ""}), ("garden", {"kind": "work", "subject": "The gate"}),   # a report without a receiver
    ("", WORK),                                                                            # nobody knows who sends
])
def test_these_are_no_orders(chat, given):
    assert order("message", {**given, "text": "Do not forget the hedge."}, chat) is None


@pytest.mark.parametrize("piece", ["[", "[a](", "[](", "[a](x ", "\u201c", "\n", "> ", ">\n", "```\n", "~~~\n```\n", "`", '"', "www.", "a.", "a-",
                                   "do not ", ". ", "/a", "abc123", "#12 ", "only ", "not allowed "])
def test_no_text_takes_long(piece):
    body = "[a](" + piece * (100_000 // len(piece)) + "x"
    began = time.process_time()
    form(body), doubt(body), order("message", {**WORK, "text": body})
    assert time.process_time() - began < 1


def test_one_phrase_can_be_counted_apart():
    settings = {"texts": {"send": ["body"]}, "only_phrases": True, "phrases": [{"regex": r"\blol\b", "say": "Leave it out."}]}
    long = "See https://example.org/a. " + "word " * 60
    assert outgoing.form(flows.Call({"tool_name": "send", "tool_input": {"body": long}}, settings)) == flows.Pass()
    assert holds(outgoing.form(flows.Call({"tool_name": "send", "tool_input": {"body": long + "lol"}}, settings)), "Leave it out.")
