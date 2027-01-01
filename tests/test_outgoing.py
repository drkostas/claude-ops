"""The checks of a text that goes out: what each one holds, and the near misses that must pass."""
import pytest

from claude_ops.hooks import flows, outgoing

FORM = {"texts": {"send": ["subject", "body"], "ask": ["questions"]}, "opens": ["body"], "most_sentences": {"send.body": 2},
        "most_words": 20, "phrases": [{"regex": r"\blol\b", "say": "Write it plainly."}]}
ORDER = {"texts": {"message": ["text"], "start": ["brief"]}, "starts": ["start"], "signed": ["message"]}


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
    ("The shop answered on [https://example.org](https://example.org).", "without words"),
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
    "It cost 3.50 euros and/or a coffee.",
    "Top words.\n\n## fact\nA. B is one. C is two. D is three. https://example.org",
])
def test_form_lets_a_near_miss_pass(body):
    assert form(body) == flows.Pass()


def test_form_names_all_faults_at_once():
    answer = form("See https://example.org now. Also #101, #102 and #103. And lol.")
    assert all(w in answer.say for w in ("bare web address", "row of ids", "3 sentences", "Write it plainly"))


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
    "You may be late if you like.", "The fair is on 5 May and may not open before nine.",
    "She wrote \"it is probably late\" on the card.", "It is late.",
    "This tells me how large it may be.",
    "If the key breaks, the door might stay shut until Monday.",
])
def test_a_doubt_that_names_its_check_passes(body):
    assert doubt(body) == flows.Pass()


WORK = {"chat": "kitchen", "kind": "work", "subject": "Cut the hedge"}


@pytest.mark.parametrize("tool, given, words", [
    ("message", {**WORK, "text": "From garden: cut the hedge. Do not touch the roses."}, "Not allowed:"),
    ("start", {"brief": "Cut the hedge. Never touch the roses."}, "Not allowed:"),
    ("message", {**WORK, "text": "From garden: cut the hedge.\nNot allowed: touching the roses."}, "who can lift it"),
    ("message", {**WORK, "text": "Cut the hedge."}, "begins with"),
    ("message", {"chat": "kitchen", "text": "From garden, about item 1a2b3c4d: done."}, "reply_to=1a2b3c4d"),
    ("message", {"chat": "kitchen", "text": "From garden: done.", "subject": "Hedge"}, "subject and kind"),
])
def test_order_names_what_is_missing(tool, given, words):
    assert holds(order(tool, given), words)


@pytest.mark.parametrize("tool, given", [
    ("message", {**WORK, "text": "From garden: cut the hedge.\nNot allowed: touching the roses. Only the owner can lift that."}),
    ("message", {**WORK, "text": "From garden: cut the hedge. The sign says \"do not touch\"."}),
    ("message", {**WORK, "reply_to": "1a2b3c4d", "text": "From garden, about item 1a2b3c4d: I do not see the hedge."}),
    ("message", {**WORK, "text": "From garden: cut the hedge. I do not know its height."}),
    ("start", {"brief": "Cut the hedge."}),
])
def test_an_order_in_form_passes(tool, given):
    assert order(tool, given) == flows.Pass()


def test_a_reminder_to_itself_is_no_order():
    assert order("message", {**WORK, "chat": "garden", "text": "Do not forget the hedge."}) is None


def test_a_report_without_a_receiver_is_no_order():
    assert order("message", {**WORK, "chat": "", "text": "The gate squeaks."}) is None
