"""checks.py — wait for the checks on a pull request's head, and say in the exit status how they ended.

`gh pr checks --watch` exits 1 when a check failed, and also when gh could not ask at all. gh reads the
checks through GitHub's GraphQL API, and once its hourly allowance is used up every read is refused
within a second, while the REST API still has room. A caller that reads the exit status, such as a
background wait, then takes "could not read" for "a test failed".

This reads the pull request and its checks over the REST API, with the same reading and the same
decision `claude-ops merge` uses (merge.read_pull_request, verdict, gate_blockers), and gives each
outcome its own exit status. A read refused for the rate limit, or one that gets no answer, is tried
again at the next look and never counts as a failure.

    claude-ops checks 123 --wait                          # the repository of the current folder
    claude-ops checks 123 --repo owner/name --wait --timeout 1h --interval 60
    claude-ops checks 123 --repo owner/name               # read once, the same exit codes

"Passed" is merge's reading. Every check on the head passed, no workflow run on the head is still
going, every check the base branch requires has reported (where that list can be read), and with
--wait that picture still holds --settle seconds later, because a run is created a moment after a
push. The head is read again on each look, so a push while it waits is followed to the new head, and
the head that was judged is named in the last line.

A pull request in conflict with its base is its own answer. GitHub starts no pull request workflow then, so the
checks of other apps can all be green while no test ran. When no workflow of the repository ran on the head, that is
exit 9 and never a pass.

Exit codes: 0 every check passed, 3 a check did not pass (named, with what it said), 4 GitHub could not
be read until the timeout, or refused a read no later read can change (no such pull request, no
access), 9 it conflicts with its base and no workflow ran on its head, 2 checks still running at the timeout (or none
reported), 1 the arguments were wrong.
"""
from __future__ import annotations

import argparse
import sys
import time

from . import merge
from .waiting import span, span_words

#: the defaults of --timeout, --interval and --settle, in seconds
TIMEOUT_S, INTERVAL_S, SETTLE_S = 1800.0, 30.0, 60.0


def judge(number: str, repo: str | None = None, *, wait: bool = False, timeout_s: float = TIMEOUT_S,
          interval_s: float = INTERVAL_S, settle_s: float = SETTLE_S, gh=None, env: dict | None = None,
          sleep=time.sleep, clock=time.monotonic) -> tuple[int, str]:
    """(exit code, one line) for the checks on the pull request's head.

    Without `wait` it reads once: 0 passed, 3 failed, 4 unreadable, 9 in conflict with nothing run, 2 anything else
    (running, none, a run still going). With `wait` it reads every `interval_s` until one of those is final or
    `timeout_s` has passed. `gh(args)` runs gh and returns a CompletedProcess; tests pass their own."""
    code, said, pr = merge.wait_until_green(
        number, repo, timeout_s=timeout_s if wait else 0, poll_s=interval_s,
        settle_s=settle_s if wait else 0, follow_head=True, need_open=False,
        give_up_without_checks=False, gh=gh, env=env, sleep=sleep, clock=clock)
    if code == 0:
        return 0, f"{said} ({len(pr.get('statusCheckRollup') or [])} checks)"
    if not wait:                     # one read has no timeout to speak of
        for words in (" until the timeout", " at the timeout", " by the timeout"):
            said = said.replace(words, "")
    return code, said


class _Parser(argparse.ArgumentParser):
    """argparse ends a usage error with 2, which here means "still running", so it ends with 1."""

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")


def main(argv: list[str] | None = None) -> int:
    ap = _Parser(prog="claude-ops checks",
                 description="Wait for the checks on a pull request's head over GitHub's REST API. Exit 0 every "
                             "check passed, 3 a check did not pass, 4 GitHub could not be read until the timeout, "
                             "9 it conflicts with its base and no workflow ran, 2 checks still running at the timeout, "
                             "1 wrong arguments. A rate-limit refusal is "
                             "retried, never counted as a failure.")
    ap.add_argument("number", help="the pull request number")
    ap.add_argument("--repo", help="owner/name (default: the repository of the current folder)")
    ap.add_argument("--wait", action="store_true",
                    help="wait until the checks end or the timeout passes (default: read once)")
    ap.add_argument("--timeout", type=span("s"), default=TIMEOUT_S, metavar="TIME",
                    help=f"how long to wait with --wait, 90s, 40m or 2h; a bare number is seconds, where merge's is "
                         f"minutes (default {TIMEOUT_S:g})")
    ap.add_argument("--interval", type=float, default=INTERVAL_S, metavar="SECONDS",
                    help=f"seconds between reads with --wait (default {INTERVAL_S:g})")
    ap.add_argument("--settle", type=float, default=SETTLE_S, metavar="SECONDS",
                    help="with --wait, how long a green picture must hold before it counts, since a run is "
                         f"created a moment after a push (default {SETTLE_S:g})")
    a = ap.parse_args(argv)
    if min(a.timeout, a.interval, a.settle) < 0:
        ap.error("--timeout, --interval and --settle cannot be negative")
    if a.wait:
        print(f"waiting at most {span_words(a.timeout)}", file=sys.stderr, flush=True)
    code, said = judge(a.number, a.repo, wait=a.wait, timeout_s=a.timeout, interval_s=a.interval,
                       settle_s=a.settle)
    print(said, file=sys.stdout if code == 0 else sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
