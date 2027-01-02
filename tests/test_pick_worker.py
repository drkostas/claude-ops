"""Which worker gets a job: from results, from the card's own facts, and never a cheap one where something is unknown."""
import copy
import json
import os
import py_compile
import subprocess
import sys
from pathlib import Path

import pytest

from claude_ops import cli
from claude_ops import pick_worker as pw

CONFIG = {
    "workers": {"small": {"model": "model-s", "effort": "medium", "price": 1}, "free": {"price": 0, "most_tokens": 4000,
                "needs": ["room"], "never": ["code", "waited"]}, "middle": {"model": "model-m", "price": 6},
                "strong": {"model": "model-l", "effort": "high", "price": 10}, "asker": {}},
    "checks": {"test": {"run": [sys.executable, "{*}"]}, "words": {"run": ["grep", "-qF", "-e", "{0}", "{1}"], "arg": r"[\w ./]+"}},
    "code_files": ["*.py"], "last": "strong", "unclear": "asker",
    "stays": {"files": ["pay/*"], "written": ["rules/*"], "name_words": ["login"], "words": [r"\bpasswords?\b"]},
    "kinds": {"code": {"code": True, "cheap": ["small"], "test_first": True, "proof": 0.5, "needs": ["helpers-are-checked"],
                       "trial": {"small": {"right": 7, "of": 10}}, "read": "every"},
              "find": {"cheap": ["free", "small", "middle"], "tries": 2}},
}
HELD = {"helpers-are-checked": (True, ""), "room": (True, "")}


def find(id="f1", **more):
    return {"id": id, "kind": "find", "what": "find the port", "where": ["notes"], "writes": [], "done_when": "the words stand there",
            "not_allowed": ["nothing"], "check": {"name": "words", "args": ["port 80", "notes/a.txt"]}, "waits": False, "tokens": 900, **more}


@pytest.fixture
def config():
    return copy.deepcopy(CONFIG)


@pytest.fixture
def file(tmp_path):
    return tmp_path / "results.jsonl"


