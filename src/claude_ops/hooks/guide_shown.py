"""Whether a session was shown a whole guide, read from its conversation file. Nothing is written here.

A guide is a file that a session must have read before a certain kind of act. `look` counts how many lines of each
guide the session was shown since the last compaction, on the branch of the conversation that goes on:

    got = look(payload, {"charts": Path("/path/to/charts.md")})
    got.guides["charts"].state      # whole, part, none or unknown

`payload` is what a PreToolUse hook gets. The guide is read from the disk now, so a guide that changed since it was
read is not whole. Lines are compared with runs of white space as one blank and without the number that a file reader
puts in front. Blank lines do not count, and every other line has to be there. Only the header of a file
named SKILL.md, from a first line `---` to the next one, is not needed, because Claude Code leaves it out when it opens
the skill.

These count as shown: the result of a tool call (an error and a refusal too), the text of an opened skill, and what an
attachment puts in front of the session, which is a skill put back after a compaction, a file, or the added context of
a hook. This proves that the text stands in the conversation file, not that the model still has it, because Claude Code
can leave out or shorten old results without a line in the file that this module knows. What the session wrote into the
guide itself with Write or Edit counts when the call did not fail. The field `toolUseResult` of a line never counts,
because it can hold a whole text of which the session saw only the beginning. When one message held several calls, some
of its calls and results can stand beside the branch, with the text of a skill or the context of a hook under them. They
count when the message has a line on the branch, when they were written before the message of the act, and when the
branch does not go on from there with a new prompt, because the conversation then went back past them.

Nothing counts that the session had not seen when it wrote the act. That is the message of the act itself and all that
came after the message began. When the act is not in the file yet, nobody can tell whether the newest message in the
file is the message of the act. A guide whose state depends on that is `unknown`.

With `same`, `last` is the time of the newest earlier act of the same kind that was not refused, within 15 minutes. It
is looked for behind a compaction and on every branch, because such an act was done whatever the session still knows.

The reading ends at the compaction, or before it when every guide is whole and no earlier act can be found any more.
A compaction can keep lines from before it, and it lists them in `preservedMessages.uuids`. The reading then goes on
until each of them is found, and only these count from before the compaction. When the conversation went back to one of
them, the kept lines after that one do not count. A guide that is not whole is `unknown` when the list is missing, when
a line of it is not found, or when the conversation goes on from a line before the compaction that is not in the list.

The session waits while the file is read, so reading also stops after `LIMIT` seconds, or at the time `until` that a
caller with several looks gives. Every guide is then `unknown`, with the reason `slow`, because a guide that was not
found so far can still stand further up. When only the search for an earlier act was cut short, the guides keep their
states and `last_unknown` says why nobody knows whether there was such an act.
"""
from __future__ import annotations

import json
import os
import re
import stat
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple

from . import rule_given

#: how many seconds back an earlier act of the same kind counts
ROW = 900
#: how many seconds the reading may take. It is asked between two lines, so one very long line can take longer
LIMIT = 0.3
#: how much of the file is read at once, and how much of a long text is compared before the time is asked again
BLOCK = 2**20
PIECE = 2**18
#: the number that a file reader or a search puts in front of a line
NUMBER = re.compile(r"\s*\d+(?:\t|→|:)")
#: how the result of a call begins that never ran, because a hook or the person refused it or it was not valid.
#: Only the beginning is compared, because the output of a command that ran can hold the same words further down.
#: The second run of blanks stands only behind a mark, since two in a row are tried in every split of a long one
REFUSED = re.compile(r"\s*(?:(?:<tool_use_error>|Error:)\s*)?(?:PreToolUse:\S+ hook error|Hook PreToolUse:\S+ denied|Blocked:"
                     r"|The user doesn['’]t want to|Permission (?:to use|for this)\b.*\bdenied)"
                     r"|\s*<tool_use_error>\s*(?:Cancelled|InputValidationError)\b", re.S)


class Shown(NamedTuple):
    state: str              # whole, part, none or unknown
    shown: int
    needed: int
    reason: str = ""        # why it is unknown


