"""argspec: one format per command argument, one reader that lists every mistake."""
import pytest

from claude_ops import argspec
from claude_ops.argspec import ArgumentError, Field, Spec

CHECKOUTS = ["app", "claude-ops", "tools"]

PR = Field("pr", "a pull request number such as 159 or #159", pattern=r"#?\d+")
CHECKOUT = Field("checkout", "the name of a checkout", lead="@", optional=True, values=lambda: CHECKOUTS)
PR_LIVE = Spec("pr_live", (PR, CHECKOUT), examples=("pr_live:159", "pr_live:159@claude-ops"),
               about="the pull request is merged and its merge is in that checkout")
WAIT = Spec("file_new_line", (Field("path", "an absolute path", pattern=r"/\S+"),
                              Field("size", "a size in bytes", pattern=r"\d+", lead="@"),
                              Field("inode", "an inode number", pattern=r"\d+", lead="."),
                              Field("text", "the text to find", lead="::")))
SPACED = Spec("passes", (Field("uri", "a subject address", pattern=r"\w+://\S+"),
                         Field("name", "a reading name", pattern=r"[a-z_]+"),
                         Field("n", "a number from 1 to 9", pattern=r"[1-9]")))


def test_a_good_argument_gives_its_fields():
    assert argspec.read(PR_LIVE, "#159@claude-ops") == {"pr": "#159", "checkout": "claude-ops"}
    assert argspec.read(PR_LIVE, "159") == {"pr": "159", "checkout": None}


def test_every_mistake_is_listed_at_once_with_the_accepted_values():
    with pytest.raises(ArgumentError) as e:
        argspec.read(PR_LIVE, "claude-human#159@nowhere")
    msg = str(e.value)
    assert len(e.value.problems) == 2
    assert "pr_live" in msg and "(1)" in msg and "(2)" in msg
    assert "app, claude-ops, tools" in msg            # the accepted checkouts are shown
    assert "It wants pr_live:<pr>[@<checkout>], for example pr_live:159 or pr_live:159@claude-ops." in msg


def test_one_mistake_is_not_numbered():
    with pytest.raises(ArgumentError) as e:
        argspec.read(PR_LIVE, "159@nowhere")
    assert "(1)" not in str(e.value) and "nowhere" in str(e.value)


def test_a_missing_required_field_is_named():
    with pytest.raises(ArgumentError) as e:
        argspec.read(WAIT, "/tmp/log@12.34")
    assert "text is missing" in str(e.value)


def test_a_near_miss_is_refused_not_guessed():
    for bad in ("", "@claude-ops", "159@", "159@ app", "x159"):
        with pytest.raises(ArgumentError):
            argspec.read(PR_LIVE, bad)


def test_values_are_read_when_called_not_when_the_spec_is_made():
    CHECKOUTS.append("late")
    try:
        assert argspec.read(PR_LIVE, "1@late")["checkout"] == "late"
    finally:
        CHECKOUTS.remove("late")


def test_leads_in_order_and_the_last_field_takes_the_rest():
    got = argspec.read(WAIT, "/tmp/x.log@10.77::a :: b")
    assert got == {"path": "/tmp/x.log", "size": "10", "inode": "77", "text": "a :: b"}


def test_fields_split_by_spaces_and_the_last_takes_the_rest():
    assert argspec.read(SPACED, "node://laptop load_ok 3")["n"] == "3"
    with pytest.raises(ArgumentError) as e:
        argspec.read(SPACED, "node://laptop load_ok")
    assert "n is missing" in str(e.value)


def test_a_check_function_and_a_whole_check_add_their_problems():
    spec = Spec("gap", (Field("a", "a number", pattern=r"\d+"), Field("b", "a number", pattern=r"\d+", lead="-",
                                                                         check=lambda t: "is zero" if t == "0" else None)),
                whole=lambda v: "a is not below b" if int(v["a"]) >= int(v["b"] or 0) else None)
    assert argspec.read(spec, "1-2") == {"a": "1", "b": "2"}
    with pytest.raises(ArgumentError) as e:
        argspec.read(spec, "5-0")
    assert "is zero" in str(e.value)
    with pytest.raises(ArgumentError) as e:
        argspec.read(spec, "5-3")
    assert "a is not below b" in str(e.value)


def test_usage_and_describe_come_from_the_same_statement():
    assert argspec.usage(PR_LIVE) == "pr_live:<pr>[@<checkout>]"
    text = argspec.describe(PR_LIVE)
    assert "pr_live:<pr>[@<checkout>]" in text and "one of app, claude-ops, tools" in text and "pr_live:159@claude-ops" in text


def test_last_finds_the_lead_from_the_end():
    spec = Spec("w", (Field("a", "text"), Field("b", "text", lead="::", last=True)))
    assert argspec.read(spec, "x::y::z") == {"a": "x::y", "b": "z"}


def test_a_command_with_no_argument_refuses_one():
    spec = Spec("helper_room", ())
    assert argspec.read(spec, "  ") == {}
    with pytest.raises(ArgumentError) as e:
        argspec.read(spec, "3")
    assert "takes no argument" in str(e.value)


def test_surrounding_space_is_no_part_of_the_argument():
    assert argspec.read(PR_LIVE, "  159  ")["pr"] == "159"


def test_a_shape_overrides_the_generated_usage():
    spec = Spec("w", (Field("a", "text"),), shape="w:<a>[@<stamp>]")
    assert argspec.usage(spec) == "w:<a>[@<stamp>]"


def test_an_at_sign_inside_the_last_field_is_not_a_lead():
    spec = Spec("w", (Field("path", "a path"), Field("size", "a size", pattern=r"\d+", lead="@", optional=True),
                      Field("text", "text", lead="::")))
    assert argspec.read(spec, "/tmp/x::mail me@example.org") == {"path": "/tmp/x", "size": None, "text": "mail me@example.org"}
    assert argspec.read(spec, "/tmp/x@12::t")["size"] == "12"


def test_the_usage_separates_fields_without_a_lead_by_a_space():
    assert argspec.usage(SPACED) == "passes:<uri> <name> <n>"


def test_an_optional_part_with_a_pattern_is_present_only_when_its_text_fits():
    spec = Spec("w", (Field("path", "a path"), Field("stamp", "size.inode", pattern=r"\d+\.\d+", lead="@", optional=True),
                      Field("text", "text", lead="::")))
    assert argspec.read(spec, "/tmp/report@17.log::t") == {"path": "/tmp/report@17.log", "stamp": None, "text": "t"}
    assert argspec.read(spec, "/tmp/report@17.5::t")["stamp"] == "17.5"


def test_a_field_that_is_optional_and_found_from_the_end_is_refused_when_the_format_is_built():
    with pytest.raises(ValueError) as e:
        Spec("w", (Field("file", "a name"), Field("tag", "a tag", lead="::", optional=True, last=True)))
    assert "tag" in str(e.value)


def test_a_required_field_found_from_the_end_splits_on_the_last_lead_and_refuses_when_there_is_none():
    for pattern in (None, r"\w+"):
        spec = Spec("w", (Field("file", "a name"), Field("tag", "a tag", pattern=pattern, lead="::", last=True)))
        assert argspec.read(spec, "a::b::c") == {"file": "a::b", "tag": "c"}
        assert argspec.read(spec, "a::c") == {"file": "a", "tag": "c"}
        with pytest.raises(ArgumentError) as e:
            argspec.read(spec, "a")
        assert "tag is missing" in str(e.value)
