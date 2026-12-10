import json

import pytest

from claude_ops import github_account as ga


def pages(*lists, status=200, headers=None):
    """A `get` that serves each list of names as one page, linking each page to the next."""
    calls = []

    def get(url, timeout_s):
        calls.append(url)
        i = len(calls) - 1
        if i >= len(lists):
            raise AssertionError(f"asked for page {i + 1} of {len(lists)}: {url}")
        h = dict(headers or {})
        if i + 1 < len(lists):
            h["link"] = f'<https://api.github.com/user/1/starred?per_page=100&page={i + 2}>; rel="next", <x>; rel="last"'
        return status, h, json.dumps([{"full_name": n} for n in lists[i]]).encode()
    get.calls = calls
    return get


def test_a_list_is_read_across_every_page():
    get = pages(["a/one", "b/two"], ["c/three"], ["d/four"])
    names, why = ga.listed("example-user", "starred", get=get)
    assert (names, why) == (frozenset({"a/one", "b/two", "c/three", "d/four"}), "")
    assert len(get.calls) == 3
    assert get.calls[0] == "https://api.github.com/users/example-user/starred?per_page=100"


def test_watched_reads_the_subscriptions_list():
    get = pages(["a/one"])
    assert ga.listed("example-user", "watched", get=get)[0] == frozenset({"a/one"})
    assert "/users/example-user/subscriptions?" in get.calls[0]


def test_an_empty_list_read_whole_is_empty_not_unknown():
    assert ga.listed("example-user", get=pages([])) == (frozenset(), "")


def test_a_used_up_limit_is_unknown_with_its_reset_time():
    get = pages(["a/one"], status=403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "0"})
    names, why = ga.listed("example-user", get=get)
    assert names is None and "used up until 00:00 UTC" in why


def test_a_page_that_fails_after_the_first_makes_the_whole_list_unknown():
    good = pages(["a/one"], ["b/two"])

    def get(url, timeout_s):
        if "page=2" in url:
            raise OSError("connection reset")
        return good(url, timeout_s)
    names, why = ga.listed("example-user", get=get)
    assert names is None and "could not be reached" in why and "connection reset" in why


def test_an_answer_that_is_not_a_list_of_repositories_is_unknown():
    names, why = ga.listed("example-user", get=lambda url, t: (200, {}, b'{"message": "odd"}'))
    assert names is None and "shape" in why


def test_more_pages_than_the_bound_is_unknown_not_cut_short():
    get = pages(["a/1"], ["a/2"], ["a/3"])
    names, why = ga.listed("example-user", get=get, max_pages=2)
    assert names is None and "more than 2 pages" in why and len(get.calls) == 2


def test_an_unknown_account_and_a_bad_name_are_unknown():
    assert ga.listed("example-user", get=lambda u, t: (404, {}, b""))[1].endswith("knows no such account")
    names, why = ga.listed("not a name", get=lambda u, t: pytest.fail("asked GitHub about a bad name"))
    assert names is None and "not a GitHub account name" in why


def test_an_unknown_kind_is_refused():
    with pytest.raises(ValueError):
        ga.listed("example-user", "forked")


def test_marks_names_each_kind_a_repository_is_in_without_case():
    def get(url, timeout_s):
        names = ["Example-Owner/App"] if "/starred" in url else ["example-owner/app", "other/tool"]
        return 200, {}, json.dumps([{"full_name": n} for n in names]).encode()
    m = ga.marks("example-user", ["example-owner/app", "other/tool", "third/one"], ("starred", "watched"), get=get)
    assert m.found == {"example-owner/app": ["starred", "watched"], "other/tool": ["watched"], "third/one": []}
    assert m.unread == {} and m.of("third/one") == []


def test_marks_keeps_what_it_read_and_never_guesses_a_no():
    def get(url, timeout_s):
        if "/subscriptions" in url:
            return 403, {"x-ratelimit-remaining": "0"}, b""
        return 200, {}, json.dumps([{"full_name": "example-owner/app"}]).encode()
    m = ga.marks("example-user", ["example-owner/app", "other/tool"], ("starred", "watched"), get=get)
    assert m.of("example-owner/app") == ["starred"]      # found in a list that was read
    assert m.of("other/tool") is None                    # in no list read, and one could not be
    assert set(m.unread) == {"watched"}


def test_marks_asks_nothing_for_no_repositories():
    m = ga.marks("example-user", [], get=lambda u, t: pytest.fail("asked GitHub with nothing to check"))
    assert (m.found, m.unread) == ({}, {})


def test_a_list_github_does_not_show_is_unknown_not_empty():
    names, why = ga.listed("example-user", "watched", get=lambda u, t: (204, {}, b""))
    assert names is None and "204" in why and "does not show" in why


def test_marks_reads_only_stars_unless_asked():
    get = pages(["example-owner/app"])
    m = ga.marks("example-user", ["example-owner/app"], get=get)
    assert m.found == {"example-owner/app": ["starred"]} and m.unread == {}
    assert len(get.calls) == 1 and "/starred?" in get.calls[0]