class Look(NamedTuple):
    guides: dict[str, Shown]
    last: float | None = None       # seconds since 1970
    prompt: int | None = None       # the tokens of the newest prompt, when the file says it
    last_unknown: str = ""          # why it is not known whether there was an earlier act


class _Unseen(Exception):
    """The conversation cannot be read, and the text says why. It holds no text of the conversation."""


class _Line(NamedTuple):
    parent: object
    message: str | None     # the id of the session's message that this line is a part of
    hits: set[str]          # the lines of the guides that this line puts in front of the session
    answers: list[str]      # the calls whose results this line holds
    kind: str               # answer, result, prompt, added (an attachment or a text of Claude Code) or other
    place: int              # its place counted from the end of the file, so a line written earlier has a higher one


class _Call(NamedTuple):
    line: str | None
    message: str | None
    at: float
    hits: set[str]          # the lines of the guides that the session wrote itself with this call


class _Result(NamedTuple):
    line: str | None
    error: bool
    refused: bool
    hits: set[str]


def look(payload: dict, guides: dict[str, Path], same: Callable[[str, dict, str], bool] | None = None,
         until: float | None = None) -> Look:
    """What the session was shown of each guide. `same(tool_name, tool_input, cwd)` says whether an earlier call is of
    the same kind as this one. `until` is the time, on the clock of `time.monotonic`, when the look has to end."""
    wanted: dict[str, list[str]] = {}
    out: dict[str, Shown] = {}
    for name, path in guides.items():
        try:
            lines = Path(path).read_text(encoding="utf-8-sig").split("\n")
            if Path(path).name == "SKILL.md":
                lines = _without_header(lines)
            wanted[name] = [words for words in map(_plain, lines) if words]
        except (OSError, ValueError) as e:
            out[name] = Shown("unknown", 0, 0, f"the guide cannot be read ({type(e).__name__})")
            continue
        if not wanted[name]:
            del wanted[name]
            out[name] = Shown("unknown", 0, 0, "the guide is empty")
    talk = _Talk(payload, {words for lines in wanted.values() for words in lines},
                 {os.path.realpath(guides[name]) for name in wanted}, same,
                 time.monotonic() + LIMIT if until is None else until)
    try:
        talk.read()
        sure, perhaps, complete = talk.seen()
    except _Unseen as e:
        out |= {name: Shown("unknown", 0, len(lines), str(e)) for name, lines in wanted.items()}
        return talk.answer({name: out[name] for name in guides})
    for name, lines in wanted.items():
        got = _judged(lines, sure)
        if got.state != "whole" and talk.missing:
            got = got._replace(state="unknown", reason=talk.missing)
        elif got.state != "whole" and not complete:
            got = got._replace(state="unknown", reason="a line that the conversation goes back to is not in the file")
        elif got.state != _judged(lines, perhaps).state:
            got = got._replace(state="unknown", reason="the call is not in the file yet, so its message is not known")
        out[name] = got
    return talk.answer({name: out[name] for name in guides})


def _judged(lines: list[str], seen: set[str]) -> Shown:
    shown = sum(words in seen for words in lines)
    return Shown("whole" if shown == len(lines) else "part" if shown else "none", shown, len(lines))


