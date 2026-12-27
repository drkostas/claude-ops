"""open_pull_request: open one pull request for a branch, or print the one already open."""
import subprocess

from claude_ops import open_pr


def answer(code=0, out="", err=""):
    return subprocess.CompletedProcess([], code, out, err)


class Gh:
    """A stand-in for the gh command: each call is answered by the first rule whose words all appear
    in the arguments, and every call is recorded, so a test can say what was asked and in what
    order."""

    def __init__(self, rules):
        self.rules, self.calls = rules, []

    def __call__(self, args, env=None):
        self.calls.append(list(args))
        joined = " ".join(args)
        for words, reply in self.rules:
            if all(w in joined for w in words):
                return reply
        return answer(1, err=f"no rule for {joined}")

    def asked(self, *words):
        return sum(1 for c in self.calls if all(w in " ".join(c) for w in words))


HEAD_THERE = (("git/ref/heads",), answer(0, "abc123"))
NONE_OPEN = (("state=open",), answer(0, ""))
MADE = (("-X POST",), answer(0, out='HTTP/2.0 201 Created\n\n{"html_url": '
                                    '"https://github.com/o/n/pull/7"}'))
BY_LIMIT = (("-X POST",), answer(1, err="HTTP 403: API rate limit already exceeded for user ID 1"))


def opened(**kw):
    kw.setdefault("repo", "o/n")
    kw.setdefault("base", "main")
    kw.setdefault("branch", "my-branch")
    kw.setdefault("title", "t")
    kw.setdefault("sleep", lambda s: None)
    return open_pr.open_pull_request(**kw)


def test_a_refusal_by_the_creating_limit_is_recognised():
    assert open_pr.is_limit("API rate limit already exceeded for user ID 1234567")
    assert open_pr.is_limit("You have exceeded a secondary rate limit.")


def test_a_refusal_waiting_cannot_fix_is_not_read_as_a_limit():
    # the near miss: without this, every error would be waited out, including ones that never clear
    assert not open_pr.is_limit("HTTP 422: Validation Failed: No commits between main and branch")
    assert not open_pr.is_limit("HTTP 404: Not Found")
    assert not open_pr.is_limit("")


def test_already_exists_and_a_limit_are_told_apart():
    assert open_pr.says_exists("HTTP 422: A pull request already exists for o:my-branch.")
    # both carry the word exceeded or already, so this is the pair most likely to be confused
    assert not open_pr.says_exists("HTTP 403: API rate limit already exceeded")
    assert not open_pr.is_limit("HTTP 422: A pull request already exists for o:my-branch.")


def test_the_wait_is_githubs_own_when_it_sends_one():
    assert open_pr.header_wait("HTTP/2.0 403\nRetry-After: 47\n\n{}") == 47.0
    assert open_pr.header_wait("HTTP/2.0 403\nretry-after: 12\n") == 12.0
    # no Retry-After answers None, so the caller falls back to its own wait rather than to a number
    # read off some other header
    assert open_pr.header_wait("HTTP/2.0 403\nX-RateLimit-Remaining: 4679\n") is None


def test_a_pull_request_already_open_is_printed_and_nothing_is_created():
    gh = Gh([(("state=open",), answer(0, "https://github.com/o/n/pull/3")), HEAD_THERE, MADE])
    code, said = opened(gh=gh)
    assert (code, said) == (0, "already open: https://github.com/o/n/pull/3")
    assert gh.asked("-X", "POST") == 0       # what stops a retry opening a second one


def test_with_none_open_it_creates_exactly_one():
    # the must-match control for the test above: that one would also pass if this command never
    # created anything at all
    gh = Gh([NONE_OPEN, HEAD_THERE, MADE])
    code, said = opened(gh=gh)
    assert (code, said) == (0, "https://github.com/o/n/pull/7")
    assert gh.asked("-X", "POST") == 1


def test_the_creating_limit_is_waited_out_and_named():
    waits = []
    gh = Gh([NONE_OPEN, HEAD_THERE, BY_LIMIT])
    code, said = opened(tries=3, wait_s=11, gh=gh, sleep=waits.append)
    assert code == 4
    assert waits == [11, 11]                 # between the tries, not after the last
    assert "not the hourly allowance" in said and "CREATING" in said
    assert gh.asked("-X", "POST") == 3


def test_githubs_retry_after_replaces_the_callers_wait():
    waits = []
    held = answer(1, err="HTTP/2.0 403\nRetry-After: 30\n\nAPI rate limit already exceeded")
    gh = Gh([NONE_OPEN, HEAD_THERE, (("-X POST",), held)])
    opened(tries=2, wait_s=600, gh=gh, sleep=waits.append)
    assert waits == [30.0]


def test_a_validation_failure_ends_at_once():
    waits = []
    refused = answer(1, err="HTTP 422: Validation Failed: No commits between branches")
    gh = Gh([NONE_OPEN, HEAD_THERE, (("-X POST",), refused)])
    code, said = opened(tries=5, gh=gh, sleep=waits.append)
    assert code == 3
    assert waits == []
    assert gh.asked("-X", "POST") == 1


