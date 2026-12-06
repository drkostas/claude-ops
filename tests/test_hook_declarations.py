"""Every hook that can run as a program is declared in hooks/status.json, with a reason whenever a
setup is not expected to wire it.

A hook does nothing until something names it as an entry point. So a hook nobody names is either
deliberately off or an oversight, and from the outside those look identical. Reading the entry
points cannot tell them apart either, because it reports only that the name is absent. The reason is
the only thing that can, and a reason exists only if somebody wrote one down.

This test therefore treats an undeclared hook as an oversight. A new hook fails it until its line is
added, which costs one line when the intent is fresh and is the only moment anybody knows it. The
count of hooks nobody has explained may only fall.
"""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "src" / "claude_ops" / "hooks"
STATUS = HOOKS / "status.json"

# Hooks whose absence from the entry points nobody has explained. It may only shrink: lower it in
# the same change that records a reason, and never raise it to admit a new one.
UNEXPLAINED_CEILING = 1

NEEDS_REASON = {"retired", "conditional", "undecided"}


def runnable_hooks(folder):
    """The hooks that can run as a program, which are the only ones an entry point can name."""
    out = []
    for f in sorted(folder.glob("*.py")):
        if f.stem == "__init__":
            continue
        if re.search(r"^def main\(", f.read_text(errors="ignore"), re.M):
            out.append(f.stem)
    return out


def undeclared(found, declared):
    """Hooks that can run and that nothing in the declaration accounts for."""
    return sorted(set(found) - set(declared))


def stale(found, declared):
    """Declared names with no hook behind them any more."""
    return sorted(set(declared) - set(found))


def _load():
    doc = json.loads(STATUS.read_text())
    return doc, doc["hooks"]


def test_every_runnable_hook_is_declared():
    _, hooks = _load()
    assert undeclared(runnable_hooks(HOOKS), hooks) == []


def test_no_declaration_outlives_its_hook():
    _, hooks = _load()
    assert stale(runnable_hooks(HOOKS), hooks) == []


def test_every_status_is_one_the_file_defines():
    doc, hooks = _load()
    known = set(doc["_statuses"])
    assert sorted({v["status"] for v in hooks.values()} - known) == []


def test_a_hook_not_expected_to_be_wired_carries_a_reason():
    _, hooks = _load()
    missing = sorted(name for name, v in hooks.items()
                     if v["status"] in NEEDS_REASON and not v.get("reason", "").strip())
    assert missing == []


def test_the_unexplained_count_has_not_risen():
    _, hooks = _load()
    unexplained = sorted(n for n, v in hooks.items() if v["status"] == "undecided")
    assert len(unexplained) <= UNEXPLAINED_CEILING, unexplained


def test_the_checks_report_a_planted_fault():
    """The control. Without it, every assertion above passes equally well on a reader that always
    answers nothing, and a silent reader is indistinguishable from a clean repository."""
    _, hooks = _load()
    found = runnable_hooks(HOOKS)
    assert undeclared(found + ["a_hook_nobody_declared"], hooks) == ["a_hook_nobody_declared"]
    assert stale(found, list(hooks) + ["a_declaration_with_no_hook"]) == ["a_declaration_with_no_hook"]


def test_the_reader_finds_the_hooks_at_all():
    """The second control. A folder-scanning reader that matched nothing would make the two
    difference checks trivially empty, so assert it sees a population before trusting a zero."""
    found = runnable_hooks(HOOKS)
    assert len(found) > 10, found