class _Talk:
    """The end of one conversation file, back to its last compaction."""

    def __init__(self, payload: dict, wanted: set[str], paths: set[str], same: Callable | None, until: float):
        self.path = rule_given._conversation(payload)
        # a helper's own file marks every line as a side chain, and in the main file such a line belongs to a helper
        self.helper = bool(payload.get("agent_id"))
        self.act = str(payload.get("tool_use_id") or "")
        self.wanted = wanted
        self.paths = paths
        self.same = same
        self.since = time.time() - ROW
        self.until = until
        self.lines: dict[str, _Line] = {}
        self.begins: dict[str, int] = {}   # the place of the first line of each message of the session
        self.showing: list[str] = []       # those of them that show a line of a guide by themselves
        self.calls: dict[str, _Call] = {}
        self.results: dict[str, _Result] = {}
        self.earlier: list[tuple[float, str | None]] = []     # the acts of the same kind, the newest first
        self.newest: str | None = None
        self.start: str | None = None      # the compaction that the conversation goes on from
        self.kept: set[str] = set()        # the lines from before that compaction that it kept
        self.front: set[str] = set()       # the lines of the guides that stand in attachments and skills among them
        self.missing = ""                  # why it is not known what the kept lines show
        self.comparing = True              # False for lines that show the session nothing any more
        self.cut = ""                      # why that search ended too soon
        self.prompt: int | None = None
        self.found: set[str] = set()       # the lines of the guides on any branch, a quick first question
        self.ask_at = 0                    # how many lines are kept when `_settled` walks the branch again

    def read(self) -> None:
        if self.path is None:
            raise _Unseen("the call names no conversation file")
        try:
            # without waiting, since opening a pipe would wait for a writer
            fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
        except (OSError, ValueError) as e:
            raise _Unseen(f"the conversation file cannot be opened ({type(e).__name__})") from None
        try:
            about = os.fstat(fd)
            if not stat.S_ISREG(about.st_mode):
                raise _Unseen("the conversation is no plain file")
            if not about.st_size:
                raise _Unseen("the conversation file is empty")
            # the size is taken once, so what is written meanwhile is not read
            self._back(_backwards(fd, about.st_size, self.until))
        except OSError as e:
            raise _Unseen(f"the conversation file cannot be read ({type(e).__name__})") from None
        finally:
            os.close(fd)

    def _back(self, raws: Iterator[bytes]) -> None:
        last = next(raws)
        if last.strip():
            # the file ends in the middle of a line that is being written, or only its line end is missing
            try:
                rec = json.loads(last)
            except (ValueError, RecursionError):
                rec = None
            if isinstance(rec, dict) and self._take(rec):
                return self._before(raws)
        for raw in raws:
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except (ValueError, RecursionError):
                rec = None
            if not isinstance(rec, dict):
                raise _Unseen("a line of the conversation file cannot be read")
            if self._take(rec) or self._settled():
                return self._before(raws)

    def _before(self, raws: Iterator[bytes]) -> None:
        """Behind the compaction, or once every guide is whole, only an earlier act is of interest, and only while the
        lines are young enough. The lines that the compaction kept are read first."""
        if self.kept and not self._whole() and not self._keep(raws):
            return
        if self.same is None or self.last() is not None:
            return
        self.prompt = self.prompt or 0      # one from before a compaction says nothing about the size now
        self.comparing = False
        try:
            self._search(raws)
        except (_Unseen, OSError) as e:
            self.cut = str(e) if isinstance(e, _Unseen) else "the conversation file cannot be read"

    def _keep(self, raws: Iterator[bytes]) -> bool:
        """Read back to the last line that the compaction kept, or until every guide is whole. False when the time was
        over or the file could not be read any further."""
        self.prompt = self.prompt or 0      # as in `_before`
        open_ = set(self.kept)
        try:
            for raw in raws:
                try:
                    rec = json.loads(raw)
                except (ValueError, RecursionError):
                    continue                # when it was a kept line, its id is not found
                if not isinstance(rec, dict):
                    continue
                uuid = rec.get("uuid")
                uuid = uuid if isinstance(uuid, str) else None
                listed = uuid in open_
                if self._aside(rec) and not listed:
                    continue
                # the other lines are read too, for the result of a kept call and for an earlier act
                self.comparing = listed
                self.front |= self._blocks(rec, uuid, None)
                if listed:
                    open_.discard(uuid)
                    if not open_ or self._whole():
                        return True
        except (_Unseen, OSError) as e:
            self.missing = str(e) if isinstance(e, _Unseen) else "the conversation file cannot be read"
            self.cut = self.missing if self.same else ""
            return False
        self.missing = "a line that a compaction kept is not in the file"
        return True

    def _whole(self) -> bool:
        """Whether every guide is whole, once the branch is known to its start."""
        if len(self.found) < len(self.wanted):
            return False
        branch, first, _ = self._cut()
        return self._on(branch, first) >= self.wanted

    def _search(self, raws: Iterator[bytes]) -> None:
        for raw in raws:
            try:
                rec = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if not isinstance(rec, dict) or self._aside(rec):
                continue
            if 0 < rule_given._when(rec) < self.since:
                return
            self._blocks(rec, None, None)
            if self.last() is not None:
                return

    def _settled(self) -> bool:
        """Whether every guide is whole already, whatever stands further up. Lines further up only add to what was shown,
        except that one of them can belong to the message of the act, and then what came after it does not count. So this
        is only sure once the branch has reached the message before that one."""
        if len(self.found) < len(self.wanted) or len(self.lines) < self.ask_at:
            return False
        branch, first, _ = self._cut()
        if any(self.lines[uuid].message for uuid in branch[first:]) and self._on(branch, first) >= self.wanted:
            return True
        # the walk takes longer with every line, so it waits until a quarter more lines are there
        self.ask_at = len(self.lines) * 5 // 4 + 1
        return False

    def _aside(self, rec: dict) -> bool:
        return rec.get("isSidechain") is True and not self.helper

    def _take(self, rec: dict) -> bool:
        """Keep what this line says. True when it is the compaction that the conversation goes on from."""
        if self._aside(rec):
            return False
        uuid = rec.get("uuid")
        uuid = uuid if isinstance(uuid, str) else None
        if rec.get("subtype") == "compact_boundary":
            kept = _kept(rec.get("compactMetadata"))
            _, end = self._branch()
            reached = uuid is None or end is None or end == uuid
            if kept is None:
                self.missing = "a compaction kept messages and does not say which"
            elif reached:
                self.kept = set(kept)
            elif end in kept:
                # the conversation went back to a kept line, and the list has the oldest line first
                self.kept = set(kept[:kept.index(end) + 1])
            elif _keeps(rec.get("compactMetadata")):
                # whether this was a way back to before the compaction, or a link that is not known here, cannot be told
                self.missing = "the conversation goes on from a line that a compaction does not list"
            else:
                # a compaction on a branch that was left took nothing away from the branch that goes on
                return False
            self.start = end
            return True
        message = rec.get("message")
        said = message.get("id") if rec.get("type") == "assistant" and isinstance(message, dict) else None
        said = said if isinstance(said, str) and said else None
        hits = self._blocks(rec, uuid, said)
        if uuid and uuid not in self.lines:
            answers = _answers(rec)
            self.lines[uuid] = _Line(rec.get("parentUuid"), said, hits, answers, _kind(rec, answers), len(self.lines))
            if said:
                self.begins[said] = self.lines[uuid].place      # the file is read backwards, so the first line comes last
            if hits:
                self.showing.append(uuid)
            self.newest = self.newest or uuid
        return False

    def _blocks(self, rec: dict, uuid: str | None, said: str | None) -> set[str]:
        """Keep the calls and the results in this line, and return the lines of the guides that it shows by itself."""
        kind = rec.get("type")
        if kind == "attachment":
            return self._hits(_attached(rec.get("attachment")))
        message = rec.get("message")
        if kind not in ("user", "assistant") or not isinstance(message, dict):
            return set()
        content = message.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if kind == "user":
            for b in blocks:
                if b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str):
                    self._result(b, uuid)
            if rec.get("isMeta") is True:
                texts = [content] if isinstance(content, str) else [b.get("text") for b in blocks]
                return self._hits([t for t in texts if isinstance(t, str) and t.startswith(rule_given._SKILL)])
            return set()
        if self.prompt is None:
            self.prompt = _prompt(message.get("usage"))
        for b in blocks:
            if b.get("type") == "tool_use" and isinstance(b.get("id"), str) and b["id"] not in self.calls:
                self._call(b, rec, uuid, said or message.get("id"))
        return set()

    def _result(self, block: dict, uuid: str | None) -> None:
        call = block["tool_use_id"]
        if call in self.results:
            return
        text = rule_given._joined(block.get("content")) or ""
        error = block.get("is_error") is True
        self.results[call] = _Result(uuid, error, error and bool(REFUSED.match(text)), self._hits([text]))

    def _call(self, block: dict, rec: dict, uuid: str | None, said: str | None) -> None:
        given = block.get("input")
        given = given if isinstance(given, dict) else {}
        name = str(block.get("name") or "")
        cwd = rec.get("cwd") if isinstance(rec.get("cwd"), str) else ""
        at = rule_given._when(rec)
        self.calls[block["id"]] = _Call(uuid, said, at, self._hits(self._own(name, given, cwd)))
        # the file is read backwards, so the result of a call is known before the call. A call without one has not run
        # as far as the file says
        result = self.results.get(block["id"])
        if (self.same and block["id"] != self.act and result and not result.refused and at >= self.since
                and self.same(name, given, cwd)):
            self.earlier.append((at, said))

    def _own(self, name: str, given: dict, cwd: str) -> list[str]:
        """What this call writes into one of the guides."""
        path = given.get("file_path")
        if name not in ("Write", "Edit", "MultiEdit") or not isinstance(path, str):
            return []
        try:
            if os.path.realpath(os.path.join(cwd, os.path.expanduser(path))) not in self.paths:
                return []
        except ValueError:
            return []
        edits = given.get("edits")
        texts = [given.get("content" if name == "Write" else "new_string")]
        texts += [e.get("new_string") for e in edits if isinstance(e, dict)] if isinstance(edits, list) else []
        return [t for t in texts if isinstance(t, str)]

    def _hits(self, texts: list[str]) -> set[str]:
        """The lines of the guides that stand in these texts."""
        found: set[str] = set()
        for lines in (piece.split("\n") for text in texts if self.comparing for piece in _pieces(text, self.until)):
            # both steps run over whole lists, because a conversation can hold millions of lines
            found |= self.wanted.intersection(map(" ".join, map(str.split, lines)))
            bare = [m.string[m.end():] for m in map(NUMBER.match, lines) if m]
            found |= self.wanted.intersection(map(_plain, bare))
        self.found |= found
        return found

    def last(self) -> float | None:
        """The time of the newest earlier act, leaving out the calls of the same message as this one."""
        if not self.earlier:
            return None
        mine = self._mine()
        return next((at for at, message in self.earlier if mine is None or message != mine), None)

    def answer(self, guides: dict[str, Shown]) -> Look:
        last = self.last()
        why = self.cut
        if last is None and not why and self.earlier and self.act not in self.calls:
            why = "the call is not in the file yet, so its message is not known"
        return Look(guides, last, self.prompt or None, why if last is None else "")

    def _mine(self) -> str | None:
        """The message of the act. When the act is not in the file, the newest message is taken for it."""
        act = self.calls.get(self.act)
        if act:
            return act.message
        return next((self.lines[uuid].message for uuid in self._branch()[0] if self.lines[uuid].message), None)

    def _branch(self) -> tuple[list[str], object]:
        """The lines of the branch that goes on, the newest first, and the line before them that was not reached, or
        None when the branch begins here."""
        act = self.calls.get(self.act)
        at: object = act.line if act and act.line else self.newest
        out: list[str] = []
        passed: set[str] = set()
        while isinstance(at, str) and at in self.lines:
            if at in passed:
                return out, None        # parents that form a circle end the walk
            passed.add(at)
            out.append(at)
            at = self.lines[at].parent
        return out, at if isinstance(at, str) else None

    def _cut(self) -> tuple[list[str], int, object]:
        """The branch, the place in it where the lines before the act's message begin, and the line that was not
        reached. Everything after the first line of that message came too late to be read before the act was written."""
        branch, end = self._branch()
        messages = [self.lines[uuid].message for uuid in branch]
        mine = self._mine()
        return branch, max((n + 1 for n, m in enumerate(messages) if mine and m == mine), default=0), end

    def seen(self) -> tuple[set[str], set[str], bool]:
        """The lines of the guides the session had surely seen when it wrote the act, those it had seen when the
        newest message in the file is not the message of the act, and whether the branch was followed to its start."""
        branch, first, end = self._cut()
        sure = self._on(branch, first)
        return sure, sure if self.act in self.calls else self._on(branch, 0), end is None or end == self.start

    def _on(self, branch: list[str], first: int) -> set[str]:
        """What the lines of the branch from `first` on show, with what stands beside them and was seen too."""
        on = set(branch[first:])
        side = _Side(self, branch, first, on)
        found = set(self.front)
        for uuid in on:
            found |= self.lines[uuid].hits
        for call, result in self.results.items():
            made = self.calls.get(call)
            counts = made is not None and side.counts(made, result)
            # a compaction can keep the line of a result without the line of its call
            if counts or result.line in self.kept:
                found |= result.hits
            if made and not result.error and (counts or made.line in self.kept):
                found |= made.hits
        for uuid in self.showing:
            if uuid not in on and side.shows(uuid):
                found |= self.lines[uuid].hits
        return found