def test_one_opened_between_the_look_and_the_create_is_read_back():
    seen = {"n": 0}

    def gh(args, env=None):
        joined = " ".join(args)
        if "state=open" in joined:
            seen["n"] += 1
            return answer(0, "" if seen["n"] == 1 else "https://github.com/o/n/pull/9")
        if "git/ref/heads" in joined:
            return answer(0, "abc123")
        return answer(1, err="HTTP 422: A pull request already exists for o:my-branch.")

    code, said = opened(gh=gh)
    assert code == 0 and "pull/9" in said


def test_what_is_missing_is_named():
    code, said = opened(title="", gh=Gh([]))
    assert code == 2 and "title" in said


def test_a_branch_the_remote_lacks_is_its_own_answer():
    gh = Gh([(("git/ref/heads",), answer(1, err="HTTP 404: Not Found"))])
    code, said = opened(gh=gh)
    assert code == 5 and "push it first" in said
    assert gh.asked("-X", "POST") == 0


def test_the_existence_look_uses_rest_and_never_graphql():
    # GraphQL answers an EMPTY result under the same limit, and empty reads as "no such pull
    # request", which is what makes a retry open a second one
    gh = Gh([(("state=open",), answer(0, "https://github.com/o/n/pull/3")), HEAD_THERE])
    opened(gh=gh)
    looks = [c for c in gh.calls if "state=open" in " ".join(c)]
    assert looks and looks[0][0] == "api"
    assert any("repos/o/n/pulls" in w for w in looks[0])
    assert not any("graphql" in " ".join(c).lower() for c in gh.calls)


def test_a_run_that_names_neither_repository_nor_base_asks_rest_alone():
    # GraphQL's hourly allowance is its own, and once it is spent every `gh repo` and `gh pr` read
    # is refused while `gh api` still answers. So with GraphQL refused the command still finds the
    # repository, its default branch and the pull request it opens.
    spent = answer(1, err="GraphQL: API rate limit already exceeded for user ID 1")
    gh = Gh([(("repo", "view"), spent), (("graphql",), spent), (("pr", "create"), spent),
             (("{owner}/{repo}", ".full_name"), answer(0, "o/n\n")),
             (("repos/o/n", ".default_branch"), answer(0, "trunk\n")),
             HEAD_THERE, NONE_OPEN, MADE])
    code, said = opened(repo=None, base=None, gh=gh)
    assert (code, said) == (0, "https://github.com/o/n/pull/7")
    assert gh.calls and all(c[0] == "api" and "graphql" not in c for c in gh.calls)
    assert gh.asked("-X POST", "base=trunk") == 1


def test_a_default_branch_that_cannot_be_read_is_never_guessed():
    # gh prints the answer's body on stdout for a refusal too, which must not become the base
    gh = Gh([((".default_branch",), answer(1, '{"message": "Not Found"}', "HTTP 404: Not Found"))])
    code, said = opened(base=None, gh=gh)
    assert code == 2 and "--base" in said and gh.asked("-X", "POST") == 0


MADE_NO_URL = (("-X POST",), answer(0, out='HTTP/2.0 201 Created\n\n{"number": 7}'))


def test_the_address_is_read_from_the_answer_by_one_reader():
    # Both shapes an answer carrying an address can take, and the trailing slash GitHub sometimes adds.
    assert open_pr.url_of("https://github.com/o/n/pull/7") == "https://github.com/o/n/pull/7"
    assert open_pr.url_of("already open: https://github.com/o/n/pull/7") == "https://github.com/o/n/pull/7"
    assert open_pr.url_of("already open: https://github.com/o/n/pull/7/") == "https://github.com/o/n/pull/7"


def test_an_answer_with_no_address_reads_as_none_and_never_as_its_last_words():
    # The near miss: a sentence that ends in words, which string surgery turns into a number.
    for said in ("opened a pull request on my-branch, and the answer carried no address",
                 "no repository: give --repo owner/name, or run this inside a checkout of one",
                 "HTTP 403: API rate limit already exceeded for user ID 1", ""):
        assert open_pr.url_of(said) is None, said
    # and something that merely looks like one is not an address either
    assert open_pr.url_of("see https://github.com/o/n/pulls") is None


def test_a_creation_with_no_address_in_its_answer_reads_the_list_again():
    # GitHub created it and said nothing useful, so the list now holds it: that address is the answer,
    # and the exit stays 0 because the work was done.
    gh = Gh([HEAD_THERE, (("state=open",), answer(0, "https://github.com/o/n/pull/7")), MADE_NO_URL])
    # the first look has to find nothing, so the create is reached: one rule answering both looks
    # cannot do that, and the fake answers in order of its rules, so drive it by call count instead
    seen = {"n": 0}

    def looks(args, env=None):
        if "state=open" in " ".join(args):
            seen["n"] += 1
            return answer(0, "" if seen["n"] == 1 else "https://github.com/o/n/pull/7")
        return gh(args, env)

    code, said = opened(gh=looks)
    assert (code, said) == (0, "https://github.com/o/n/pull/7"), (code, said)
    assert open_pr.url_of(said) == "https://github.com/o/n/pull/7"


def test_a_creation_whose_address_cannot_be_read_at_all_is_not_a_success():
    # Nothing can be read, so the caller must not carry on: a non-zero code, and an answer that
    # names where to look rather than one that parses as an address.
    gh = Gh([HEAD_THERE, NONE_OPEN, MADE_NO_URL])
    code, said = opened(gh=gh)
    assert code != 0, (code, said)
    assert open_pr.url_of(said) is None
    assert "github.com/o/n/pulls" in said