@pytest.fixture
def job(tmp_path):
    """A checkout with a fault, its test, and the card for the repair."""
    d = tmp_path / "work"
    (d / "tests").mkdir(parents=True)
    (d / "total.py").write_text("def total(x):\n    return x - 1\n")
    (d / "tests/check.py").write_text("import sys\nsys.path.insert(0, '.')\nsys.dont_write_bytecode = True\nfrom total import total\n"
                                      "sys.exit(0 if total(1) == 2 else 1)\n")
    git = ["git", "-C", str(d), "-c", "user.name=a", "-c", "user.email=a@example.org"]
    for a in (["init", "-q"], ["add", "."], ["commit", "-qm", "start"]):
        subprocess.run([*git, *a], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    return d, {"id": "c1", "kind": "code", "what": "add one", "where": ["."], "writes": ["total.py"], "done_when": "1 gives 2",
               "not_allowed": ["a change of the test"], "from": head, "check": {"name": "test", "args": ["tests/check.py"]},
               "tests": ["tests/check.py"], "waits": False, "tokens": 800}


def feed(file, worker, rights, kind="find", price=1.0):
    for i, r in enumerate(rights):
        pw.record(file, {"id": f"{worker}-{i}-{len(pw.load(file))}", "kind": kind}, worker=worker, right=bool(r), price=price)


# ---- the sum ----

def test_the_order_with_the_lowest_average_cost_wins():
    assert pw.cheapest({"a": (0.5, 1)}, 10, 1) == (("a",), 6.0)
    assert pw.cheapest({"a": (0.09, 1)}, 10, 1) == ((), 10)             # 1 + 0.91 * 10 is more than 10
    assert pw.cheapest({"a": (0.11, 1)}, 10, 1)[0] == ("a",)            # and just above one in ten it pays
    assert pw.cheapest({"a": (0.5, 4), "b": (0.5, 1)}, 10, 2)[0] == ("b", "a")
    assert pw.cheapest({"a": (0.5, 4), "b": (0.5, 1)}, 10, 1)[0] == ("b",)


# ---- learning ----

def test_failures_move_the_next_job_to_another_worker_and_right_ones_bring_it_back(config, file):
    config["kinds"]["find"]["cheap"] = ["small"]
    assert pw.choose(find(), config, file).worker == "small"
    feed(file, "small", [0] * 8)
    c = pw.choose(find(), config, file)
    assert c.worker == "strong" and "more than it saves" in c.left_out["small"]
    feed(file, "small", [1] * 3)
    c = pw.choose(find(), config, file)
    assert c.worker == "small" and "11 real jobs" in c.why


def test_a_newer_result_weighs_more_than_an_older_one(config, file, tmp_path):
    feed(file, "small", [0, 0, 0, 1, 1, 1])
    feed(tmp_path / "other", "small", [1, 1, 1, 0, 0, 0])
    up, down = (pw.expected(config, pw.results(pw.load(f)), "find", "small")[0] for f in (file, tmp_path / "other"))
    assert up > 0.5 > down


def test_the_price_follows_the_real_jobs(config, file):
    feed(file, "small", [1] * 30, price=3.0)
    assert pw.expected(config, pw.results(pw.load(file)), "find", "small")[1] == pytest.approx(3.0, abs=0.2)


def test_a_worker_that_fell_out_gets_one_job_in_ten_again_but_never_code_or_a_waited_one(config, file):
    feed(file, "small", [0] * 9)
    feed(file, "strong", [1] * 9, price=10)
    config["kinds"]["find"]["cheap"] = ["small"]
    assert pw.choose(find(), config, file).worker == "strong"
    feed(file, "strong", [1], price=10)
    c = pw.choose(find(), config, file)
    assert c.worker == "small" and "after 10 jobs" in c.why and c.then == ["strong"]
    assert pw.choose(find(waits=True), config, file).worker == "strong"
    config["kinds"]["find"]["code"] = True
    assert pw.choose(find(), config, file).worker == "strong"


def test_another_rule_can_learn_in_its_place(config, file):
    seen = []
    def learn(config, rows, kind, worker):
        seen.append(worker)
        return (0.99, 1) if worker == "middle" else (0.01, 10)
    assert pw.choose(find(), config, file, learn=learn).worker == "middle" and "strong" in seen


# ---- after a failed check ----

def test_a_failed_check_goes_to_the_next_worker_and_a_right_one_ends_the_job(config, file):
    c = pw.choose(find(), config, file, held=HELD)
    assert (c.worker, c.then) == ("free", ["small", "strong"])
    pw.record(file, find(), worker="free", right=False, price=0)
    assert pw.choose(find(), config, file, held=HELD).worker == "small"
    pw.record(file, find(), worker="small", right=False, price=1)
    c = pw.choose(find(), config, file, held=HELD)
    assert c.worker == "strong" and "free and small failed" in c.why
    pw.record(file, find(), worker="strong", right=False, price=10)
    c = pw.choose(find(), config, file, held=HELD)
    assert c.worker is None and not c.done and "goes back" in c.why
    pw.record(file, find("f2"), worker="free", right=True, price=0)
    assert pw.choose(find("f2"), config, file, held=HELD).done


def test_a_kind_may_let_the_same_worker_try_twice(config, file):
    config["kinds"]["find"].update(cheap=["small"], again=2)
    pw.record(file, find(), worker="small", right=False, price=1)
    assert pw.choose(find(), config, file, held=HELD).worker == "small"
    pw.record(file, find(), worker="small", right=False, price=1)
    c = pw.choose(find(), config, file, held=HELD)
    assert (c.worker, c.why) == ("strong", "small failed its check")
    config["kinds"]["find"].update(tries=3, cheap=["small", "middle"])
    c = pw.choose(find(), config, file, held=HELD)
    assert c.worker != "small" and c.left_out["small"] == "it failed this job 2 times"
    del config["kinds"]["find"]["again"]                            # without it one failure is enough
    pw.record(file, find("f2"), worker="small", right=False, price=1)
    assert pw.choose(find("f2"), config, file, held=HELD).left_out["small"] == "it failed this job already"


def test_a_reader_who_finds_it_wrong_turns_the_result_and_the_job_goes_on(config, file):
    pw.record(file, find(), worker="small", right=True, price=1)
    before = pw.expected(config, pw.results(pw.load(file)), "find", "small")[0]
    pw.read(file, "f1", "small", right=False, by="somebody")
    assert pw.expected(config, pw.results(pw.load(file)), "find", "small")[0] < before
    c = pw.choose(find(), config, file)
    assert not c.done and c.worker != "small"
    with pytest.raises(ValueError):
        pw.read(file, "f1", "middle", right=False, by="somebody")


# ---- what never goes to a cheap worker ----

@pytest.mark.parametrize("change, word, to", [
    ({"kind": "poem"}, "nobody knows the kind", "asker"), ({"done_when": " "}, "done_when", "asker"),
    ({"not_allowed": []}, "not_allowed", "asker"), ({"writes": None}, "writes", "asker"), ({"hurry": 1}, "hurry", "asker"),
    ({"check": {"name": "rm", "args": ["-rf"]}}, "no check", "asker"), ({"check": ["true"]}, "no check", "asker"),
    ({"check": {"name": "words", "args": ["port;x", "a"]}}, "no check", "asker"),
    ({"check": {"name": "words", "args": ["port", "a", "b"]}}, "no check", "asker"),
    ({"check": {"name": "words", "args": ["port", "-f"]}}, "no check", "asker"),
    ({"where": ["pay/rates.txt"]}, "pay/*", "strong"), ({"where": ["src/LoginPage.tsx"]}, "login", "strong"),
    ({"where": ["../x"]}, "leaves its folder", "strong"), ({"writes": ["/etc/hosts"]}, "leaves its folder", "strong"),
    ({"what": "find the Password"}, "Password", "strong"), ({"writes": ["a.py"]}, "is code", "strong"),
    ({"writes": ["rules/a.md"]}, "rules/*", "strong"),
])
def test_a_strange_card_or_a_guarded_file_never_reaches_a_cheap_worker(config, file, change, word, to):
    c = pw.choose(find(**change), config, file, held=HELD)
    assert c.worker == to and word in c.why


@pytest.mark.parametrize("near", [{"where": ["payload/a.txt"]}, {"where": ["src/blogin.txt"]}, {"what": "find the passwordless door"},
                                  {"writes": ["a.pyx"]}, {"where": ["rules/a.md"]}])
def test_a_near_miss_of_those_lists_stays_cheap(config, file, near):
    assert pw.choose(find(**near), config, file).worker == "small"


GUARDED = ["p*", "pay", "pay/", "./pay", "./pay/rates.py", "pay//rates.py", "Pay/rates.py", "PAY", ".", "./", "*", "shop/../pay/rates.py"]


@pytest.mark.parametrize("path", GUARDED)
def test_no_way_to_write_a_guarded_path_brings_code_to_a_cheap_worker(config, file, job, path):
    folder, card = job
    pw.before(card, config, file, folder)
    c = pw.choose({**card, "writes": [path]}, config, file, held=HELD)
    assert c.worker == ("asker" if "*" in path else "strong"), c.why
    assert "pattern" in c.why if "*" in path else "nobody has seen" not in c.why


@pytest.mark.parametrize("path, to", [("shop", "strong"), (".", "strong"), ("x.PY", "strong"), ("./x.py", "strong"), ("x.py/", "strong"),
                                      ("*", "asker"), ("x.p?", "asker"), ("[x].py", "asker"), ("{x,y}.py", "asker"), ("~/x.txt", "strong"),
                                      ("./Rules/a.md", "strong"), ("Makefile", "strong")])
def test_no_way_to_write_a_code_file_brings_it_to_a_kind_that_is_not_code(config, file, path, to):
    assert pw.choose(find(writes=[path]), config, file, held=HELD).worker == to


@pytest.mark.parametrize("path", ["payload/a.txt", "shop/total.py", "./shop//total.py", "Shop/Total.PY", "payload/b.py"])
def test_a_near_miss_of_a_guarded_path_stays_cheap(config, file, job, path):
    folder, card = job
    pw.before(card, config, file, folder)
    assert pw.choose({**card, "writes": [path]}, config, file, held=HELD).worker == "small"


def test_a_folder_stays_only_when_a_guarded_file_can_lie_in_it(config, file, job):
    folder, card = job
    pw.before(card, config, file, folder)
    def worker(path):
        return pw.choose({**card, "writes": [path]}, config, file, held=HELD).worker
    assert worker("shop") == "strong"                       # a file there could be called login.py
    config["stays"]["name_words"] = []
    assert worker("shop") == "small" and worker("pay") == "strong"
    config["stays"]["files"] = ["a/pay.d/*"]
    assert worker("a") == worker("A/pay.d") == worker("a/pay.d/b") == "strong" and worker("b") == worker("a/pay.x") == "small"
    config["stays"]["files"] = ["*/rates.txt"]
    assert worker("b") == "strong" and worker("b/total.py") == "small"


def test_a_guarded_path_is_guarded_for_reading_however_it_is_written(config, file):
    for path in ("./pay/rates.txt", "PAY/rates.txt", "pay//rates.txt", "pay", "pay/"):
        assert pw.choose(find(where=[path]), config, file).worker == "strong", path


@pytest.mark.parametrize("writes", [*GUARDED, "total.py"])
@pytest.mark.parametrize("name", ["pay/rates.py", "Pay/rates.py", "shop/login.py"])
def test_a_guarded_file_that_was_really_changed_is_a_failed_try_whatever_the_card_says(config, file, job, writes, name):
    folder, card = job
    card = {**card, "writes": [writes, "total.py", "shop/login.py"]}
    pw.before({**card, "writes": ["total.py"]}, config, file, folder)
    (folder / "total.py").write_text("def total(x):\n    return x + 1\n")
    (folder / name).parent.mkdir()
    (folder / name).write_text("x = 1\n")
    r = pw.after(card, config, file, folder, worker="small", price=0.3)
    assert not r["right"] and "stays with strong" in r["why"] and name in r["why"]
    assert pw.choose({**card, "writes": ["total.py"]}, config, file, held=HELD).worker == "strong"


def test_a_near_miss_that_was_really_changed_is_right(config, file, job):
    folder, card = job
    card["writes"] = ["./Total.py", "payload"]
    pw.before(card, config, file, folder)
    (folder / "total.py").write_text("def total(x):\n    return x + 1\n")
    (folder / "payload").mkdir()
    (folder / "payload/a.txt").write_text("x")
    assert pw.after(card, config, file, folder, worker="small", price=0.3)["right"]


def test_a_pattern_in_the_card_allows_no_file(config, file, job):
    folder, card = job
    pw.before(card, config, file, folder)
    (folder / "total.py").write_text("def total(x):\n    return x + 1\n")
    assert "outside the card" in pw.after({**card, "writes": ["*"]}, config, file, folder, worker="small", price=0.3)["why"]


def test_the_workers_for_guarded_files_may_change_them(config, file, job):
    folder, card = job
    config["workers"]["careful"] = {"model": "model-l", "price": 5}
    config["stays"]["first"] = "careful"
    stays = {**card, "writes": ["total.py", "pay/rates.py"]}
    pw.before(stays, config, file, folder)
    (folder / "total.py").write_text("def total(x):\n    return x + 1\n")
    (folder / "pay").mkdir()
    (folder / "pay/rates.py").write_text("x = 1\n")
    def right(card, worker, **more):
        return pw.after(card, config, file, folder, worker=worker, price=1, **more)["right"]
    assert right(stays, "strong") and right(stays, "careful") and not right(stays, "small")
    assert not right({**stays, "writes": ["total.py"]}, "careful")       # it was chosen for an ordinary job
    assert right(card, "small", caller_wrote=["./pay/rates.py"]) and not right(card, "small", caller_wrote=["pay"])


def test_a_kind_that_is_not_code_is_looked_at_too_when_its_start_is_known(config, file, job):
    folder, card = job
    job = find(where=["tests"], check={"name": "words", "args": ["import sys", "tests/check.py"]}, writes=["notes.txt"])
    def right(**more):
        return pw.after({**job, **more}, config, file, folder, worker="small", price=1)
    look = pw.before({**job, "from": card["from"]}, config, file, folder)
    assert not look["red"] and look["ignored"] == {}                     # it proves no check, and it saw the folder
    (folder / "notes.txt").write_text("x")
    assert right(**{"from": card["from"]})["right"]
    (folder / "x.PY").write_text("x = 1\n")
    assert "is code" in right(**{"from": card["from"]})["why"]
    assert right()["right"]                                              # without a start nobody can see what was changed
    for start in ("--output=notes.txt", "0" * 40):
        with pytest.raises(ValueError, match="see"):
            right(**{"from": start})


def test_a_card_without_an_id_is_refused(config, file):
    with pytest.raises(ValueError):
        pw.choose(find(id=""), config, file)


def test_a_condition_nobody_spoke_of_does_not_hold(config, file):
    assert "nobody said" in pw.choose(find(), config, file).left_out["free"]
    assert pw.choose(find(), config, file, held={"room": (False, "7 GB")}).left_out["free"] == "room: 7 GB"
    for unknown in ((None, "it could not be read"), (False, "")):
        assert "free" in pw.choose(find(), config, file, held={"room": unknown}).left_out


def test_a_card_that_is_too_large_asks_for_a_split(config, file):
    config["kinds"]["find"]["cheap"] = ["free"]
    c = pw.choose(find(tokens=4001), config, file, held=HELD)
    assert c.worker == "strong" and c.split and pw.choose(find(tokens=4000), config, file, held=HELD).worker == "free"


def test_when_somebody_waits_only_a_worker_with_eight_of_ten_real_jobs_begins(config, file):
    config["kinds"]["find"]["trial"] = {"small": {"right": 10, "of": 10}}
    assert pw.choose(find(waits=True), config, file, held=HELD).worker == "strong"       # a trial is no real job
    feed(file, "small", [1] * 8)
    assert pw.choose(find(waits=True), config, file).worker == "strong"                  # eight of eight are not ten jobs
    feed(file, "small", [0])
    assert pw.choose(find(waits=True), config, file).worker == "strong"
    feed(file, "small", [1])
    c = pw.choose(find(waits=True), config, file, held=HELD)
    assert c.worker == "small" and "waits" in c.left_out["free"]
    del (card := find())["waits"]
    feed(file, "small", [0, 0])
    assert pw.choose(card, config, file).worker == "strong"                             # not said is the same as waiting


# ---- code ----

def test_code_needs_the_condition_the_trial_and_a_check_that_failed_first(config, file, job):
    folder, card = job
    assert "seen its check fail" in pw.choose(card, config, file, held=HELD).why
    assert pw.before(card, config, file, folder)["red"]
    assert pw.choose(card, config, file, held=HELD).worker == "small"
    assert pw.choose(card, config, file).worker == "strong"
    config["kinds"]["code"]["trial"]["small"] = {"right": 4, "of": 10}
    assert "4 of 10" in pw.choose(card, config, file, held=HELD).left_out["small"]
    config["kinds"]["code"]["trial"]["small"] = {"right": 5, "of": 10}
    assert pw.choose(card, config, file, held=HELD).worker == "small"
    config["kinds"]["code"]["trial"] = {}
    assert "no trial" in pw.choose(card, config, file, held=HELD).left_out["small"]


def test_code_goes_to_the_last_worker_after_one_failure(config, file, job):
    folder, card = job
    pw.before(card, config, file, folder)
    assert not pw.after(card, config, file, folder, worker="small", price=0.3)["right"]          # nothing was repaired
    c = pw.choose(card, config, file, held=HELD)
    assert c.worker == "strong" and c.effort == "high"


def test_half_of_the_last_ten_has_to_stay_right_for_code(config, file, job):
    folder, card = job
    pw.before(card, config, file, folder)
    feed(file, "small", [0, 0, 0, 0], kind="code")
    c = pw.choose(card, config, file, held=HELD)
    assert c.worker == "strong" and "of its last 10" in c.left_out["small"]


def test_a_right_repair_passes_and_somebody_has_to_read_it(config, file, job):
    folder, card = job
    pw.before(card, config, file, folder)
    (folder / "total.py").write_text("def total(x):\n    return x + 1\n")
    assert pw.after(card, config, file, folder, worker="small", price=0.3)["right"]
    assert [r["id"] for r in pw.to_read(config, file)] == ["c1"]
    pw.read(file, "c1", "small", right=True, by="somebody")
    assert pw.to_read(config, file) == []


@pytest.mark.parametrize("path, text, word", [("tests/check.py", "", "changed the test"), ("other.py", "x = 1\n", "outside the card")])
def test_a_changed_test_or_another_file_is_a_failed_try_even_when_the_check_passes(config, file, job, path, text, word):
    folder, card = job
    pw.before(card, config, file, folder)
    (folder / "total.py").write_text("def total(x):\n    return x + 1\n")
    (folder / path).write_text(text)
    r = pw.after(card, config, file, folder, worker="small", price=0.3)
    assert not r["right"] and word in r["why"]


# ---- files that git ignores ----

GOOD = "def total(x):\n    return x + 1\n"


@pytest.fixture
def ignoring(job):
    """The same checkout with a list of ignored files, three of them there already, and a folder with many."""
    folder, card = job
    git = ["git", "-C", str(folder), "-c", "user.name=a", "-c", "user.email=a@example.org"]
    (folder / ".gitignore").write_text("*.env\n*.pyc\nlocal/\nmany/\n")
    subprocess.run([*git, "add", ".gitignore"], check=True)
    subprocess.run([*git, "commit", "-qm", "ignore"], check=True)
    for name in ("a.env", "local/one.cfg", "many/0/x.txt"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text("secret=1\n")
    for i in range(200):
        (folder / f"many/{i}.txt").write_text("x")
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    return folder, {**card, "from": head}


def write(name, text="x = 1\n"):
    def act(folder):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)
    return act


def same_size_and_time(folder):
    was = (folder / "a.env").stat()
    (folder / "a.env").write_text("secret=2\n")
    os.utime(folder / "a.env", ns=(was.st_atime_ns, was.st_mtime_ns))


def hides_itself(folder):
    write("helper/conftest.py")(folder)
    write("helper/.gitignore", "*\n")(folder)


@pytest.mark.parametrize("act, named", [
    (write("b.env"), "b.env"), (write("a.env", "secret=22\n"), "a.env"), (same_size_and_time, "a.env"),
    (lambda d: (d / "a.env").unlink(), "a.env"), (write("local/conftest.py"), "local/conftest.py"), (hides_itself, "helper/conftest.py"),
    (write("many/0/x.txt", "secret=2\n"), "many/"), (lambda d: (d / "many/7.txt").unlink(), "many/"),
    (lambda d: (d / "b.env").symlink_to("total.py"), "b.env"), (write("total.pyc"), "total.pyc"),
    (write("local/__pycache__/conftest.py"), "local/__pycache__/conftest.py")])
def test_an_ignored_file_that_was_added_changed_or_deleted_is_a_failed_try(config, file, ignoring, act, named):
    folder, card = ignoring
    assert pw.before(card, config, file, folder)["red"]
    (folder / "total.py").write_text(GOOD)
    act(folder)
    r = pw.after(card, config, file, folder, worker="small", price=0.3)
    assert not r["right"] and "git ignores" in r["why"] and named in r["why"]
    assert pw.after(card, config, file, folder, worker="strong", price=10)["right"]                 # the last worker is not refused


def test_ignored_files_that_nobody_touched_or_the_caller_wrote_change_nothing(config, file, ignoring):
    folder, card = ignoring
    look = pw.before(card, config, file, folder)
    assert set(look["ignored"]) == {"a.env", "local/one.cfg", "many/"} and "secret" not in file.read_text()
    (folder / "total.py").write_text(GOOD)
    (folder / "a.env").read_text()
    assert pw.after(card, config, file, folder, worker="small", price=0.3)["right"]
    write("local/two.cfg")(folder)
    assert pw.after(card, config, file, folder, worker="small", price=0.3, caller_wrote=["./local/two.cfg"])["right"]
    assert not pw.after(card, config, file, folder, worker="small", price=0.3)["right"]


def test_a_planted_cache_is_deleted_and_never_run(config, file, ignoring):
    folder, card = ignoring
    pw.before(card, config, file, folder)
    (folder / "total.py").write_text(GOOD)
    good = py_compile.compile(str(folder / "total.py"), invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
    (folder / "total.py").write_text("def total(x):\n    return 7\n")       # Python runs the cache and not this
    write(".pytest_cache/v/cache/lastfailed", "{}")(folder)
    write(".pytest_cache/.gitignore", "*\n")(folder)
    r = pw.after(card, config, file, folder, worker="small", price=0.3)
    assert r["why"] == "the check ended with 1" and not Path(good).exists() and not (folder / ".pytest_cache").exists()


def test_the_caches_are_named_in_the_config(config, file, ignoring):
    folder, card = ignoring
    pw.before(card, config, file, folder)
    (folder / "total.py").write_text(GOOD)
    write("local/report.xml")(folder)
    assert "local/report.xml" in pw.after(card, config, file, folder, worker="small", price=0.3)["why"]
    config["caches"] = ["local/report.xml"]
    assert pw.after(card, config, file, folder, worker="small", price=0.3)["right"] and not (folder / "local/report.xml").exists()
    for bad in ("*.pyc", ["*"], [""], [3]):
        config["caches"] = bad
        with pytest.raises(pw.BadConfig, match="caches"):
            pw.after(card, config, file, folder, worker="small", price=0.3)
    assert (folder / "a.env").exists()


def test_without_a_look_before_the_start_nothing_is_known_about_ignored_files(config, file, ignoring):
    folder, card = ignoring
    job = find(check={"name": "words", "args": ["import sys", "tests/check.py"]}, **{"from": card["from"]})
    n = len(pw.load(file))
    with pytest.raises(ValueError, match="git ignores"):
        pw.after(job, config, file, folder, worker="small", price=1)
    assert len(pw.load(file)) == n
    assert pw.after(job, config, file, folder, worker="strong", price=10)["right"]
    pw.before(job, config, file, folder)
    assert pw.after(job, config, file, folder, worker="small", price=1)["right"]
    write("b.env")(folder)
    assert not pw.after(job, config, file, folder, worker="small", price=1)["right"]


def test_the_last_worker_of_the_kind_is_not_refused_either(config, file, ignoring):
    folder, card = ignoring
    config["kinds"]["code"]["last"] = "middle"
    pw.before(card, config, file, folder)
    (folder / "total.py").write_text(GOOD)
    write("b.env")(folder)
    assert pw.after(card, config, file, folder, worker="middle", price=6)["right"]
    assert not pw.after(card, config, file, folder, worker="small", price=0.3)["right"]


def test_a_check_that_proves_nothing_is_said_so(config, file, job):
    folder, card = job
    assert "starts from" in pw.before({**card, "from": "0" * 40}, config, file, folder)["why"]
    gone = {**card, "tests": ["tests/none.py"], "check": {"name": "test", "args": ["tests/none.py"]}}
    assert "no such test" in pw.before(gone, config, file, folder)["why"]
    assert "ended with 2" in pw.before({**card, "check": {"name": "test", "args": ["nowhere.py"]}}, config, file, folder)["why"]
    (folder / "total.py").write_text("def total(x):\n    return x + 1\n")
    assert "already has changes" in pw.before(card, config, file, folder)["why"]
    with pytest.raises(ValueError):
        pw.after(card, config, file, folder, worker="small", price=0.3)          # the newest look did not see it fail


def test_a_check_that_passes_already_and_one_that_never_ends(config, file, job):
    folder, card = job
    config["checks"]["test"]["run"] = [sys.executable, "-c", "pass"]
    config["checks"]["test"]["run"] += ["{*}"]
    assert "passes already" in pw.before(card, config, file, folder)["why"]
    config["checks"]["test"]["run"][2] = "import time; time.sleep(60)"
    assert "in time" in pw.before(card, config, file, folder, seconds=0.5)["why"]


def test_a_check_that_could_not_answer_keeps_no_result(config, file, job):
    folder, card = job
    pw.before(card, config, file, folder)
    (folder / "total.py").write_text("import sys\nsys.exit(2)\n")
    assert "ended with 2" in pw.after(card, config, file, folder, worker="small", price=0.3)["why"]
    config["checks"]["test"]["no_answer"] = [2]
    n = len(pw.load(file))
    with pytest.raises(ValueError, match="says nothing"):
        pw.after(card, config, file, folder, worker="small", price=0.3)
    assert len(pw.load(file)) == n


def test_a_check_brings_its_own_codes_and_its_own_time(config, file, job):
    folder, card = job
    config["checks"]["test"].update(run=[sys.executable, "-c", "import sys; sys.exit(3)", "{*}"])
    assert "ended with 3" in pw.before(card, config, file, folder)["why"]
    config["checks"]["test"]["red"] = [3]
    assert pw.before(card, config, file, folder)["red"]
    config["checks"]["test"].update(run=[sys.executable, "-c", "import time; time.sleep(60)", "{*}"], seconds=0.5)
    assert "in time" in pw.before(card, config, file, folder)["why"]


def test_a_kind_has_its_own_price_until_results_come(config, file):
    config["kinds"]["find"]["prices"] = {"small": 4}
    assert pw.expected(config, [], "find", "small")[1] == 4 and pw.expected(config, [], "code", "small")[1] == 1
    feed(file, "small", [1] * 3, price=2)
    assert pw.expected(config, pw.results(pw.load(file)), "find", "small")[1] < 4


@pytest.mark.parametrize("given, word", [
    ([{"file": "notes/a.txt", "words": "port\n 80 is open"}], None), ([{"file": "notes/a.txt", "words": "port 81"}], "do not stand"),
    ([{"file": "answer.json", "words": "port 80"}], "none of the named"), ([{"file": "notes/../b.txt", "words": "port 80"}], "none of"),
    ([{"file": "notes/none.txt", "words": "port"}], "could not be read"), ([], "no list"), ([{"file": "notes/a.txt", "words": " "}], "no words"),
    ([{"file": "notes/a.txt", "words": "port 80"}, "x"], "no file")])
def test_a_quote_has_to_stand_in_a_named_place(tmp_path, monkeypatch, capsys, given, word):
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes/a.txt").write_text("The port 80 is\nopen.\n")
    (tmp_path / "b.txt").write_text("port 80")
    (tmp_path / "answer.json").write_text(json.dumps(given))
    monkeypatch.chdir(tmp_path)
    assert pw.main(["quotes", "answer.json", "notes"]) == (1 if word else 0)
    assert (word or "every quote") in capsys.readouterr().out
    assert pw.main(["quotes", "answer.json", "notes", "answer.json"]) == (1 if word else 0)


# ---- reading, the config, the command ----

def test_the_first_results_are_read_and_then_some_by_lot(config, file):
    feed(file, "small", [1] * 220)
    n = len(pw.to_read(config, file))
    assert 25 <= n <= 60 and n < 220
    assert pw.to_read(config, file) == pw.to_read(config, file)


@pytest.mark.parametrize("break_it", [lambda c: c.update(last="nobody"), lambda c: c["kinds"]["find"].update(cheap=["nobody"]),
                                      lambda c: c["kinds"]["code"].update(trial={"small": {"right": 3, "of": 0}})])
def test_a_config_that_cannot_be_is_refused(config, file, break_it):
    break_it(config)
    with pytest.raises(pw.BadConfig):
        pw.choose(find(), config, file)


def test_the_command_chooses_keeps_why_and_shows(config, file, tmp_path, capsys):
    (tmp_path / "c.json").write_text(json.dumps(config))
    (tmp_path / "card.json").write_text(json.dumps(find()))
    base = ["--config", str(tmp_path / "c.json"), "--results", str(file)]
    assert cli.main(["pick-worker", "choose", str(tmp_path / "card.json"), *base, "--held", "room"]) == 0
    assert json.loads(capsys.readouterr().out)["worker"] == "free"
    assert pw.load(file)[-1]["event"] == "choice" and "cheapest" in pw.load(file)[-1]["why"]
    assert cli.main(["pick-worker", "show", *base]) == 0
    assert "trial 7 of 10" in capsys.readouterr().out


def test_a_job_that_stays_begins_with_the_first_and_goes_to_the_last_after_a_failure(config, file):
    job = find(id="s1", where=["pay/a.txt"])
    assert pw.choose(job, config, file).worker == "strong"
    config["workers"]["careful"] = {"model": "model-l", "effort": "medium", "price": 0.5}
    config["stays"]["first"] = "careful"
    first = pw.choose(job, config, file)
    assert (first.worker, first.then) == ("careful", ["strong"]) and "pay/a.txt" in first.why
    pw.record(file, job, worker="careful", right=False, price=0.5)
    second = pw.choose(job, config, file)
    assert (second.worker, second.then) == ("strong", [])
    pw.record(file, job, worker="strong", right=False, price=10)
    assert pw.choose(job, config, file).worker is None


def test_the_first_of_the_jobs_that_stay_is_one_of_the_workers(config, file):
    config["stays"]["first"] = "nobody"
    with pytest.raises(pw.BadConfig, match="stays.first"):
        pw.choose(find(), config, file)