class _Side:
    """What stands beside the branch. One message can hold several calls, and the branch goes on from only one of their
    results, so the other results, and sometimes their calls, hang beside it."""

    def __init__(self, talk: _Talk, branch: list[str], first: int, on: set[str]):
        self.talk = talk
        self.lines = talk.lines
        self.on = on
        self.messages = {self.lines[uuid].message for uuid in on} - {None}
        # a line can be hung on an old one at any time, so only its place in the file says that it came before the act
        act = talk.calls.get(talk.act)
        self.begin = -1
        if first:
            self.begin = talk.begins[self.lines[branch[first - 1]].message]
        elif act and act.line in self.lines:
            self.begin = self.lines[act.line].place
        # the lines after which a prompt is the next that the session or the person said, so what hangs beside was left
        self.left: set[str] = set()
        prompt = False
        for uuid in branch:
            if prompt:
                self.left.add(uuid)
            if self.lines[uuid].kind in ("answer", "result", "prompt"):
                prompt = self.lines[uuid].kind == "prompt"
        self.above: dict[str, str | None] = {}
        self.leaves: dict[str, str | None] = {}

    def counts(self, call: _Call, result: _Result) -> bool:
        """Whether the session saw the result of this call."""
        return result.line in self.on and call.line in self.on or (
            self._belongs(call, result.line) and self._went_on(result.line, call))

    def shows(self, uuid: str) -> bool:
        """Whether the session saw this line, which hangs under a result with only added lines between them."""
        if self.lines[uuid].place <= self.begin:
            return False
        above = self._up(uuid, self.above, lambda at: self.lines[at].kind == "result",
                         lambda at: self.lines[at].kind == "added")
        made = [self.talk.calls[c] for c in self.lines[above].answers if c in self.talk.calls] if above else []
        return any(self._belongs(call, above) and self._went_on(uuid, call) for call in made)

    def _belongs(self, call: _Call, result: str | None) -> bool:
        """Whether the call stands on the branch, or beside it in a message that has a line there."""
        if call.line in self.on:
            return True
        # only lines after the compaction are in `lines`, and before it only the kept ones count
        return (call.message in self.messages and call.line in self.lines and result in self.lines
                and self.lines[result].place > self.begin)

    def _went_on(self, uuid: str | None, call: _Call) -> bool:
        """Whether the branch went on, and not back to a prompt, from the line where the way to this line leaves it."""
        leave = self._up(uuid, self.leaves, self.on.__contains__, lambda at: self.lines[at].kind != "prompt")
        if leave is None and call.line in self.on:
            leave = call.line
        return leave is not None and leave not in self.left

    def _up(self, uuid: str | None, known: dict[str, str | None], there: Callable[[str], bool],
            over: Callable[[str], bool]) -> str | None:
        """The nearest line, this one or one above it, for which `there` holds, going only over lines for which `over`
        holds. `known` keeps the answer for each line on the way, so that a long row of lines is walked once."""
        way: list[str] = []
        at: object = uuid
        got = None
        while isinstance(at, str) and at in self.lines:
            if at in known:
                got = known[at]
                break
            known[at] = None                # parents that form a circle end the walk here
            way.append(at)
            if there(at):
                got = at
                break
            if not over(at):
                break
            at = self.lines[at].parent
        known.update(dict.fromkeys(way, got))
        return got


