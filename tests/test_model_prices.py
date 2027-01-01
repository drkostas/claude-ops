"""model_prices: the price page read into one table, and an old table that stays when the page cannot be used."""
from __future__ import annotations

import datetime as dt
import json

import pytest

from claude_ops import cli, model_prices as mp

HEAD = ("| Model | Base input tokens | 5m cache writes | 1h cache writes | Cache hits and refreshes | Output tokens |\n"
        "| :---- | :---- | :---- | :---- | :---- | :---- |\n")
OPUS = "| Claude Opus 9.1 | $4 / MTok | $5 / MTok | $8 / MTok | $0.20 / MTok<sup>2</sup> | $20 / MTok |\n"
OLD = ("| Claude Sonnet 8 ([retired, except on Another Cloud (run by others)](https://example.org/old)) | $3 / MTok | $3.75 / MTok "
       "| $6 / MTok | $0.30 / MTok | $15 / MTok |\n")
SHORT = "| Claude Haiku 9 (for prompts up to 100,000 tokens) | $0.10 / MTok | $0.125 / MTok | $0.20 / MTok | $0.01 / MTok | $0.50 / MTok |\n"
LONG = "| Claude Haiku 9 (for prompts over 100,000 tokens) | $0.50 / MTok | $0.625 / MTok | $1 / MTok | $0.05 / MTok | $2.50 / MTok |\n"
# what stands beside the table on the page: tables that also name models and prices
OTHER = ("\n## Batch\n\n| Model | Batch input | Batch output |\n| :-- | :-- | :-- |\n| Claude Opus 9.1 | $2 / MTok | $10 / MTok |\n"
         "\n| Model | Input | Output |\n| -- | -- | -- |\n| Claude Opus 9.1 | $8 USD / MTok | $40 USD / MTok |\n")
PAGE = "# Pricing\n\nAll prices are in USD.\n\n" + HEAD + OPUS + OLD + SHORT + LONG + OTHER
DAY = dt.datetime(2026, 1, 2, 12, 0, tzinfo=dt.timezone.utc)


def later(**kw):
    return DAY + dt.timedelta(**kw)


@pytest.fixture
def file(tmp_path):
    at = tmp_path / "state" / "prices.json"
    assert mp.update(at, get=lambda: PAGE, now=DAY).ok
    return at


def test_every_row_of_the_right_table_is_read():
    models = mp.parse(PAGE)
    assert list(models) == ["claude-opus-9-1", "claude-sonnet-8", "claude-haiku-9"]
    assert models["claude-opus-9-1"]["steps"] == [{"over": 0, "input": "4", "write_5m": "5", "write_1h": "8", "read": "0.20", "output": "20"}]
    assert models["claude-sonnet-8"]["note"] == "retired, except on Another Cloud (run by others)"
    assert [(s["over"], s["output"]) for s in models["claude-haiku-9"]["steps"]] == [(0, "0.50"), (100_000, "2.50")]


def test_the_columns_are_found_by_their_words_and_not_by_their_place():
    rows = [r.strip().strip("|").split("|") for r in (HEAD.splitlines()[0], "|--|--|--|--|--|--|", OPUS)]
    turned = "\n".join("|" + "|".join([r[0], *reversed(r[1:])]) + "|" for r in rows)
    assert mp.parse(turned)["claude-opus-9-1"]["steps"] == mp.parse(HEAD + OPUS)["claude-opus-9-1"]["steps"]


@pytest.mark.parametrize("page, says", [
    ("<html>Just a moment</html>", "found 0"),
    (HEAD, "empty"),
    (HEAD + OPUS + "\n" + HEAD + OPUS, "found 2"),
    (HEAD.replace("1h cache writes", "Long cache writes") + OPUS, "found 0"),
    (HEAD + OPUS + OLD.replace("$0.30 / MTok", "from $0.30 / MTok"), "price of Claude Sonnet 8 for reading again"),
    (HEAD + OPUS.replace("$20 / MTok", "$20 / 1K"), "for output"),
    (HEAD + OPUS.replace("$20 / MTok", ""), "for output"),
    (HEAD + OPUS.replace("$4 / MTok | ", ""), "5 cells"),
    (HEAD + OPUS.replace("$20 / MTok", "$2 / MTok"), "do not fit together"),
    (HEAD + SHORT, "steps of Claude Haiku 9"),
    (HEAD + SHORT + LONG.replace("100,000", "200,000"), "steps of Claude Haiku 9"),
    (HEAD + SHORT + LONG.replace("over 100,000", "between 100,000 and 200,000"), "for which prompts"),
    (HEAD + OPUS + OPUS, "steps of Claude Opus 9.1"),
])
def test_a_page_that_is_not_understood_is_refused_as_a_whole(page, says):
    with pytest.raises(mp.PageChanged, match=says):
        mp.parse(page)


