"""A test waits for a condition with `claude_ops.waiting.until` and a deadline, never with a loop that counts sleeps.

A loop such as `for _ in range(100): ...; time.sleep(0.05)` has a deadline made of its sleeps alone. On a loaded
machine each check of the condition takes longer while the sleeps stay the same, so the work it waits for gets no more
room just when it needs more, and a test that passes alone fails inside the full suite. `waiting.until` checks at
once and takes its deadline from the clock, so a deadline tied to what the wait guards (a child that sleeps 60 s, a
file a tool writes) costs nothing when the condition comes early.
"""
import ast
from pathlib import Path

TESTS = Path(__file__).parent


def counted_waits(source: str) -> list[int]:
    """The line of each `for ... in range(...)` loop whose body both sleeps and breaks."""
    out = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.For) and isinstance(node.iter, ast.Call)
                and getattr(node.iter.func, "id", "") == "range"):
            continue
        inner = list(ast.walk(ast.Module(body=node.body, type_ignores=[])))
        sleeps = any(isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) == "sleep"
                     for n in inner)
        if sleeps and any(isinstance(n, ast.Break) for n in inner):
            out.append(node.lineno)
    return out


def test_no_test_waits_by_counting_sleeps():
    found = [f"{f.name}:{n}" for f in sorted(TESTS.glob("*.py")) for n in counted_waits(f.read_text())]
    assert not found, ("these loops wait by counting sleeps, so their deadline does not grow on a loaded machine; "
                       f"wait with claude_ops.waiting.until and a deadline tied to what they guard: {found}")


def test_the_scan_finds_a_counted_wait_in_either_spelling():
    dotted = "import time\nfor _ in range(50):\n    if done():\n        break\n    time.sleep(0.1)\n"
    bare = "from time import sleep\nx = 1\nfor i in range(9):\n    if done():\n        break\n    sleep(0.1)\n"
    assert counted_waits(dotted) == [2]
    assert counted_waits(bare) == [3]


def test_the_scan_leaves_alone_a_retry_without_sleep_a_fixed_sample_and_until():
    retry = "for attempt in range(3):\n    if send():\n        break\n"
    samples = "import time\nfor _ in range(3):\n    readings.append(read())\n    time.sleep(0.1)\n"
    waits = "from claude_ops import waiting\nwaiting.until(done, most=30)\n"
    assert counted_waits(retry) == [] and counted_waits(samples) == [] and counted_waits(waits) == []