def _answers(rec: dict) -> list[str]:
    """The ids of the calls whose results stand in this line."""
    message = rec.get("message")
    content = message.get("content") if rec.get("type") == "user" and isinstance(message, dict) else None
    return [b["tool_use_id"] for b in content if isinstance(b, dict) and b.get("type") == "tool_result"
            and isinstance(b.get("tool_use_id"), str)] if isinstance(content, list) else []


def _kind(rec: dict, answers: list[str]) -> str:
    kind = rec.get("type")
    if kind == "assistant":
        return "answer"
    if answers:
        return "result"
    if kind == "attachment" or kind == "user" and rec.get("isMeta") is True:
        return "added"
    return "prompt" if kind == "user" else "other"


def _plain(line: str) -> str:
    return " ".join(line.split())


def _without_header(lines: list[str]) -> list[str]:
    """The lines of a guide after the header of a skill, or all of them when there is no header that ends."""
    marks = [n for n, line in enumerate(lines) if line.rstrip() == "---"]
    return lines[marks[1] + 1:] if len(marks) > 1 and marks[0] == 0 else lines


def _keeps(about: object) -> bool:
    return isinstance(about, dict) and ("preservedSegment" in about or "preservedMessages" in about)


def _kept(about: object) -> list[str] | None:
    """The ids of the lines that a compaction kept, or None when it kept some and does not say which. `allUuids` beside
    the list names lines that are not in the file, so it is not used."""
    if not _keeps(about):
        return []
    messages = about.get("preservedMessages")
    uuids = messages.get("uuids") if isinstance(messages, dict) else None
    return uuids if isinstance(uuids, list) and all(isinstance(u, str) for u in uuids) else None