def test_a_page_that_looks_different_leaves_the_old_table_and_says_its_age(file):
    before = mp.load(file)["models"]
    got = mp.update(file, get=lambda: "<html>Just a moment</html>", now=later(days=3))
    assert not got.ok and got.table["models"] == before == mp.load(file)["models"]
    assert mp.load(file)["read_at"] == DAY.isoformat() and mp.load(file)["last_try"]["ok"] is False
    text = " ".join(mp.said(got, later(days=3)))
    assert text.startswith("The price page looks different") and "It is 3 days old." in text


def test_a_page_that_cannot_be_reached_leaves_the_old_table_too(file):
    def down():
        raise TimeoutError("timed out")
    got = mp.update(file, get=down, now=later(hours=5))
    assert not got.ok and "could not be read (TimeoutError: timed out)" in got.why
    assert mp.cost("claude-opus-9-1", output=1_000_000, table=mp.load(file)) == 20
    assert "5 hours old" in " ".join(mp.said(got, later(hours=5)))


def test_a_page_with_most_models_missing_is_not_believed(file):
    got = mp.update(file, get=lambda: HEAD + OPUS, now=later(days=1))
    assert not got.ok and "2 models of the last table are not on the page" in got.why


def test_with_no_table_and_no_page_there_is_none(tmp_path):
    got = mp.update(tmp_path / "p.json", get=lambda: "", now=DAY)
    assert (got.ok, got.table) == (False, None) and not (tmp_path / "p.json").exists()
    assert mp.said(got)[-1] == "There is no older table to use."


def test_a_damaged_file_is_not_written_over(tmp_path):
    at = tmp_path / "p.json"
    at.write_text('{"models": ')
    got = mp.update(at, get=lambda: PAGE, now=DAY)
    assert not got.ok and "cannot be read" in got.why and at.read_text() == '{"models": '


def test_the_first_reading_is_no_change(tmp_path):
    got = mp.update(tmp_path / "p.json", get=lambda: PAGE, now=DAY)
    assert got.ok and got.first and got.changes == [] and mp.said(got) == ["Read the prices of 3 models."]


def test_a_changed_number_is_named_once_and_kept(file):
    page = PAGE.replace("$2.50 / MTok |\n", "$3 / MTok |\n").replace("$0.20 / MTok<sup>2</sup>", "$0.2 / MTok")
    got = mp.update(file, get=lambda: page, now=later(days=1))
    assert mp.said(got)[1:] == ["Claude Haiku 9, output, prompts over 100,000 tokens: $2.50 before, $3 now."]
    again = mp.update(file, get=lambda: page, now=later(days=2))
    assert again.changes == [] and mp.said(again) == ["Read the prices of 3 models. Nothing changed."]
    table = mp.load(file)
    assert [(c["at"], c["before"], c["after"]) for c in table["changes"]] == [(later(days=1).isoformat(), "2.50", "3")]
    assert table["read_at"] == later(days=2).isoformat()
    assert table["models"]["claude-haiku-9"]["since"] == later(days=1).isoformat()
    assert table["models"]["claude-sonnet-8"]["since"] == DAY.isoformat()


def test_a_new_model_is_said_and_one_that_left_keeps_its_prices(file):
    page = PAGE.replace(OLD, OPUS.replace("9.1", "9.2"))
    got = mp.update(file, get=lambda: page, now=later(days=1))
    assert mp.said(got)[1:] == ["Claude Opus 9.2 is new on the page.",
                               "Claude Sonnet 8 is no longer on the page. Its last prices are kept."]
    assert mp.cost("claude-sonnet-8", input=1_000_000, table=got.table) == 3
    assert mp.update(file, get=lambda: page, now=later(days=2)).changes == []
    assert [c["what"] for c in mp.update(file, get=lambda: PAGE.replace(OPUS, OPUS + OPUS.replace("9.1", "9.2")), now=later(days=3)).changes] == ["back"]


