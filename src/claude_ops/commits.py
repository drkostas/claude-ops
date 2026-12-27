"""Which of some short hexadecimal tokens name one commit of a git repository.

A guard that reads free text for ids often meets a token that looks like an id and is a commit
("closes 38dde7fd"). Asking git one token at a time costs a process each, and every caller wrote its
own small `git cat-file -e` with its own environment and its own idea of what a failure means.
`known(repo, tokens)` asks once for all of them through `git cat-file --batch-check`, and answers the
set of tokens that resolve to exactly one commit.

    from claude_ops.commits import known
    known("/path/to/repo", ["38dde7fd", "deadbeef12", "a1b2"])
    # {'38dde7fd'}

Only hexadecimal tokens of `MIN_LEN` to 40 characters are asked about, so a branch name, `HEAD` or a
word is never resolved as a reference. A token that names a blob or a tree, that is ambiguous or that
names nothing is not a commit. Any failure of git itself (not installed, slow, not a repository)
answers the empty set, so a caller that refuses unless a token is known keeps refusing. git runs with
`env`, or with the caller's environment minus every GIT_ variable, so a GIT_DIR or GIT_WORK_TREE the
caller happens to carry cannot point the question at another repository.
"""
from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Iterable

#: the shortest prefix asked about, which is git's own shortest abbreviation
MIN_LEN = 4
#: how long the one git process may take, in seconds
TIMEOUT_S = 10.0
_HEX = re.compile(r"[0-9a-f]{%d,40}" % MIN_LEN)


def clean_env() -> dict[str, str]:
    """The caller's environment without any GIT_ variable."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def known(repo: str | os.PathLike, tokens: Iterable[str], *, env: dict | None = None,
          run: Callable = subprocess.run, timeout: float = TIMEOUT_S) -> set[str]:
    """The tokens of `tokens` that git resolves to one commit of `repo`, in lower case. Tokens that are
    not 4 to 40 hexadecimal characters are never asked about. One git process answers for all of them."""
    asked = list(dict.fromkeys(t.lower() for t in tokens if t and _HEX.fullmatch(t.lower())))
    if not asked:
        return set()
    try:
        done = run(["git", "-C", os.fspath(repo), "cat-file", "--batch-check"],
                   input="".join(f"{t}^{{commit}}\n" for t in asked), capture_output=True, text=True,
                   env=clean_env() if env is None else env, timeout=timeout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()
    if done.returncode != 0:
        return set()
    lines = (done.stdout or "").splitlines()
    if len(lines) != len(asked):
        return set()
    return {t for t, line in zip(asked, lines) if line.split(" ")[1:2] == ["commit"]}


def is_commit(repo: str | os.PathLike, token: str, **kw) -> bool:
    """Whether `token` names one commit of `repo` (`known` for one token)."""
    return token.lower() in known(repo, [token], **kw)