def _in_time(until: float) -> None:
    if time.monotonic() > until:
        raise _Unseen("slow")


def _backwards(fd: int, size: int, until: float) -> Iterator[bytes]:
    """The lines from the last to the first. The first one given is what stands after the last line end. It raises when
    the time `until` is over. The file is read and not mapped, because a mapped file that becomes shorter meanwhile ends
    the whole process, and with it every other check that runs there."""
    rest: list[bytes] = []          # the pieces of a line whose beginning is not reached, the last piece first
    at = size
    while at:
        _in_time(until)
        length = min(BLOCK, at)
        at -= length
        block = os.pread(fd, length, at)
        if len(block) != length:
            raise _Unseen("the conversation file became shorter while it was read")
        first, *lines = block.split(b"\n")
        if lines:
            rest.append(lines.pop())
            yield b"".join(reversed(rest))
            rest = []
            for raw in reversed(lines):
                _in_time(until)
                yield raw
        rest.append(first)
    _in_time(until)
    yield b"".join(reversed(rest))


def _pieces(text: str, until: float) -> Iterator[str]:
    """The text in pieces of whole lines, asking before each one whether there is time left."""
    at = 0
    while at < len(text):
        _in_time(until)
        end = text.find("\n", at + PIECE)
        end = len(text) if end < 0 else end
        # a byte order mark is no part of the words of a line
        yield text[at:end].replace("\ufeff", "")
        at = end + 1


def _attached(attachment: object) -> list[str]:
    """The texts that an attachment puts in front of the session."""
    if not isinstance(attachment, dict):
        return []
    kind, content = attachment.get("type"), attachment.get("content")
    if kind == "invoked_skills":
        skills = attachment.get("skills")
        found = [s.get("content") for s in skills if isinstance(s, dict)] if isinstance(skills, list) else []
    elif kind == "hook_additional_context":
        found = [rule_given._joined(content)]
    elif kind == "nested_memory":
        found = [content.get("content") if isinstance(content, dict) else content]
    elif kind == "file":
        file = content.get("file") if isinstance(content, dict) else None
        found = [file.get("content") if isinstance(file, dict) else None]
    else:
        found = []
    return [t for t in found if isinstance(t, str)]


def _prompt(usage: object) -> int | None:
    if not isinstance(usage, dict):
        return None
    sizes = [usage.get(k) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
    # an answer that no model gave has only zeros
    return sum(n for n in sizes if type(n) is int) or None