def test_a_price_step_that_begins_or_ends_is_said(file):
    flat = PAGE.replace(LONG, "").replace(" (for prompts up to 100,000 tokens)", "")
    ended = mp.said(mp.update(file, get=lambda: flat, now=later(days=1)))
    assert len(ended) == 6 and ended[-1] == "Claude Haiku 9, output, prompts over 100,000 tokens: the price step ended, it was $2.50."
    began = mp.said(mp.update(file, get=lambda: PAGE, now=later(days=2)))
    assert began[-1] == "Claude Haiku 9, output, prompts over 100,000 tokens: $2.50, a new price step."


def test_a_request_is_priced_with_all_five_numbers(file):
    got = mp.cost("claude-opus-9-1", input=1_000_000, write_5m=1_000_000, write_1h=1_000_000, read=1_000_000, output=1_000_000, table=mp.load(file))
    assert got == pytest.approx(4 + 5 + 8 + 0.20 + 20)


def test_the_whole_prompt_chooses_the_step_what_was_read_from_the_cache_included(file):
    t = mp.load(file)
    assert mp.cost("claude-haiku-9", input=10_000, read=90_000, output=1000, table=t) == pytest.approx((1000 + 900 + 500) / 1e6)
    assert mp.cost("claude-haiku-9", input=10_001, read=90_000, output=1000, table=t) == pytest.approx((5000.5 + 4500 + 2500) / 1e6)


@pytest.mark.parametrize("model", ["claude-opus-9-1", "claude-opus-9-1[1m]", "claude-opus-9-1-20260102", "claude-opus-9-1@20260102",
                                   "us.anthropic.claude-opus-9-1-20260102-v1:0", "anthropic/claude-opus-9-1"])
def test_a_model_is_found_as_usage_data_writes_it(file, model):
    assert mp.find(model, mp.load(file))["name"] == "Claude Opus 9.1"


@pytest.mark.parametrize("model", ["claude-opus-9", "claude-opus-9-2", "claude-opus-9-1-fast", "opus", "<synthetic>", "", None,
                                   "claude-sonnet-8-1"])
def test_a_model_that_is_not_in_the_table_is_never_given_another_ones_price(file, model):
    with pytest.raises(mp.UnknownModel):
        mp.rates(model, table=mp.load(file))


def test_a_date_behind_a_short_id_is_no_part_of_the_version(file):
    assert mp.find("claude-sonnet-8-20260102", mp.load(file))["name"] == "Claude Sonnet 8"


def test_a_new_file_is_read_without_a_restart(file):
    assert mp.rates("claude-opus-9-1", table=mp.load(file)).input == 4
    mp.update(file, get=lambda: PAGE.replace("$4 / MTok", "$4.50 / MTok"), now=later(days=1))
    assert mp.rates("claude-opus-9-1", table=mp.load(file)).input == 4.5


def test_the_command_says_what_it_did_and_how_old_the_table_is(file, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_OPS_MODEL_PRICES", str(file))
    assert cli.main(["model-prices"]) == 0
    out = capsys.readouterr().out
    assert "Claude Haiku 9, over 100,000" in out and mp.EFFORT in out and "days ago" in out
    monkeypatch.setattr(mp.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("no network")))
    assert cli.main(["model-prices", "--update"]) == 1
    assert "The table of 2026-01-02" in capsys.readouterr().err
    assert cli.main(["model-prices", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["effort"] == mp.EFFORT
    assert cli.main(["model-prices", "--file", str(file) + "x"]) == 2


def test_a_page_that_moved_off_https_is_not_read(monkeypatch):
    class Answer:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def geturl(self): return "http://example.org/"
        def read(self, n): return PAGE.encode()
    monkeypatch.setattr(mp.urllib.request, "urlopen", lambda *a, **k: Answer())
    with pytest.raises(OSError, match="not https"):
        mp.fetch()
