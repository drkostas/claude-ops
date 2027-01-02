![claude-ops](docs/images/banner.png)

# claude-ops

claude-ops is a set of small tools for people who run many Claude Code chats on one Mac at the same time, in different project folders. It finds any chat from any folder, sends a message into a chat that is already running, starts chats inside tmux so they can be reached by name, wakes a chat from a scheduled job when something new happens, and adds a few hooks and skills that came out of daily use.

Everything here started as scripts I wrote for my own machine. I made them general and tested before publishing them.

## Install

```bash
pip install claude-ops
```

It needs Python 3.9 or newer and nothing else from PyPI. Sending into iTerm2 uses AppleScript, so that part works only on macOS. The tmux parts work wherever tmux does.

## Find any chat

Claude Code stores every chat under `~/.claude/projects`, and `claude --resume` only sees the chats of the folder you are in.

```bash
claude-ops sessions                 # all chats from every folder, newest first
claude-ops sessions login           # filter by title, first message, folder or branch
claude-ops search "pg_restore"      # search the full text of every chat (uses ripgrep if it can find it)
```

Each result prints the line that resumes it (`cd <folder> && claude --resume <id>`). The index is cached in `~/.cache/claude-ops/sessions.json` and only changed files are read again, so a later run over twenty thousand chats takes a second or two. The time shown is the last message in the chat, not the file's modification time, because backup and restore tools give every file a new time. A chat is marked "maybe running" when it was active in the last 15 minutes and a `claude` process is running in its folder. Those are two separate facts, so it says "maybe".

## Read what was asked, with what came around it

A transcript holds much more than the person's messages, and a message typed while Claude was still working is often not a "user" record at all (it is queued, and may arrive as an attachment or never as a user record). `claude-ops messages` reads every shape, keeps only what the person typed or pasted, and shows the conversation around any of it.

```bash
claude-ops messages --since 7d                         # everything typed in the last week, oldest first
claude-ops messages --since 2026-01-05 --until 2026-01-07 --chat "docs-*" --folder ~/code/app
claude-ops messages --since 3d --grep backup --json    # one entry per message, with its id
claude-ops messages --around <session>:@<byte> --before 6 --after 10 --tools   # an id from the list above
```

Text written by Claude Code, hooks, skills, task notifications, schedules and other sessions is left out, and so is text a program typed into the terminal (a message that opens with a bracketed tag such as `[watcher]`). Slash commands come with `--commands`. Each message has an id, `<session>:<line>`, and `--around` takes it. In Python, `messages.person_messages(transcripts, since=..., until=..., grep=...)` and `messages.around(path, line, before=..., after=...)` do the same. A server should not run such a search in one of its threads, because Python runs one thread at a time and every other request would wait for it. `apart.call("claude_ops.messages:search", {"transcripts": [...], "grep": "backup"}, limit_s=60)` runs it in a process of its own. `messages.last_said(path, before=...)` is the last thing the assistant wrote, read from the end of the transcript, which is what a short reply such as "work on it" answers.

A message one session sends to another can be refused, held or dropped by the receiver, and then only the sender's transcript says so, in a notice that starts with `[Cross-session delivery notice]`. `transcript.delivery_notices(path, offset)` returns those notices with what happened to each message, and the offset to read from next time.

## Find the tracebacks a service logged

A service that logs to a file collects Python tracebacks nobody reads. `claude-ops tracebacks` groups them by exception type and the deepest frame (in your own code when `--prefer` names it), and reads only what came after a byte offset, so a scheduled pass sees each one once.

```bash
claude-ops tracebacks ~/Library/Logs/app.err.log                     # every traceback, grouped and counted
claude-ops tracebacks app.log --prefer "*/myapp/*" --ignore BrokenPipeError --json
claude-ops tracebacks app.log --offset 81920                         # only what came after that byte
```

In Python, `tracebacks.read_new(path, offset)` returns the tracebacks after `offset`, the offset to start from next time and how many bytes it skipped (a backlog over 8 MB is skipped from its start). A traceback still being written at the end of the file waits for the next pass, a log that shrank is read from the start, a chain ("During handling of the above exception") is one traceback named by its last exception, and two threads writing at once keep what was complete. `tracebacks.group(traces, prefer)` folds them by signature, such as `KeyError at handlers.py:render`.

## Wait until an https page answers

A job that waits until a page exists (a package's listing, a release page, a badge) can ask once on each pass instead of someone checking every day by hand. `url_check.ok(url)` makes one GET and passes only on a 200. Its 10 second timeout is a total for the whole answer, redirects included, so a server that sends one byte at a time cannot hold the caller.

```python
from claude_ops import url_check
url_check.ok("https://example.org/")          # (True, "200 from example.org")
url_check.problem("http://example.org/")      # "takes only https addresses, ..."
```

Only https addresses are taken, and redirects are followed only to https, five at most. An address with a user name or password in it, or with no host, is refused by `problem` before anything is sent, and `ok` raises `NotHttps` for it. The request sends no cookies and no credentials. Any other answer is `(False, why)`, with the status or the error named ("404 from example.org", "timed out after 10 s").


## Check a token without holding it

After a new access token is made, the question is whether the new one works and the old one no longer does. `bearer_check.status(url, value, header=None)` asks one https address once with the value in an Authorization header and returns the status and, when one is named, that one response header. The value is in no field of the answer, a redirect is returned as a status and never followed, and a value that could carry a second header is refused.

```python
from claude_ops import bearer_check
a = bearer_check.status("https://api.github.com/user", token, header="X-OAuth-Scopes")
a.status    # 200, 401 or None when nothing answered
a.header    # "repo, read:org" or None
```

## What a deploy brought

`claude-ops changelog <old> <new>` lists the pull requests merged between two commits, oldest first, so a deploy can say what arrived instead of two hashes. It reads the first-parent history, so the commits inside each pull request are left out.

```bash
claude-ops changelog 4f1c2e0 origin/main                  # "#12 Retry on a timeout", one per line
claude-ops changelog v1.2.0 HEAD --repo ~/src/app --json
```

A merge commit is named by its pull request's title (the first line of the merge commit's body), a squash merge by its subject without the `(#12)`, and a commit pushed straight to the branch by its subject, with no number. In Python, `changelog.merged(old, new, repo)` returns the changes and raises ValueError when git cannot read the range.

## One changelog file for each change

When every pull request writes its line at the top of CHANGELOG.md, of two open ones the second to merge always conflicts. `claude-ops changelog-files` keeps a repository to one small file for each change in `changelog.d`, which [towncrier](https://towncrier.readthedocs.io) gathers into CHANGELOG.md when a version is released.

```bash
claude-ops changelog-files --setup          # writes changelog.d's own files and prints the settings to paste
claude-ops changelog-files origin/main      # in a pull request's checks: exits 1 and says what is missing
claude-ops changelog-files --tag            # before a version is published: exits 1 while a file still waits
```

A pull request that changes `src/` (or each `--code PATH`) adds a file such as `changelog.d/+retry-on-timeout.change.md`. A new line written in CHANGELOG.md itself is refused, and an older one may be corrected. A pull request that changes the version is the release, so it is refused while a file is still in `changelog.d`. The check needs git and the history (`fetch-depth: 0` in GitHub Actions).

## Send a message into a running chat

```bash
claude-ops inject --list                                  # reachable iTerm2 sessions, and which run Claude Code
claude-ops inject --target my-chat --text "please run the tests again"
claude-ops inject --target 0A1B2C3D-1111-2222-3333-444455556666 --file prompt.txt
claude-ops inject --transport tmux --target claude-build --text "..."
```

A target is an iTerm2 session id, part of a tab name, or a tmux session name. Claude Code rewrites tab names, so a job that runs for a long time should keep the session id. Text with several lines is sent as one bracketed paste, so it arrives as one message instead of one message per line.

Before it sends, claude-ops checks that the target is running Claude Code. Text sent into a plain shell would run as a command, so when the check is not sure it refuses (exit code 4). Exit code 3 means the chat is not open.

Every send is written to `~/.local/state/claude-ops/inject.jsonl` before it happens, and its result after, with the same id on both lines. An attempt with no result line means the sender stopped in between. The log keeps the length and a SHA-256 hash of the text, not the text, unless you pass `--keep-text`.

## Open a pull request, or print the one already open

```bash
claude-ops open-pr --title "What it changes"                      # the branch checked out here
claude-ops open-pr --repo owner/name --base main --head my-branch --title "..." --body-file notes.md
```

GitHub limits how fast an account may CREATE things, and that limit is separate from the hourly
allowance its rate reading reports. A refusal says the rate limit is already exceeded while the
reading in the same second says thousands of calls remain, so the message and the reading contradict
each other, and somebody reading the allowance waits for a reset that is not the one holding them.
This command reads the refusal itself, waits as long as GitHub's own `Retry-After` asks for when it
sends one, and names the limit that refused.

It looks for an open pull request on the branch first, so running it again after an unclear failure
prints the one that exists instead of opening a second. That look uses the REST path, because the
GraphQL path answers an empty result under the same limit and an empty answer reads as "there is no
such pull request".
Exit codes: 0 opened or already open, 2 something needed was missing, 3 GitHub refused for a reason
that is not a limit, 4 the limit refused every try, 5 the branch is not on the remote yet.

## Merge a pull request only when it is green

```bash
claude-ops merge 123                                   # the repository of the current folder
claude-ops merge 123 --repo owner/name --method squash # waits up to 30 minutes for running checks (--timeout 45m, 2h)
claude-ops merge 123 --repo owner/name --method auto --dependency-bump minor   # a bot's update only
```

It waits for every check on the pull request's current head, refuses if any did not pass or if
there are none, and merges that exact head (`--match-head-commit`), so a push in between is refused.
It merges only the head the pull request had when the command started: a push while it waits ends it
with nothing merged (`--follow-head` merges whatever head is green at the end instead). In a cascade,
the merge commit of the command's own `update-branch` counts as the same head.
Exit codes: 0 merged, 2 still running or no checks, 3 a check failed, 4 the merge was refused or
GitHub could not be read, 5 not open, 6 not the dependency update asked for, 8 the head moved while
it waited, 9 it conflicts with its base, 11 its head is not approved.

On a machine whose `merge-gate` settings hold an `approval` list (see the `merge-gate` hook below), it runs that list's
command itself right before it merges, for the exact head, so a merge inside a script is asked as well. It finds the
settings at `~/.config/claude-ops/merge-gate.json` and at the path in `CLAUDE_OPS_MERGE_GATE_CONFIG`. If you keep the file
elsewhere and give the hook `--config`, link the default path to it. Without a settings file nothing is asked. A file that
is there and cannot be read refuses the merge, and so does a command that fails or does not answer.

The list names repositories as GitHub names them now. After you rename or move a repository, change its name in the list
too. A merge is compared by the present name and by the name you gave, so an old name in the list stops matching.

It also reads whether GitHub can merge the pull request at all. A conflict with the base ends the wait after two
looks and names the base, because no waiting changes that. Where a rule asks for up-to-date branches, a pull request
that is only behind is brought up to date with `gh pr update-branch`, and the wait goes on for the checks of the commit
that made. The last line then names both commits, the one it was asked for and the one it merged. In Python that is
`merge_when_green(..., update_behind=True)`, off by default because it writes to the pull request's branch.

Checks say what was true of the base they ran on, so two changes that are green alone can break the base together. When
the checks began more than two hours ago and the base has gained commits since, the pull request is brought up to date
once and merged on new checks. `--refresh-checks-after 90m` sets another age, and in Python it is `refresh_after_s`, off
by default. When the base moves again meanwhile, it merges and the last line says so. A time that cannot be read counts
as old. An update that alters the pull request's own change ends with exit 8, because whoever approved it approved
something else.

It reads the pull request and the checks on its head over GitHub's REST API, not through gh's GraphQL
`statusCheckRollup`. The two APIs have separate hourly allowances, and GraphQL's can run out while
REST still has room. A read refused for the rate limit, or one that gets no answer, is tried again at
the next look until the timeout, and never counts as a failed check. The merge itself is still
`gh pr merge`.

A scanning app may end a check run as `neutral` both when it found something and when it could not
finish, and only the run's title tells them apart. `claude-ops rescan 123` closes and reopens the
pull request once when every check that did not pass is a neutral run whose title says it could not
complete (`--title <regex>` for another app's words), waits for the new runs and judges them. A
neutral run with any other title is a finding, and nothing is closed for it. Exit codes: 0 the new
runs passed, 1 nothing to run again, 2 not done at the timeout, 3 a new run did not pass, 4 gh could
not read, close or reopen it, 5 a new run could not complete either, 8 not the `--head` given.

`--method auto` uses the first of merge, squash and rebase the repository allows, so one command
serves repositories with different settings. When the branch refuses that way (a straight history, for
example), it takes the next one. `--dependency-bump patch` or `minor` merges only a
dependency update a program may take on its own: opened by Dependabot or Renovate (another updater
by `--bot LOGIN`, never any bot: a GitHub App with pull-request write is a bot too), changing only
lockfiles and dependency manifests, every bump named in its title or body ("bump X from A to B")
within that level, with a 0.x version's second number counted as major, and the diff read. Every
package entry a manifest or lockfile changes has to be accounted for by the update itself. It is a
package the text names, moving to the named version, or a package that a named one pins to exactly
the version it lands on. `--dependency-follow` accepts two more, a pin followed from entry to entry
and another copy of a named package that moves by no larger a step than the text names. A lockfile
that also moves a dependency asked for by a range, adds or removes a package, points one at another
registry or marks one to run an install script is refused, and the reason names what was not expected. The formats read are npm's, yarn.lock, Python's (pyproject.toml,
requirements, uv.lock, poetry.lock, pdm.lock), Cargo's, go.mod and composer's; for another lockfile
the text is the only check. Anything else, a source or workflow file in the change, a bump that
cannot be read, a larger move, exits 6 with the reason, before any waiting. In Python,
`dependency_bump.review(title, body, files, author, up_to=)` is the same reading, and
`merge.pull_request(number, repo)` reads a pull request with the fields it needs.

A program that merges updates by itself can make three more readings first, and should make the first
two when it uses `follow`. `dependency_bump.commits_refusal` says whether every commit of the pull
request is the updater's own, made by GitHub for the updater, from the list
`merge.pull_request_commits` reads. `dependency_bump.age` says whether the versions the update lands
on have been published for a number of days, by each registry's own record (npm, PyPI, crates.io and
the Go module proxy), and answers unknown when a registry cannot be read. `dependency_bump.fixes`
names the open security alerts the update closes, with their severity, from the list
`merge.security_alerts` reads.

## Wait for a pull request's checks

```bash
claude-ops checks 123 --wait                              # the repository of the current folder
claude-ops checks 123 --repo owner/name --wait --timeout 1h --interval 60
claude-ops checks 123 --repo owner/name                   # read once, the same exit codes
```

`gh pr checks --watch` exits 1 when a check failed, and also when gh could not ask at all. gh reads the
checks through GraphQL, and once that hourly allowance is used up every read is refused within a
second, so a script or a background wait that reads the exit status takes "could not read" for "a
test failed". `claude-ops checks` reads over the REST API, with the same reading and the same
decision `claude-ops merge` uses, and gives each outcome its own exit status.

Exit codes: 0 every check passed, 3 a check did not pass (named, with what the check said about
itself), 4 GitHub could not be read until the timeout, or refused a read that cannot change (no such
pull request, no access), 9 it conflicts with its base and no workflow ran on its head, 2 checks still
running at the timeout (or none reported), 1 wrong arguments. A read refused for the rate limit, a
server error, or no answer at all is tried again at the next interval and is never counted as a
failure. Once a look could be read, any other refusal, such as a 404 for a commit GitHub named a moment
before, ends the wait only when three looks in a row get one.

GitHub starts no pull request workflow while a pull request conflicts with its base. The checks of other
apps, a secret scanner for example, still run and pass, so "every check passed" would be true with no
test run. That is what exit 9 is for. A conflict that came after the workflows ran is not one.

`--timeout` takes `90s`, `40m` or `2h` here, in `merge` and in `rescan`. A bare number means seconds for `checks` and
minutes for the other two, as it always did, and the first line `checks --wait` and `merge` print says how long they
wait.

"Passed" is merge's reading. Every check run and commit status on the head passed (`neutral` does
not), no workflow run on the head is still going, every check the base branch requires has reported
where that list can be read, and with `--wait` the picture still holds `--settle` seconds later (60 by
default), because a workflow run is created a moment after a push. A head that reports no checks yet
is waited on until the timeout. The head is read again on each look, so a push while it waits is
followed, and the last line names the head it judged. Each look costs three REST calls, two more once
the checks pass. The defaults are a 1800 second timeout and a 30 second interval.

In Python, `merge.read_pull_request(number, repo, gh)` returns the pull request in the shape
`gh pr view --json headRefOid,state,statusCheckRollup,mergeCommit,baseRefName` prints, or an
`Unreadable` that says why and whether a later read can succeed. `merge.wait_until_green` is the wait,
and `checks.judge` the command.

## See a pull request's workflow run through to a deploy

```bash
claude-ops ci-run 123456789 --pr 12 --budget 75                         # wait, then merge
claude-ops ci-run 123456789 --pr 12 --repo owner/name --budget 75 --rerun-starved 1 \
    --gate ./room-for-a-suite.sh --serving ./what-is-deployed.sh --deploy-budget 20
claude-ops ci-run 123456789 --pr 12 --budget 75 --no-merge             # wait and judge only
```

It waits for one workflow run of a pull request on a deadline from the clock (the budget plus the
time the run has already taken), never after a count of looks. When the run finishes it reads the
shape of each job. A job that failed with no steps never started, because the runner lost its
worker before the first step, and `--rerun-starved N` allows that many new attempts. A job that
failed with steps failed in its own code and is never run again, and the command names its failed
steps. A run that holds a cancelled job takes the full `gh run rerun`, since `--failed` refuses it,
and a new attempt counts as started only when the run's attempt number goes up, because a re-run
prints nothing when it works. `--gate` is a command that exits 0 when there is room for the job, and
it must pass twice, `--gate-gap` seconds apart (45), before a new attempt is spent.

When every job passed, the pull request is merged as `claude-ops merge` merges it, pinned to the head
the run was on. `--serving` is a command that prints what the service runs (an image tag, a version
endpoint), and the command waits until that output holds the merge commit, as a hexadecimal word of
at least seven characters. Give it only where every merge deploys: a workflow that skips its deploy job
when no deployed file changed never shows the merge commit, so the run ends with 7. Exit codes: 0 done, 2 a deadline passed, 3 a job failed in its own code or
no re-run is allowed, 4 gh refused something or a re-run did not start, 5 the pull request is not
open or the run is not on its head, 7 the service did not show the merge commit in time, 8 the head
moved while it waited.

## Gate a pull request on a local run of its checks

```bash
claude-ops pr-gate 42 --repo owner/app --checkout ~/src/app --cwd backend \
    --python-from .github/workflows/ci.yml --path ~/.venvs/app/bin --env-file ~/.config/app/test.env \
    --require "pg_isready -h localhost" --lock "flock /tmp/suite.lock -c 'echo held; cat'" \
    --lint "ruff check ." --canary "python -m pytest tests/unit/test_small.py -q" \
    --test "python -m pytest tests -q" --budget 90
```

When a repository's CI runner cannot carry its suite, `pr-gate` runs the same commands on this machine and
prints a verdict. It merges and pushes nothing. It tests the pull request's own head commit, fetched into a
detached worktree of its own that must be clean, and it reads the head again at the end, so a head that
moved while it ran is said (exit 8). A pull request from a fork is refused before anything is fetched
(exit 6), because the gate runs that pull request's code on this machine and anyone can open one on a
public repository. Read the change first, then pass `--allow-fork`.

`--python-from` reads the Python version the workflow names (PYTHON_VERSION, else setup-python's
python-version), and `python3` in the commands' own environment must say that version, or nothing runs.
`--lock` is a command that takes a lock, prints `held` and keeps it until its standard input closes, so the
lock is let go even when pr-gate is killed. Every command holds the write end of that input too, so a command
still running after pr-gate was killed keeps the lock until it ends, and a command that leaves a daemon behind
holding that descriptor keeps the lock for as long as the daemon runs. That holds only for a killed pr-gate.
When pr-gate ends by itself it closes its end, gives the lock command 30 seconds to end and then sends it SIGTERM,
so the lock is let go then, whatever still holds the descriptor. The lock command gets the environment
without the `--env-file` values. `--canary` is one short command timed against the fastest of
its last ten green times, and a canary more than four times slower (at least a minute) stops the gate,
because the machine cannot carry the suite now (exit 3). Each test command has `--budget` minutes, from the
clock. `--env-file` values go only into the commands' environment and are never printed. The commands run at
the normal disk I/O priority. The worktrees live under pr-gate's own folder and go at the end and on SIGTERM,
SIGINT or SIGHUP, and a later run removes those of runs that were killed.

Exit codes: 0 green, 1 the code is red, 2 no lock by its deadline, 3 the machine cannot carry it, 4 set-up
failed, 5 the pull request is not open, 6 it comes from a fork, 8 its head moved while the gate ran.

## Release an npm package on GitHub and npm together

```yaml
# .github/workflows/publish.yml in the package's repository
on:
  push:
    branches: [main]
    paths: [package.json]
  workflow_dispatch:
permissions:
  contents: write
  id-token: write
jobs:
  publish:
    uses: drkostas/claude-ops/.github/workflows/npm-release.yml@main
    with:
      directory: packages/core      # where package.json is, "." when left out
      tag-prefix: core-v            # the tag is this and the version, "v" when left out
```

A release workflow that skips a version it has already released on GitHub never repairs npm. When one
publish fails, or publishing was switched off for a while, the two stay apart until somebody notices.
`npm-release.yml` asks GitHub and npm separately what they have of the version in package.json, and
adds only what is missing. A new version is built, tested, packed once, attached to a GitHub release
and published. A version that is only on GitHub is published from the release's own tarball, and one
that is only on npm is released with npm's own tarball. A run with nothing to add changes nothing. When
GitHub or npm cannot be read, the run fails, because no answer is not the same as "missing".

It runs as two jobs. A build runs the install scripts of every dependency, so the job that builds may
only read the repository and sees no token. The job that may write and publish gets the finished tarball,
checks the name and version in it, and runs no code of the package or its dependencies.

It publishes through npm's trusted publishing, so no npm token is stored. Name the calling file
(`publish.yml` above) as the package's trusted publisher on npmjs.com, then set the repository
variable `NPM_PUBLISH` to `true`. npm drops a trusted publisher that has not published within two days
of being saved, so start the first run on the same day. A tarball that this run packed carries
provenance. One that an earlier release made does not, because provenance would name the wrong commit.

`before-pack` is what runs before a new version is packed, `npm ci`, the build and the tests when left
out, and an empty text runs nothing. `npm: false` keeps a package on GitHub only.

## Steps of a self-hosted runner's jobs that ran far too long

```bash
claude-ops runner-diag ~/actions-runner/_diag                     # jobs of the last 6 hours, as JSON
claude-ops runner-diag ~/actions-runner/_diag --hours 24 --factor 2 --margin 600
```

A self-hosted runner writes one Worker log per job in its `_diag` folder, with the job's repository,
workflow, name and run id, a line as each step starts, and each finished step's result and times. A
step that runs far longer than in the job's last successful run is often the machine being slow, not
the change being tested, and the run's page does not say so. A timeout then reads as a failing test.
`runner-diag` reads the Worker logs written in the last hours, finds each job's last successful run
among the older logs (same repository, workflow and job name), and names the steps that took more
than `--factor` times as long there (2) and at least `--margin` seconds more (600). A step still
running counts by the time it has run so far, and once its log has been silent for two minutes with
no job result (the worker ended mid-step) it counts only until the log's last write.
`runner_diag.read`, `last_green` and `slower` are the parts.

## Look at a web app's pages the way a phone shows them

```bash
pip install 'claude-ops[look]' && python -m playwright install chromium
claude-ops look http://localhost:8081 /home /items/42 --out /tmp/look      # pictures and report.json
claude-ops look http://localhost:8081 /home --out /tmp/look --no-taps      # only the load and end pictures
claude-ops look sheet /tmp/look-before/report.json /tmp/look/report.json --out /tmp/sheets
claude-ops look diff /tmp/look-before/report.json /tmp/look/report.json        # what only the later look found
```

A change to a web app is easiest to judge from pictures of the pages it touched, before and after it,
and of each button's states. `look` opens each page in headless Chromium at a phone's size (390 by 844),
takes a picture once it has loaded and one at the end of the page, and checks the page for what a
person sees at once. It reports text that does not fit (`cut_off`, which is an element's own text larger than its
box, a box that hides its overflow and holds text larger than itself, such as a fixed-width button with a
long label in a span, or a button whose text runs outside its rectangle), two tappable elements on top of
each other (`overlap`), an element past the screen's edge (`off_screen`, not counting a row that scrolls
sideways), a page with no text and no image (`empty`) and a page that did not load (`not_loaded`).

It then taps each visible button, up to `--max-taps` per page (8), on a fresh load each time. Every
request a page sends with a method other than GET is answered by `look` and never reaches the server,
so a tap runs nothing. Each load has a browser context of its own, routed as a whole, so a popup or a
form with `target=_blank` that a tap opens is answered the same way, and every page it opened is closed
after the tap. Service workers are blocked, since a request a worker handles, or one it starts itself,
passes by the routes. A WebSocket is opened against nothing, so a page that acts over a WebSocket is not
covered (it gets no answer). A GET still reaches the server, so point `look` at a copy of the app and its
data, never at the real one. A button whose tap sends such a request is tapped once for each answer (`yes` at
once, `no` with a refusal, `slow` with a picture while the page waits, and `none`), with a picture after
each. A tap that sends nothing and changes nothing is `dead_tap`, and a button offered again, enabled
and unchanged, after a `yes` is `offered_again`, unless `--again <selector>` marks it as meant to stay.
A button whose place holds other words on a fresh load (the page drew its buttons in another order) is
not tapped, and the report says so, so no picture is filed under the wrong button.
Each box is shown empty and with text, with the buttons enabled in each case. `--answers` names a JSON
file with other `yes` and `no` answers and the slow wait (`slow_s`, 5).

`report.json` lists each page's pictures, findings, taps and boxes, and the buttons `--max-taps` left
out. `look sheet` puts the pictures of the same page from two looks side by side, one picture per page.
`look diff` lists the findings the later look has that the earlier one of the same pages does not, with
the count of each kind and the picture of each, and exits 1 when there is one (`--json` prints them as
JSON). Two findings are the same when they are on the same page, of the same kind and name the same
thing, and a measure at the end of a finding's words (how much of a button its fill covers) is left
out of that, since it moves by a point between two builds. So a look of a branch's build after one of
the main branch's build says what the branch brought. A page the earlier look does not hold is new as
a whole. A finding that came from a tap the earlier look did not make on that page (it skipped the tap because
the button was not drawn at its place, or left it out) is listed apart as not compared, since the earlier look
could not have found it. `look.look`, `look.look_page`, `look.sheet`, `look.compare`, `look.new_findings`,
`look.not_compared`, `look.by_kind` and `look.answers_from` are the parts.

## Solve a planning problem

`claude_ops.solve` takes an OR-Tools MathOpt model (a schedule, an assignment, a packing, a mix) and returns one plain answer from the best free solver on the machine. It tries Gurobi only when a full licence is present, then CP-SAT for models of whole numbers, then HiGHS for the rest. Gurobi receives the model through its own `gurobipy` package (`pip install gurobipy`), which takes linear constraints and a linear or quadratic objective. If a licence is present but Gurobi cannot run, `Answer.skipped` says why.

```python
from ortools.math_opt.python import mathopt
from claude_ops import solve

model = mathopt.Model(name="plan")
x = model.add_integer_variable(lb=0, ub=10, name="x")
y = model.add_integer_variable(lb=0, ub=10, name="y")
model.add_linear_constraint(x + 2 * y <= 14)
model.maximize(3 * x + 2 * y)
answer = solve.solve(model, time_limit_s=30)
print(answer.status, answer.objective, answer.values, answer.solver)
```

The status is `optimal`, `feasible` (a solution that is not proved best), `infeasible`, `unbounded` or `time_limit`. Read the status before the values, because a model with no solution is a status and not an error. Install it with `pip install 'claude-ops[solve]'`.

## Keep a research as a tree

A question that is too large for one helper is cut into paths, one helper for each. Every helper comes back with an answer and with new questions, and some of those become the next layer. `claude-ops research` keeps that tree in a folder of plain files, so that another session can go on with it and a person can read why each question was asked or dropped.

```bash
claude-ops research new ./which-queue "Which job queue fits us?" --decides "what we build next" --layers 2
claude-ops research path ./which-queue 1 "What has been measured?" --view Scientist
claude-ops research helper ./which-queue 1 a1b2c3d4e5        # the id the Agent tool gave back
claude-ops research end ./which-queue 1 "Two of five lose jobs after a crash."
claude-ops research lead ./which-queue 1 "Does ours lose jobs too?"
claude-ops research path ./which-queue 2 "Does ours lose jobs after a crash?" --leads L1
claude-ops research show ./which-queue                       # --json for a program
```

The session types only the questions, where they came from, what became of each lead and why. The model, the time, the steps, the tokens and how a helper ended are read from its transcript. `end` saves the helper's whole answer in `notes/` and keeps its figures, because Claude Code deletes old transcripts. A transcript that is gone before that is shown as unknown.

`cut` ends a path that leads nowhere, and what it found stays. It does not stop the helper, and the tree says so while it still runs. `tree.md` is written again after each command. A `tree.md` that this command did not write is never touched.

## Save a free copy of a paper

Many papers behind a paywall also have a copy that anyone may read, in arXiv, in Europe PMC or in a university repository. `claude-ops paper` asks OpenAlex and Europe PMC where those copies are, tries them in order and saves the first one that really is a PDF. It takes a DOI, an arXiv id, or an address at doi.org or arxiv.org.

```bash
claude-ops paper 10.1371/journal.pone.0185809 --out ~/papers
claude-ops paper arXiv:1505.04597 --json
```

It exits 0 when the PDF is saved, 3 when both indexes answered and neither knows a free copy, 4 when a copy or an index could not be reached, 2 when the text is not a DOI or the OpenAlex key cannot be sent, and 1 when the file cannot be written. Only the first bytes of an answer decide whether it is a PDF, because a site that refuses programs often answers 200 with a web page. A PDF that ended before its end is not saved.

In Python, the answer says what stopped each copy, so a program with a library subscription knows whether it still has to visit the publisher's page (`landing`).

```python
from claude_ops import papers
r = papers.fetch("10.1000/example.5", "/path/to/folder")
r["status"]     # "saved", "no_free_copy", "not_reached" or "not_a_doi"
r["tried"]      # [{"address": ..., "status": 403, "why": "bot_check", ...}], one row for each copy
r["unread"]     # an index that did not answer, which is never counted as one that knows no copy
```

The reasons are `bot_check`, `sign_in_or_payment`, `not_found`, `not_a_pdf`, `too_large`, `timed_out` and `refused`. A check for a person is named and never passed. `papers.copies(doi)` lists the copies without fetching them, and `papers.doi_of(text)` reads the DOI out of its usual forms.

No account is needed and nothing about you is sent. OpenAlex gives requests without a key a small daily allowance shared by everybody on the same network, so set `OPENALEX_API_KEY` when you look for many papers. Every address, each redirect included, has to lead to the public internet, and a file over 64 MB is not saved.

## Split a long instruction file without losing a rule

An instruction file that grew too long becomes a short front page with files beside it. The diff of
that is thousands of moved lines, where one dropped rule is invisible. `moved-text` names each
sentence of the old text that stands in none of the new files, with the line it had:

```bash
claude-ops moved-text main:docs/GUIDE.md docs/GUIDE.md docs/guide/ --index docs/GUIDE.md --added
```

It also names two sentences of one paragraph that no longer follow each other, a list that left its
sentence with the colon, and with `--index` each new file that the front page does not mention.
`--added` prints the new sentences, which is what is left to read by eye.

## Find general code in a private project

A private project built over public packages tends to grow general code of its own, because that is
where the work happened. `layering` lists the modules that reach none of the project's private
markers (its database driver, the module that writes its records) through their imports, so each one
is a candidate to move into a package:

```bash
claude-ops layering /path/to/project --package app --marker psycopg --marker app.core.record --skip app.tests
```

A good use is a test in the private project that keeps a reviewed list of the modules that stay, each
with its reason, and fails on every new candidate.

## Find scheduled workflows that break on a fork

A workflow that runs on a schedule or on workflow_dispatch also runs in every fork of the
repository. When such a workflow reads or writes the repository's issues, pull requests or comments,
the copy in a fork acts on the fork, not on the original, and a fork with issues turned off fails the
job for everyone who forked the project. `fork-guard` finds the jobs that need a guard and do not
have it:

```bash
claude-ops fork-guard .github/workflows      # exits 1 on a hit
claude-ops fork-guard . --json
claude-ops fork-guard .github/workflows --hosted-only   # and every job on a hosted runner
```

The guard limits the job to the original repository, so every fork skips it:

```yaml
jobs:
  watch:
    if: github.repository == 'owner/name'
```

`go_public.fork_guard_survey` says what the fork guard would find in a repository on GitHub before it is added there, without cloning the repository.

```python
from claude_ops import go_public
go_public.fork_guard_survey("owner/name")
# {'installed': False, 'triggers': ['stale.yml'], 'hits': [{'file': 'stale.yml', 'job': 'stale'}], ...}
```

Wire it into a repository's continuous integration, so a pull request that adds an unguarded job
fails:

```yaml
name: Fork guard
on: pull_request
jobs:
  fork-guard:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
      - uses: actions/setup-python@v6
        with:
          python-version: "3.12"
      - run: pip install 'claude-ops[yaml]'
      - run: claude-ops fork-guard .github/workflows
```

### Keep every job on a runner GitHub hosts

A repository anyone can read usually wants all of its jobs on hosted runners, because a pull request
from a fork would otherwise run on a machine of the project's own. `--hosted-only` adds that check,
and what it looks for is not only the word `self-hosted`. A `runs-on` the workflow file does not fix,
such as one reading a repository variable, is reported too, because a variable set once sends every
job of the repository elsewhere without the workflow changing:

```yaml
runs-on: ${{ vars.RUNNER || 'ubuntu-latest' }}   # reported: the file does not fix the runner
runs-on: ubuntu-latest                           # fine
runs-on: ${{ matrix.os }}                        # fine when the job's own matrix lists hosted labels
```

Pass the flag in the repository's own workflow rather than deciding from the event, so the file a
reader opens states the rule and the same command can be run by hand before a push. A job that calls
another workflow has no runner of its own and is not checked. This repository passes it in both of its
own workflows, the fork guard and its CI, so the rule is stated where a reader looks for it and
checked from the working tree on every pull request.

Three shapes that GitHub does host are refused as well, deliberately: the hyphenated ARM labels
(`ubuntu-24.04-arm`), the larger-runner labels (`ubuntu-latest-4-cores`) and a single-element list
(`[ubuntu-latest]`). A safety check should refuse something safe rather than permit something
unsafe, and a list of labels is genuinely the shape a runner of one's own takes. A repository that
needs one of those three states it plainly, by leaving the flag off that workflow or by naming the
label in a wider pattern of its own.

It reads the shell of a `run` step and the script of an actions/github-script step, and it knows a
few third party actions that act on the repository through their own inputs (`actions/stale`,
`dessant/lock-threads`, `peter-evans/create-issue-from-file`). Another such action is not seen.

`go_public.add_fork_guard` installs this workflow into a repository through a merged pull request,
the way `go_public` installs the private-terms check.

`go_public.guard_branch` asks GitHub for a pull request in front of the default branch, for administrators too, and refuses a rewritten history and a deleted branch. It asks for no second person, and the checks and rules that stood on the branch stay. `go_public.branch_guard` says whether that stands and what is open, and answers `None` when GitHub did not say.

```python
from claude_ops import go_public
go_public.branch_guard("owner/name")   # {"branch": "main", "on": False, "missing": ["a change needs no pull request", ...]}
go_public.guard_branch("owner/name")
```

## Keep a project using what its own packages offer

A project built over packages of its own drifts from them quietly. A package gains a function the
project never wires in, or publishes a version the project does not run, and no test fails for
either. `package-coverage` reads both from the files.

```bash
claude-ops package-coverage exports     # exit 1 when an export is neither used nor reviewed
claude-ops package-coverage versions    # exit 1 when a pin is behind the newest published version
claude-ops package-coverage versions --markdown   # the same as a summary and a table, for an issue
```

Both read `.package-coverage.json` in the project's root (or the file `--config` names).

```json
{
  "packages": ["my-engine", "my-client"],
  "manifests": ["web/package.json", "app/package.json"],
  "search": ["web", "app"],
  "exclude": ["*.test.ts", "web/tests/*"],
  "unneeded": {
    "my-engine": {
      "debugDump": "a developer tool, the project has no debug screen",
      "parseLegacy": "used inside parse, which the project calls"
    }
  }
}
```

`exports` reads each package's exported names from the type files of its installed copy beside each
manifest (`exports`, `types` or `main` in its package.json, following `export ... from` and
`export *` through its .d.ts files), and searches the project's source for each name in the files
that import the package. A file that imports a project file which re-exports all of the package
(`export * from "my-engine"`) counts too, through relative imports and the `paths` of the nearest
tsconfig.json. A value export that no such file names and `unneeded` does not list fails the run.
Types are counted and left out unless `"types": true`. An entry of `unneeded` whose export is gone,
or which a file uses now, fails the run too, so the list only shrinks. The output says what it read
before what it found.

```
searched 412 source files under web, app, checking values (types counted, not checked)
my-engine (1.4.0 at web/node_modules/my-engine): 120 exports, 80 values, 40 types; 23 files import it, 61 used, 19 reviewed as not needed
```

The package must be installed with the version its lockfile names (`npm ci --ignore-scripts` is
enough, since only the type files are read), and a copy of another version is refused rather than
read. A name is matched as a whole word in code with its comments removed, so a name mentioned only
in a comment is not a use, and a local variable that happens to share an export's name in a file
importing the package is.

`versions` compares each pin of a named package in the manifests with the newest published version,
through the npm registry for a semver range and through the newest GitHub release with the same tag
prefix for a release tarball URL (`.../releases/download/core-v1.2.0/core-1.2.0.tgz` is compared
with the newest `core-v*` release, skipping drafts and pre-releases). The version run is the one the
lockfile beside the manifest names, else the pin's own. For an npm pin it also says whether the range
already admits the newest version, in which case only the lockfile is behind. A pin of another kind,
or an answer that could not be read, is unknown and exits 3 when nothing is behind. A request to the
GitHub API carries `GITHUB_TOKEN` or `GH_TOKEN` when one is set.

A scheduled workflow can keep one issue open while a pin is behind.

```yaml
on:
  schedule:
    - cron: "17 6 * * 1"
jobs:
  versions:
    if: github.repository == 'owner/name'
    runs-on: ubuntu-latest
    permissions:
      contents: read
      issues: write
    steps:
      - uses: actions/checkout@v5
      - uses: actions/setup-python@v6
        with:
          python-version: "3.12"
      - run: pip install claude-ops
      - run: |
          rc=0
          claude-ops package-coverage versions --markdown > versions.md || rc=$?
          echo "rc=$rc" >> "$GITHUB_ENV"
        env:
          GITHUB_TOKEN: ${{ github.token }}
      # then open or edit one issue with versions.md when rc is 1, and close it when rc is 0
```

## Check a test's fake against the real function

```python
from claude_ops.stand_in import stand_in

module.build = stand_in(module.build, fake_build)   # TypeError at once if fake_build cannot take a keyword build takes
```

A test that replaces a real function with a fake one learns nothing when the real function gains a
keyword. Once the code under test passes it, the fake raises inside that code, and an error turned
into an outcome makes the test fail far from the cause. `stand_in(real, fake)` compares the two
signatures when the fake is set and names each argument the fake cannot take, and returns the fake
itself. A parameter a caller may pass by name must have the same name in the fake (or the fake takes
`**kwargs`), and a positional-only one needs a place. `missing(real, fake)` returns the same list
without raising. It cannot see a function the code under test calls that the test never replaced.

`python3 -m claude_ops.stand_in_scan --base origin/main` looks for the same mistake before any test
runs. It reads the source, imports nothing, and names each fake in `tests/` that cannot take a keyword
your branch passes more often than the base does. It matches functions by name and reports only what the
names support. The test file must import the module of the call, and a fake passed as `run=` is never matched
with a new keyword of `subprocess.run`. So no finding is no proof, and a finding still deserves a look.
Exit 0 means no finding, 1 findings, 2 that it could not run. `--tests` gives other test files.

## Tools for a repository many chats change

```bash
claude-ops union <worktree> --ordered order.txt --journal CHANGES.md   # in a stopped diff3 rebase
claude-ops secret-shapes <worktree> origin/main --shapes shapes.json   # or --pre-push in a git hook
claude-ops secret-lines docs/setup.md                                  # which lines hold a password or key
claude-ops mutate <worktree> --run "pytest -q {copy}/tests" --function src/pkg/mod.py:name
claude-ops plan-apply PLAN.md 'Step 1' 'Step 2'                       # --steps lists them
claude-ops pr-changes --repo owner/name --text "fix spawn_helpers"     # which open PR changes it
claude-ops pr-changes --repo owner/name --same-as 12                   # the open PRs most alike to #12
claude-ops pr-list --json number,headRefName --lines                    # every open PR, or exit 1 and why
claude-ops removed-work origin/main                                     # recent commits this branch would mostly remove
claude-ops risky-lines origin/main                                      # lines that delete for good, publish or decide who signs in
claude-ops read-change origin/main                                      # a fresh Claude reads the branch and says approve or hold
claude-ops npm-lock repair --repo owner/name --severity critical        # move what open security alerts cover, and nothing else
```

- `union` settles a rebase conflict where both sides only added lines, by keeping both, the
  upstream side first. JSON files merge by key, an `--ordered` file lists each entry once, and a
  `--journal` keeps only what the commit appended. A `--set` file is a ledger whose entry lines are
  an unordered set: every line either side added is kept and every line either side removed is
  dropped, so an entry added beside one the other branch removed still merges (a Python ledger must
  still parse). Anything else exits 1, so a script can abort the
  rebase. Rebase with `-c merge.conflictStyle=diff3`.
- `secret-shapes` refuses commits whose added lines match a shape a secret scanner flagged before,
  from a JSON file the project keeps. It reads every commit, as a pull request scanner does.
- `secret-lines` reads a text (files, or standard input) and names each line that shows a password or
  key, with its kind and never with the value. It exits 3 when there is one, 0 when there is none and 2
  when it could not read, so a program that publishes texts can ask it first. It knows the keys of about
  thirty services by their shape, a value beside a name such as `password`, and a value written after it
  in a sentence. A line that is only an example says "example only" on the page, on the line or before its
  block of code, where a reader sees it too. A comment does not count.
- `mutate` changes a function on purpose (negated tests, moved boundaries, removed calls, None
  returns) in a copy of the worktree, runs the command there, and lists every change the tests let
  through. `--run` is run with no shell, so a command that needs one (`cd`, `&&`, a redirect) is
  refused, and goes in `bash -c "..."` instead. You can also write the faults yourself, each with the
  tests that should catch it (see below).
  A fault file for `--mutations` maps a name to the change and to the tests that should notice it,
  and the tests go where the command says `{tests}`:

  ```json
  {"edge": {"file": "src/pkg/mod.py", "old": "score >= 50", "new": "score > 50",
            "tests": ["tests/test_mod.py"]}}
  ```

  ```bash
  claude-ops mutate <worktree> --run "pytest -q {copy}/{tests}" --mutations faults.json
  ```

  Each fault ends as RED (a test failed), STAYED GREEN (nothing noticed), CRASHED (the run failed but
  no check did, which proves nothing) or REFUSED (the old text is not in the file exactly once). The
  copy is removed however the run ends.
- `restack <base> <worktree>...` rebuilds a stack of branches on a new base, bottom first, moving every
  commit of each branch's own, settling add-only conflicts with `union`, and stops at the first one
  that needs a person. `--upstream COMMIT` moves only the commits after COMMIT for a bottom branch that
  sits on commits which are not its own, such as one whose base pull request merged with its commits
  rewritten.
- `npm-lock repair` answers the open Dependabot alerts of a repository's npm lock files by the smallest
  change. For each installed copy an alert covers it takes the first version that no alert covers, or else the
  best one that every package that asks for the copy admits, writes that one entry with the registry's
  checksum, and lets npm settle the file (`npm install --package-lock-only --ignore-scripts`). `npm audit fix`
  resolves a part of the tree again, and on a mobile app's lock file with 72 open alerts it moved 82 packages,
  56 of them without an alert and among them the app's framework, where `repair` moved 27. Some alerts stay
  open with both. `repair` ends with those, each with the package that holds it back, the range and the chain
  up to the project, so you see which one to raise. `--dry-run` only says so. It exits 3 while an alert is
  still open. Nothing is installed and no package's code runs.
- `plan-apply` applies a written plan's `(Write `path`)` and `(Edit on `path`)` steps exactly, and
  stops at the first step that cannot be applied.
- `pr-changes` reads every open pull request (`gh pr list`) and the files and functions its branch
  changes against its base (a `git diff` over fetched `origin/` refs, and for a pull request from a fork over its own
  commit, which `--fetch` gets from `refs/pull/<number>/head`, then the file's own
  definitions: Python by its syntax tree, SQL by its CREATE statements, shell by its function
  openers, TypeScript and JavaScript by their top-level functions), and with `--text` prints which
  open pull request already changes a function or code file the text names, by number. A text that
  names a file and a function of it (`--text "src/pkg/dispatch.py spawn_helpers"`) is answered for
  the function, and the pull requests that change other parts of the file are one line. A session
  about to build on a brief, a work item or a thing it claims asks this first, so two sessions do
  not build the same thing. A pull request git could not read (its branch is not fetched, or the
  folder is no git repository) is listed as unread with the reason, never as one that changes
  nothing, and `--fetch` fetches the missing branches first. The command exits 2 when something
  could not be read and nothing matched, so a reader cannot take "nothing found" from a reader
  that read nothing. The listing is cached for ten minutes, per repository folder, and
  `--no-cache` reads again. `--deadline SECONDS` (`deadline_s=` in Python) puts one clock over the
  whole read: the pull requests it did not reach are listed as unread with that reason, and the
  next call within the cache's age reads only those. Without `--repo` the repository is the one
  the `--git-dir` folder's origin names, and a folder whose origin names none is said so.
  `--same-as PR` lists at most five open pull requests that change the same files or functions as
  that one, most alike first (a shared file weighs more the fewer pull requests change it, and a
  shared function more still), and says so when the list is incomplete because some could not be
  read. The pull requests are read in batches, with a few git calls for each batch rather than
  two or more for each pull request, so a repository with about 400 open ones is read in about a
  hundred calls.
- `removed-work BASE [HEAD]` names the recent commits a change would mostly take away, for the person
  who reviews it. A branch built from an older copy of a file removes whatever was added to that file
  since, and when the newer work's own test goes with it, every remaining test passes, so no test run
  can see the loss. The command takes the lines the change removes from each file (against the merge
  base), asks `git blame` which commit wrote them, and prints one sentence for each commit of the last
  14 days that loses at least 8 of its lines in a file and at least half of its lines that were still
  in that file. A line whose text comes back in the same file is not counted, so a moved or re-indented
  block and a renamed file stay quiet, and code older than the window may be rewritten freely. It
  reports and never refuses: the exit status is 0 whatever it finds and 2 for wrong usage only. What it
  could not read (a base git does not know, a file whose blame did not answer in time, the files left
  once `--budget` seconds have passed) is printed as `unknown`, never as nothing found. In a shallow
  clone git gives every older line to the commit where the history is cut, so such lines are nobody's
  there, and a file that loses many of them is `unknown` too. `--days`,
  `--min-lines`, `--min-share` and `--path` change the rule, `--json` prints the reading, and in Python
  `removed_work.removed_work(base, head, repo=...)` returns it, with `env` for the git processes.
- `risky-lines BASE [HEAD]` names the lines of a change that a reviewer should see first, because
  taking the change back does not take back what they did. `loses` is a line that deletes something
  for good (files, also inside a container or through `rsync --delete`, rows, a table, a database, work in git, a release on GitHub). A line that removes
  what the program made for itself is left out, and for that every target is followed back through the
  names in the same file to a temporary folder, a lock or a test database. A target that cannot be
  followed counts, and so does a push with force from any folder. A file written anew is not named. `publishes` is a line that decides who may publish a package or write to a
  repository, and `signs_in` one that decides how a person signs in. For these two the whole function
  around a changed line counts (up to 60 lines), and the name of the file plays no part. It reports
  and never refuses, and a file it cannot read is `unknown`. `--json` prints the reading. In Python
  `risky_lines.risky_lines(base, head, repo=...)` returns it, `risky_lines.losses(path, text, at)` and
  `risky_lines.doors(path, text, at, removed)` read one file and need no git, and `also` adds a
  pattern of your own to a kind.
- `read-change BASE [HEAD]` starts a new, headless Claude Code that did not write the change and gives it
  only the change. It works in a closed folder that holds the program before and after, `CHANGE.diff` and the
  author's commit messages. Claude Code's sandbox keeps its commands inside, without a network. They can also read the
  machine's programs and those programs' settings (`/etc`, `/usr/local/etc`, Homebrew's `etc`). It loads
  no instructions, memory, MCP server or hook of yours. It answers `approve` or `hold` with the faults that
  are a reason to hold, each with its case and how it was proved. Exit 0 is approve, 1 is hold and 3 is no
  answer, which is never an approval. One reading costs from about 0.20 to 3 dollars at list price, and
  `--budget` and `--limit` bound its money and its time. `--about` tells it what the program is, and `--model`
  chooses the model. In Python `read_change.read_change(repo, base, head, ...)` returns the reading. It cannot
  try the change against your database or services, so keep your tests.
- `github_remote` (Python only) is the one reading of which GitHub repository an address names.
  `slug("git@github.com:owner/app.git")` gives `owner/app`, for every form git writes a remote
  in (https, ssh, `git://`, git's short ssh form, with a user name, a token or a port), with the
  case kept, and None for another host, a local path or a page inside a repository.
  `read(folder)` asks git for the folder's `origin` and gives the name or the reason there is
  none, and `of_folder(folder)` gives the name alone. Both take `env` for the git process.
- `gh_token` (Python only) gives the token the GitHub CLI holds, or why it gave none. gh says "no oauth token
  found" both when nobody is signed in and when the system's keychain did not answer within three seconds, as
  happens on a busy machine. `read()` asks again when gh's own settings name an account, and advises
  `gh auth login` only when they name none. The token is returned and never printed.

## Keep a copy of uncommitted work

Work that was never committed exists once, in the folder, and a `git reset --hard` or a cleared temporary folder ends it.

```bash
claude-ops unsaved copy                # store the changed and new files under refs/unsaved/
claude-ops unsaved list                # the copies of this checkout, newest first
claude-ops unsaved restore             # write the newest copy's files back
claude-ops unsaved prune               # delete copies older than 30 days or already committed
```

The folder, its index and its branches are not touched, and an ordinary push does not send the copies (`git push --mirror` would). Ignored files, files named like a key or password file, files whose text looks like a key, and very large files are left out and named. A secret that looks like ordinary text can still be copied. `restore` replaces a file only when it is missing or as the current commit has it, and `--into FOLDER` writes the copy somewhere else. Run `copy` from a schedule or before ending a session.

## A history for a folder of notes

A folder that many sessions write keeps only the newest version of each page. `folder-history` saves
the text files into a git history that sits outside the folder, and uploads it over SSH to one of your
own machines (name it in `own_hosts`) or to a private GitHub repository. Run it every few minutes from a scheduler.

    claude-ops folder-history run --config history.json

    {"folder": "~/notes", "history": "~/notes-history.git",
     "remote": "https://github.com/you/notes-history.git", "leave_out": ["private-folder"]}

It does not save a file that looks like it holds a password, a key or an account number, and it
reports the file's name and the kind of match, never the value. To GitHub it uploads only when GitHub
says at that moment that the repository is private, and it never forces a push. `run` and `check` exit 1 when
a file changed more than half an hour ago is in no save, or saves have waited two hours to go up.
`scan` lists every file that looks like it holds a secret.

## A job that outlives the chat

```bash
claude-ops detach --log /tmp/release.log -- ./release.sh v1.2   # prints the pid
claude-ops detach -- ./release.sh v1.2                          # the log is a new file in the logs folder, named on stderr
until grep -q '^detach end:' /tmp/release.log; do sleep 5; done   # wait for it to end
kill -TERM -<pid>                                               # stop it and everything it started
```

A command a chat starts in the background shares the chat's process group, so it ends when the chat
does, and `nohup cmd &` does not change that (it only ignores the hangup signal). `detach` starts it
in a new session (macOS has no `setsid` command), with no input and its output appended to the log,
and prints the session's pid, which is also its group id. When the command ends, one line is added
to the log, such as `detach end: exit 0 at 2026-11-14T13:30:01+0200 (pid 4242)` or
`detach end: signal SIGTERM (15) at ...`, so a waiter that cannot know the pid (a chat that was
restarted, say) waits for that line instead. A signal sent to the session is passed on to the
command, and the line is still written. Only a SIGKILL of the session's leader, or a stop of the
machine, leaves no line.

```bash
claude-ops jobs                  # every detached job that has not ended, and the command that starts it again
claude-ops jobs --lost --json    # the ones a restart of the machine ended, with the chat that started each
claude-ops jobs --forget <id>    # one of them is dealt with
```

`detach` keeps one small file for each job until it has ended, with its command, folder, log and the
Claude Code conversation that started it. After a restart of the machine the files that are left name
the jobs that were lost, also the ones nobody was waiting for. The files are readable by the user
alone, since a command line can hold anything, and a lost job is forgotten after 30 days.

## A command that gets its own share of the processor

```bash
claude-ops own-share -- ./run_tests.sh          # waits for it, and ends with its exit code
```

macOS shares the processor between groups of programs first, and everything that was ever started from one
terminal application is one group, every chat with its tool servers and test runs included. On a busy Mac a
release that a chat starts therefore crawls whatever its priority says. `own-share` has launchd start the
command as an Interactive job, which is a group of its own. With 800 programs in the terminal's group and a
load of 310, a busy program got 4 percent of a core when a chat started it and 56 to 60 percent this way.

Give work that somebody waits for `--nice 0`. zsh starts every job behind a `&` at nice 5, and the command would keep
that. A test run of a release did, at a load of 280. It ended 5 tests a minute, and about 150 from the moment it had nice 0.

The command keeps the folder, environment, limits, input and output of the caller, gets the caller's
SIGTERM, SIGINT and SIGHUP, and is stopped when the caller is killed. Its share is taken from everything else,
so it is for the one thing somebody waits for. Without launchd (on Linux, say) the command runs in the
ordinary way, and a line on standard error says so.

## A test copy that cannot reach anybody

```bash
claude-ops closed-box --python --read ~/app --write ~/run --socket /tmp/.s.PGSQL.5433 --listen 8080 \
    --env APP_DB=copy -- python3 -m app.server
claude-ops closed-box --prove --write ~/run --elsewhere example.org:443     # tries the ways out, exit 0 when all are closed
```

A copy of an application usually holds the code that sends real mail and answers real people. A check in each of
those places works until somebody adds a new one and forgets it. `closed-box` refuses everything that it does not
name, for the command and for every program that one starts, and macOS enforces it. The command may start, read,
write and reach only what the options name. It does not get your environment either, because that often holds keys.

`--prove` makes the same harmless attempts outside the box and in it, for example a connection to a port that the
box does not name, a shell, a file outside its folders, the keychain, and opening another app (a small one without a window
that the proof makes itself). An attempt that fails outside as well proves
nothing, and is reported as "not proved" (exit 2) and never as closed. A way that is open and must not be is exit 1.

With `--browser` a Chromium without a window runs in the box too, started with `--no-sandbox`. It opens the pages that
`--reach` names, and no link in them can reach another address or open another app.

With `--https` the command may look up names and reach port 443 of every other machine, for a program that reads web pages.
Port 443 of this Mac stays closed. macOS cannot tell the internet from the machines at home, so a router that answers on
that port can be reached too. Such a command can send out whatever it may read, so name in `--read` only what may leave.

A server that the box may reach stands outside it and acts with its own rights. A database administrator can start
programs through it, for example. So start a database server in a box of its own, with `--database` for its shared
memory and `--answer` for its socket file, and name that file with `--socket` in the box of the application. macOS
cannot say whose shared memory a program may touch, so give `--database` to nothing else. The box uses `sandbox-exec`, which Apple calls deprecated without a date, so run
the proof before each run that relies on it. From Python it is `closed_box.start(closed_box.Box(...), [...])`.

## Telling a chat before acting on it

```python
from claude_ops import ladder
t = ladder.Timing(skip_after=120, interrupt_at=ladder.interrupt_at(start, after=600))
step = ladder.next_step(ladder.Seen(started=start, now=time.time(), delivered=delivered_at,
                                    turn_ended=last_turn_end), t, may_interrupt=(True, ""))
# step.name is "wait", "skip", "interrupt", "act" or "done", and step.why says why
```

A supervisor that pauses, restarts or stops a chat should tell it first, so the chat can finish or
park its step. `ladder` is the rule for how far to go. The notice waits in the queue, is pushed past
it after `skip_after` seconds, the chat is interrupted once if it still works at `interrupt_at`, and
the action runs once the chat ends a turn after the notice or the interrupt (or after `grace` when
the key could not be pressed, for example while a person types in that chat). The caller does each
step and records it.

A notice need not be a message at all. A supervisor that can show the chat a line while it works (a
hook that adds context beside a tool result, say) passes `skip_after=None`: nothing is pushed, and
`delivered` is when the chat was shown the line. A chat that waits at its prompt has no step to park,
so a caller that can tell passes `Seen(between_turns=True)` and the action runs at once instead of
starting a turn only to deliver the notice. Only the interrupt then reaches a chat as a message, and
only a chat that is still working at `interrupt_at`.

## The MCP server containers a chat left behind

```bash
claude-ops mcp-containers           # list the running MCP containers no live chat runs (id, image, age)
claude-ops mcp-containers --stop    # and stop them; docker's --rm then removes them
```

## A sqlite-vec table that grew

A `vec0` table keeps its vectors in blocks. A program that replaces vectors often leaves blocks that
hold few rows or none, and a search still reads every block, so it turns slow while the row count
stays the same. This reads how many blocks each table holds against how many its rows need, read-only
and without loading the extension.

```bash
claude-ops vec-fill <database>                # every vec0 table, exit 1 when one holds over twice its need
claude-ops vec-fill <database> --table items  # one table
claude-ops vec-fill <database> --json
```

Rebuilding a table from its live rows packs it again.

## An SQLite database inside a container

A web app with SQLite in a Docker volume can keep answering its health URL while a page of its
database is damaged, failing only the queries that touch that page. This reads the file itself.

```bash
claude-ops sqlite-check <container> <path>              # intact (exit 0), damaged (1), not asked (2)
claude-ops sqlite-check <container> <path> --since 10m  # and the lines of SQLite damage in its log
```

A chat that runs an MCP server as `docker run -i --rm <image>` leaves the container running when
the chat ends by a signal: the client dies, the server waits on a stdin nobody closes, and `--rm`
only removes a container that exits. Only containers started that way are looked at (docker will
remove them when they exit, and no compose project owns them); a service a compose file runs is
never an orphan. Each is matched to a live `docker run` client of the same image started within
seconds of it; one with no client is an orphan. A container younger than `--min-age` minutes (120)
is left alone, since its client may still be starting.

## Park the MCP servers most chats do not use

```bash
claude-ops mcp-park list                       # configured and parked servers
claude-ops mcp-park keep github context7 tavily   # park every configured server but these
claude-ops mcp-park unpark playwright          # put one back for every chat
claude-ops mcp-park command docs -- /opt/tools/bin/docs-server --stdio   # same keys, another command
```

Claude Code starts every MCP server `~/.claude.json` names, in every session, so with many sessions
open each runs its own copy of each server, used or not. `mcp-park` moves a server's definition (its
command, arguments and keys) to `~/.claude/mcp-parked.json`, where no session starts it, and back.
A session that needs a parked server can be given it alone with `--mcp-config <file>`, built from
`mcp_park.definitions()`. Passed without `--strict-mcp-config` (`chat.claude_command(...,
mcp_strict=False)`), the file joins the configured servers, and plugin servers and connectors still load.
`mcp-park command` changes only a server's command and arguments, wherever its definition is kept,
so a server started through a launcher that resolves its package at every start (uvx, npx) can be
moved to an installed copy with its keys left as they are.

Running sessions rewrite `~/.claude.json` every minute or two, so it is changed with
`config.update_json`. The file is read whole, rebuilt from what was read, written beside it and
renamed over it only while it still holds those bytes, and read and rebuilt again when another
program wrote meanwhile. A copy of what it replaced is kept unless `--no-backup` is given. The
parked file is written with mode 0600, since definitions hold keys.

## Keep rarely used tools out of the start of a session

Claude Code puts the full text of its own tools, and of a server that asks for it, in front of every session, and the model reads it again with every step. A tool you use once a week costs as much there as one you use all day. `waiting-tools` is a small add-on for Claude Code that moves the tools you name behind the tool search. Nothing is taken away. Claude still sees each name in its list and loads the text when it needs the tool, which takes one step more.

Name them in `~/.claude/settings.json`, separated by commas. A name that ends in `*` stands for every tool that begins so.

```json
{
  "env": { "CLAUDE_CODE_PLUGIN_DIRS": "/path/to/claude_ops/mods/waiting-tools" },
  "pluginConfigs": { "waiting-tools@inline": { "options": { "tools": "mcp__docs__*, Workflow, ReportFindings" } } }
}
```

`python3 -c "import claude_ops, pathlib; print(pathlib.Path(claude_ops.__file__).parent / 'mods' / 'waiting-tools')"` prints the path. Until you name a tool the add-on changes nothing, and `ToolSearch` never waits. A session takes the change at its next start. The two lines out of the file bring everything back. `/context` shows what stands in front and what waits. In a session with 19 tools in front, naming 12 of them took about 12,000 tokens off the start. The add-on needs Claude Code 2.1.280 or later and about 20 MB of memory in each session.

For one MCP server alone you need no add-on. `"alwaysLoad": false` in its entry does the same.

## Run one MCP server for every session

```bash
claude-ops mcp-share --listen 127.0.0.1:8770 -- node /path/to/server.js
```

```json
{"mcpServers": {"docs": {"type": "http", "url": "http://127.0.0.1:8770/mcp"}}}
```

Claude Code starts its own copy of each stdio MCP server in every session, used or not. `mcp-share` runs one copy
behind an address that all sessions use, so a session starts no process for that server. The copy starts at the first
request that needs it and is stopped after 15 minutes without one (`--idle <seconds>`). What it said about its tools
is kept, so a session that only asks which tools there are starts nothing. A call that was running when the server
ended is answered with an error and is not made a second time, and the next call starts the server again.

It suits a server that offers tools and answers each call by itself. All sessions share its environment and its
folder, so a server that must know which session is calling, or that asks the session something back (roots,
sampling), needs a copy of its own.

It listens on the loopback address and refuses a request that comes from a web page of another site. Other users of
the machine, and containers, may still reach that address, so when the tools can read private data give each request a
token. `--token-file <file>` names a file with it, readable by its owner alone, and makes the file with a random token
when there is none. The entry sends it with `"headers": {"Authorization": "Bearer <token>"}`, or reads it from the file
with Claude Code's `headersHelper`, so the entry holds no secret. No request is written to a log.

For a server that a plugin brings, `--plugin name@marketplace` makes `${CLAUDE_PLUGIN_ROOT}` in the command that
plugin's folder, looked up at each start, so an update of the plugin is followed.

A server that needs long to start can make the first session give up before it is connected. `--warm` starts the
server together with `mcp-share`, and what it says about itself is kept after that, so every session connects at once.

Some servers have a tool that opens any file it is given. `--path-in path=/folder` refuses a call whose argument
`path` is outside that folder, links followed, before it reaches the server. The value has to be a whole path, so
`notes.txt` and `~/notes.txt` are refused too.

One copy for every session also means that one copy can hold all of them up. On macOS, a server that runs and does
nothing while a call waits is ended after two minutes (`--stuck <seconds>`). Every call that waited is answered with an
error that says so, and the next call starts the server again. A slow server is left alone. One that waits for something
else still answers when it is asked whether it is there, and one that computes uses processor time. `--stuck 0` turns
this off. Do not run it at the background priority of macOS (`taskpolicy -b`, or `ProcessType` `Background` in a launch
agent): on a busy machine a process there can get no processor time for minutes, which looks the same.

### Several servers behind one address

```bash
claude-ops mcp-share --config ~/.config/shared-servers.json
```

```json
{"listen": "127.0.0.1:8771", "token_file": "~/.config/shared-servers.token",
 "servers": {"notes": {"command": "node", "args": ["/path/to/notes.js"], "idle": 900},
             "search": {"definition": "search-stdio"}}}
```

One `mcp-share` then holds them all, each at a path of its own (`http://127.0.0.1:8771/notes/mcp`). Each server is still a
process of its own that starts at its first call and stops when nobody uses it, so a fault in one leaves the others alone.
One more server is one more entry.

`definition` names a server that `claude-ops mcp-park` keeps in `~/.claude/mcp-parked.json`, so its keys stay in that one
file. The definition is read again each time the server starts, so a changed key is used from the next start on. Give the
parked definition another name than the entry that sessions use. Parking that entry later would otherwise write over it.

An entry may also set `idle`, `call`, `stuck`, `warm`, `plugin`, `path_in` (`{"path": "/folder"}`), `env` and a
`token_file` of its own, so that the token of one server does not open another. An entry that is wrong answers every
session with what is wrong, and the other servers run. `--check` says what is wrong in the file and starts nothing.

Keep it running with a launch agent or any other service manager. From Python it is `claude_ops.mcp_share.Shared`, and
`claude_ops.mcp_http.serve(answer, host, port)` is the HTTP side alone, for a server written in Python.

## Give an MCP server its new version while the session goes on

A session starts its MCP servers once and keeps them, so a server whose code changed goes on with the old code until the session is started again, and that restart reads the whole conversation again. A stdio server written in Python can take its new version itself, between two calls:

```python
from claude_ops import live_server

if __name__ == "__main__":
    live_server.run(lambda: build().run(), roots=["/path/to/the/checkout"])
```

`roots` are the git checkouts its code comes from, and the commits they stand on are its version. When a request arrives, no other one is open and a checkout stands on another commit, the new version is started once beside the old one and must answer the handshake, list its tools and reach `run` itself. Then the process replaces itself (`os.execv`), so it keeps its process id and its line to the session, starts with fresh memory, and never holds an old module beside a new one. The new version gets the session's handshake again and then the waiting request. The session hears `notifications/tools/list_changed` when the list of tools is another one.

- A request that is already open ends on the version it began with.
- A version that does not start is not taken. The old one goes on, `live_server.refused()` says why, and the trial is made once for all servers of the machine and again after ten minutes.
- While one server tries a version, the others go on with the old one, so a whole machine that calls at once after a release makes one trial.
- A process that cannot be replaced (a full disk, an interpreter that is gone for a moment during an upgrade) goes on with the old version and tries again after a minute.
- A version that answered its trial and then does not load is loaded again until it does. The other servers stay on their version meanwhile, `refused()` names it, a waiting call is answered with an error after a minute, and the server ends when its session does.
- `run(..., allow=...)` takes a function that is asked before each change. While it answers False or fails, a running server stays on its version, so changes can be switched off without a release.
- `refused()` says since when new versions are refused (`since`), so a tool can stay quiet about a fault that the next version ends.
- Nothing changes while git is still writing the checkout.
- A program that uses this for some sessions only calls `run` when `live_server.begun()` says that it took over or is tried for that, whatever its list says by then.
- A session may also keep a tool's `outputSchema`, and then rejects an answer without structured content, possibly after the tool has done its work. `live_server.holds_schema()` is True when the session was given a list with one, by this version or an earlier one, so a program that stopped declaring them can go on answering with structured content. It is already right when `start` registers the tools. After a takeover from a claude-ops that did not record this, it is True.
- `live_server.running()` lists the servers with the commit each one runs, so a tool that restarts sessions for new code can leave these alone.

The change costs the server's start twice for the first server that takes a version and once for every other one, and only when a call comes. It works on the lines of the transport, so it needs no MCP library and works with any. A session may keep the description of a tool it has loaded, so a new version should still accept the arguments of the old one, or say plainly what changed.

## One Tavily server for several keys

Each Tavily API key has its own usage limit. One MCP server per key means one process per key in every chat, and moving to the next server by hand when one says its limit is reached. `claude_ops.tavily` is one MCP server that holds all the keys and moves to the next by itself when Tavily refuses a key for its limit (HTTP 429, 432 or 433) or as invalid (401). It answers several calls at once, so one copy can serve every session (see above). It offers the tools of the tavily-mcp package, with the same names and arguments (`tavily_search`, `tavily_extract`, `tavily_crawl`, `tavily_map`, `tavily_research`), and needs nothing beyond the standard library.

```json
{"mcpServers": {"tavily": {"command": "python3", "args": ["-m", "claude_ops.tavily"],
                           "env": {"TAVILY_API_KEYS": "tvly-one,tvly-two,tvly-three"}}}}
```

A refused key rests for an hour (a day when it is invalid or the plan's limit is reached), and the next request starts with the next key. Which keys rest is kept in `~/.local/state/claude-ops/tavily-keys.json` (`CLAUDE_OPS_TAVILY_STATE` names another), as a hash of each key and the time it may be used again, so the servers of several chats skip the same spent key. When every key rests, the tool says so and when the first is tried again.

A plan's credits are for a month, so a key that has spent them is refused after each rest until its next month begins. `python3 -m claude_ops.tavily --usage` prints what each key has used, its limit and what is left, as JSON with a hash of each key. `tavily.usage(keys)` returns the same rows. Asking costs no credit, so a job can warn before the last key is empty.

## An Android device back on adb after a restart

```bash
claude-ops adb-reach 192.0.2.7            # the device's VPN address; exit 0 when adb answers
claude-ops adb-reach 192.0.2.7 --json --keep-wireless
```

`adb tcpip 5555` lets a device listen on a fixed port on any network until it restarts. Wireless
debugging survives a restart on a Wi-Fi network the device trusts, but listens on a random port that
only mDNS announces, so a machine on another network cannot find it. `adb-reach` tries the fixed
port, and when that refuses it scans the address for the wireless-debugging port, connects there and
runs `tcpip`, so the fixed port listens again. It needs a key the device already accepts.

## Copy a folder of many small files in seconds

`cp -cR` clones each file of a folder by itself. That is slow for a `node_modules` with tens of thousands of files, and much slower on a busy Mac. `clone_tree` makes one call for each entry directly inside the folder.

```python
from claude_ops.clone_tree import clone_tree

clone_tree("node_modules", "/tmp/other/node_modules")   # {'cloned': 644, 'copied': 0}
```

A script can run `python3 -m claude_ops.clone_tree SRC DST`, which exits 1 with the reason when it fails.

The destination must not exist. Links stay links, and modes and the times of files are kept. Folders get the time of the copy. On a file system that cannot clone, the entries are copied. A failure raises `OSError` and removes the part that was made.

## New worktrees that take no space

Every git worktree holds its own copy of every file, though most are the same in all of them. `share-files` lets a new one share those with a checkout that stays, on APFS. A program that changes a file later gives that folder its own copy, and the others stay as they are.

```bash
claude-ops share-files ~/work/app-new-idea ~/work/app
# 2155 files share their place now (54.6 MB), 1 stay their own
```

Afterwards git reads every shared file and compares it with the commit. One that differs, because somebody changed it in the other checkout meanwhile, is written again by git. Unsaved work in the new folder stays as it is.

Use it before anything works in the new folder. git's `post-checkout` hook is the right place, because `git worktree add` waits for it. With `--hook` the command prints nothing and always exits 0, so a folder that cannot share is a normal folder.

```sh
#!/bin/sh
case "$1" in *[!0]*) exit 0 ;; esac    # only a new worktree comes with a first word of zeros
python3 -m claude_ops.share_files --hook "$HOME/work/app" --under "$HOME/work"; exit 0
```

## Write a log line only when its state changes

A job that runs every minute writes the same "still waiting" line every minute. `state_log` reads the log back and writes such a line only when what it says changes.

```python
from claude_ops.state_log import due, held, over

lines = [held("sync a: waits, the server is busy", "sync a: ", state="the server is busy")]
for line in due(lines, ["/path/to/job.log", "/path/to/job.log.1"]):
    print(line)
```

`due` returns every other line as it is. `over("sync a: the server answers again", "sync a: ", was="the server is busy")` is returned only while the log still says the server is busy.

## See what a Mac does not say about itself

```python
import os

from claude_ops import footprint, kernel_memory, proclist, spotlight
proclist.starts(), proclist.STARTS_LIMIT              # (389012770, 2147483648)
proclist.terminals([1, os.getpid()])                   # {1: False, 4711: True}
spotlight.known(["/System/Applications", "~/Documents"])   # {'/System/Applications': 65, '~/Documents': 0}
spotlight.behind_hours("~/Library/Application Support/me/search-proof")   # 0.0, the hours of new files it does not know
sizes = footprint.every_gb()                          # {pid: GB} for every user's processes, the largest first
footprint.largest_of_macos(sizes)                     # (263, '/System/Library/.../WindowServer', 1.47)
both = footprint.every_size()                         # {pid: Size(footprint=3.92, packed=1.1)}, from the same one question
footprint.packed_by_nobody_gb(both, kernel_memory.read_compressor().pages)   # 54.8
```

`terminals()` says which processes have a controlling terminal, so a run that a script or a service started is told from one in a terminal window (`config.terminals()` asks `ps` where there is no such kernel). Four things that go wrong on a Mac that runs for weeks, each without a message. The kernel numbers processes in a signed 32-bit number that only a restart sets back, and a Mac that runs tests all day can use it up within weeks. `starts()` reads how far it is, in about 2 milliseconds and with no program started. Spotlight can lose a folder and still say that indexing is enabled, so `known()` counts what it finds. It can also keep the old files and learn of no new one, so `behind_hours()`, called once an hour, leaves a small file each time and asks whether the search knows the earlier ones. And a background program of macOS can grow by gigabytes, which `footprint_gb` cannot read because it belongs to another user. `every_gb()` asks `top` once for all of them, and `largest_of_macos()` finds that program behind a browser that is larger still. `every_size()` also says how much of each program macOS has compressed, and `packed_by_nobody_gb()` what is left over, compressed memory that belongs to no program any more and that no list of programs shows. Each answers None when it could not look.

## Find the browsers that tests left running

```bash
claude-ops left-browsers
# 0.04 GB in 3 process(es) since 2026-01-01 11:52, first pid 4711, /var/folders/.../T/audit-x1
# 1 browser(s) left behind, 0.04 GB
```

A test or a page audit that is ended before it closes its browser leaves it running, with no window that shows it. `left_browsers.left()` finds those whose starter is gone, that have no window (`--headless`) or a profile in a temporary folder, and that have run for three hours. A person's own browser never counts. It ends nothing, and the profile folder often names the tool that has to be repaired.

## Notice a Mac that stands still

```python
from claude_ops import standstill
standstill.watch(lambda still: print(still.asks, standstill.picture("~/Library/Logs/standstill")))
standstill.held_up("~/Library/Logs/standstill/standstill-20260101T120000Z.txt")
# [('turnstile waiting for editor [1710], kernel mutex owned by kernel_task [0]', 10), ...]
```

When a Mac answers nobody for about a minute and a half, its kernel ends it on purpose, and the report shows only what happened to run at that moment. A standstill that passes says more. `watch()` asks three small things every 10 seconds (a file made safe on the disk, a program started, a user's name looked up), and calls you once when one of them has had no answer for 30 seconds, or when the watcher itself got no turn for that long. `picture()` then lets macOS's `spindump` write down what every program waits for. It needs root, and by default asks `sudo -n`. `held_up()` reads the owners of the locks out of it. `taken_at()` says when it really began, because in a complete standstill `spindump` itself has to wait too. A picture holds the paths of running programs, so keep it private.

## The adb server's log under a size

```bash
claude-ops adb-log                          # cut the log over 100 MB, its last 5 MB kept in <log>.1
claude-ops adb-log --max 50 --keep 2 --json
```

The adb server appends to one log file for as long as it runs, and a new server appends to the same
file, so the log only grows. A server that keeps retrying a device it cannot reach writes a few lines a
second. Because the server opens the log for appending, the file can be emptied while the server runs,
and its next lines start at the top. `adb-log` keeps the log's end in `<log>.1` and then empties the log.
It finds the log where adb does (`ANDROID_ADB_LOG_PATH`, else `adb.<uid>.log` in `TMPDIR` or `/tmp`), or
takes `--path`.

The same cut works on any log a program holds open for appending:

```bash
claude-ops log-cap /path/to/app.log /path/to/worker.log --max 10 --keep 2   # each one over 10 MB keeps its last 2 MB
```

```python
from claude_ops.log_cap import cap
r = cap("/path/to/app.log", max_bytes=10 * 2**20, keep_bytes=2 * 2**20)   # r.cut, r.bytes, r.kept, r.kept_bytes
```

A program that writes at its own offset instead (a file opened without `O_APPEND`) would leave a hole of zero
bytes at the top after the cut, so use it only on logs opened for appending.

### How a long command ended

A chat that waited for a long command opens its log, searches it for what failed, and reads its last lines. `log-end` gives those lines at once, at most 30 of them, short enough to put into the message that wakes the chat:

```bash
claude-ops log-end /path/to/run.log
```

```python
from claude_ops import log_end
end = log_end.read("/path/to/run.log", start=size_before_the_run)   # end.lines, end.how ("exit 1"), end.total, end.hidden
```

It shows the first lines that report a failure and then the last lines, and says how many are left out between them. When there is not room for all of them, the last lines get what the failures and the very last line leave. `end.how` is the exit or the signal that `claude-ops detach` writes at the end of its log. A line that shows a password or a key is left out, as `claude-ops secret-lines` finds it, so one with no name beside it can stay.

## One heavy job at a time

```bash
claude-ops heavy my-chat "android build" -- ./gradlew assembleDebug   # waits its turn, runs under a cap
claude-ops heavy my-chat "render" --max-hold 30 --notify -- ./render.sh
claude-ops heavy status                                              # the machine, the slot, the queue
claude-ops heavy status --json                                       # the same as data, with each waiter's reason kinds
claude-ops heavy my-chat "scores" --max-wait 0 -- ./scores.sh        # now or not at all; exit 75 when it did not run
claude-ops heavy hold ci "tests" --pid $$ --max-wait 300             # a CI step's slot; exit 3 gate, 4 another job
```

Chats on one machine share one slot for builds, emulators, renders, crawls and big scans. A job
waits until the machine has memory and disk to spare and it is its chat's turn (round robin across
chats). Swap over `HEAVY_MAX_SWAP_GB` (14) holds a job only while the free disk is under
`HEAVY_SWAP_DISK_FACTOR` (3) times the swap in use, and under `HEAVY_MIN_DISK_GB` (20) free always
holds. Both are measured in gigabytes rather than as a share of the volume, because what a job writes
does not grow with the disk it writes to. A held job says a new waiting line only when a kind of reason comes or goes, and after an hour it says what holds it, in the gate's words. A job that memory holds and that declared no need is told how to declare one, in its first waiting line about memory and in that note, with the peak of the last run of its name that exited 0. With `HEAVY_LOG` set, every line a job says is also a line in that one file, with the date, the time and the pid. A job that knows its size declares it with `--need-gb` or `HEAVY_NEED_GB` (between 0.5 GB and the cap), and the gate asks that much free memory instead of `HEAVY_MIN_FREE_GB` (6). A run that peaks more than a quarter over its need says so, and the next run of that name asks for that peak until a run stays within its need. Then it runs in its own process group under a memory cap (`HEAVY_MAX_GB`, 8), which also counts and ends a process the job starts in a group or session of its own (a build tool's worker). What the job leaves running when it exits is named and ended before the slot is free, unless `HEAVY_KEEP_STRAYS` keeps it (`1` for all of it, or program names such as `adb,watchman`). It gives the
slot up after its turn (`HEAVY_TURN_MIN`, 60) while it keeps running. A CI runner can `hold` the slot
for a job's worker and `release` it. `--notify` runs `HEAVY_NOTIFY` with the chat's name and a line
saying how the job ended and what it took. A job that fails the same way three times in a row
(over the cap, at its `--max-hold`, or with one exit code) says so, and `status` lists it, so a
caller that retries a failing job is noticed. `HEAVY_HOOK` names a command told when a job is
asked, admitted, released or withdrawn, for a machine whose other work is queued somewhere else.
A running job whose resident size falls under a quarter of its resident peak while swap grows says it
was swapped out, once, and the hook is told `swapped` (`HEAVY_SWAPPED_SHARE`, `HEAVY_SWAPPED_MIN_GB`).
`status --json` gives the holder's `resident_gb`, `peak_resident_gb` and `swapped_out`.
With `HEAVY_HOOK_LOG` set, every call that failed is a line in that file. With `HEAVY_SELF_QUEUED` set to program names (a test runner, a deploy script), a job whose command runs one, as a word, in an inline script or in the text of a script it names (its comment lines left out), is refused with exit 2, since a program that waits in a queue of its own would hold the slot while it waits there. `claude-ops detach` runs it in the background instead.
Every caller must share `HEAVY_DIR`. macOS only.

## Start chats inside tmux

```bash
claude-ops chat new build --cwd ~/code/app --trust     # starts "claude -n build" in tmux session claude-build
claude-ops chat show build                             # opens it in an iTerm2 window (tmux -CC)
claude-ops chat end build                              # detaches iTerm2 first, then stops the session
claude-ops chat list
```

A chat in tmux keeps running when its window closes, and other tools can reach it by its tmux name from the first second. A few things I learned while building this.

- The first run in a new folder stops at "Do you trust the files in this folder?". That prompt lists "No, exit" first with the cursor on it, so pressing Enter would close the chat. With `--trust`, claude-ops waits until the screen is still, moves to "Yes, I trust this folder", checks that the cursor is really there, and only then presses Enter.
- If the chat stops at another prompt (sign in, permission mode), `chat new` says which one and how to answer it, instead of waiting until it times out.
- The chat's transcript file appears with the first message, not at launch, so a new chat with no transcript is normal.
- `chat end` detaches iTerm2 before stopping the session, because stopping a session iTerm2 is still attached to leaves an empty window behind.
- Claude Code names its process after its version, so tmux reports the running command as something like `2.1.286`. claude-ops counts that as Claude Code.

## Keep chats current, give them worktrees, move them

These are Python modules, for a script or a scheduler that looks after many chats.

- `claude_ops.config` reads the Claude Code version that is installed and the version each running chat runs, and fingerprints the settings, MCP servers, plugins and CLAUDE.md files a chat loads at start. A fingerprint, because Claude Code rewrites `~/.claude.json` many times an hour.
- `claude_ops.instruction_history` says what changed in those files, not only that they changed. `record(paths)` keeps one copy per distinct content and notes which content each file had from its modification time, and `changes_since(paths, when)` with `summary(changes)` gives the file, the section headings the change is under, the lines added and removed, and the lines themselves while they are few (20 lines and 6000 characters across one summary), else a command that prints the rest: `claude-ops instructions diff <file> <copy>`. Copies are shared by every chat, kept in `~/.local/state/claude-ops/instructions` (or `CLAUDE_OPS_INSTRUCTIONS_STORE`), and `prune(keep_since)` drops what no chat that read the files at or after that time can ask for.
- `claude_ops.update` says whether a chat may be touched (no command or background agent running under it, its turn ended, nobody typing into it, nothing asked on its screen) and restarts a chat as the same conversation, with the flags and permission mode it had: in its iTerm2 tab, inside its own tmux pane, or from an iTerm2 tab into tmux shown in that same tab. It ends the process with SIGTERM, never /exit, which can open a dialog, and never opens a new window.
- `update.login_lost(screen)` reads the line with which a Claude Code whose login stopped working answers every message ("Login expired · Please run /login"), so a supervisor can hold its messages instead of pasting them into a chat that refuses them; `update.signed_out(screen)` also counts a Remote Control lost for another reason; and `update.remote_control_state(transcript)` reads what the conversation's own system records last said about Remote Control (active, off, disconnected or unavailable), from the end of the transcript, without counting the same words in the conversation's text. A caller that reads it again and again keeps `update.line_end(transcript)` from the read whose answer it kept and passes it back as `since_byte`. Only what was written after that byte is then read, and the answer is `unchanged` when nothing there says otherwise.
- `claude_ops.worktree` gives a chat its own git worktree outside the repo, on `chat/<name>`, with the main checkout's local-only files and memory linked in. A folder is reused only by its own branch.
- `claude_ops.paths.project_names(folder)` gives every name Claude Code has used for a folder's project folder, newest first, because the spelling changed over its versions (my_app is stored as both `-...-my_app` and `-...-my-app`). `paths.conversation_folder(cwd, transcript_path)` finds the folder a conversation is stored under from its transcript's path, so a hook started in a subfolder still names the right one.
- `claude_ops.paths.memory_folder(cwd)` gives the folder Claude Code keeps auto memory in for a conversation started in `cwd`. Every worktree and subfolder of a git repository shares the main checkout's (`paths.repository_root`), and a folder in no repository has its own. It reads `.git` and `commondir` rather than running git, so a removed worktree answers from its own path.
- `claude_ops.move` moves a conversation's files to another project folder so `claude --resume` finds it there. Every copy is checked before an original leaves, and the originals are kept.
- `chat.claude_command` and `chat.resume_command` build the start and resume lines for a named chat with Remote Control. The permission mode is an argument with no default. `mcp_config` gives the chat only the MCP servers in a file of its own (`--strict-mcp-config --mcp-config <file>`). A restart keeps both flags, and `update.resume_line(..., mcp_config=...)` gives a running chat a file, or with False every server again, at its next restart.
- `claude_ops.kept_rules` keeps long CLAUDE.md files loaded when a conversation is compacted. Claude Code reads them anew each time and writes them to the prompt cache again. `kept_rules.keep(files, folder)` writes a copy that `claude_command(..., kept=...)` puts into the system prompt, which stays cached and is shared by every session of one model. A small hook, named in the settings file it writes, gives helpers the text too, those of a workflow's script included, and adds after a compaction the lines that changed since the start. Give a running conversation this line only with a compaction right after it, because it has the text from then on (`kept_rules.loaded`). After a change that is too long for the hook, the next start gets a new copy, and `kept_rules.fits` says which sessions need one. A running session then gets the changed lines in one file, or the new text whole when the list of changes would be longer, and the hook refuses calls that change something until the conversation shows that file. Tools and command lines that only read are not refused, nor are the tools named in `ways_out`, with which a session asks for a new start. A missing copy stops the start with an error.
- `claude_ops.hooks.rule_at_act` is a hook that puts a rule in front of a session right before the act that needs it, so a session can start with few rules and still gets each one in time. A JSON file names the moments, such as a push or a changed file, and the rules each one brings. The call is refused once with the whole text and passes when it is sent again. After a compaction the rules come again. `--whole` names a file with all rules, which a session is told to read when the settings are broken. `python3 -P -m claude_ops.hooks.rule_at_act --config FILE --whole ALL-RULES --check` names rules that no moment brings.
- `claude_ops.hooks.guide_count` is a hook that counts whether a session was shown a whole guide before an act that needs it. It never refuses a call and prints nothing. The moments are those of `rule_at_act`, each may have an `unless`, and the rules file maps each guide to `{"file": path}`. A guide is whole when every one of its lines was shown since the last compaction, on the branch of the conversation that goes on, for example in one or several reads. A search that shows a few lines is not enough. Each act of a described kind adds a line for each guide to `guide-count.jsonl` beside the log of `rule_at_act`. The line holds the title of the session when it has one, and never the command, a path or any text of the conversation. `python3 -P -m claude_ops.hooks.guide_count --sum` prints the totals for each guide, and `--config FILE --check` says what is wrong in the settings.
- `claude_ops.hooks.first_edit_flows` holds two flows for the first edit of a file git tracks, run by `claude_ops.hooks.flows`. `history` shows the session the commits that last changed the edited lines, following renames. `claim` holds the edit once, in the repositories you name, until the conversation holds a call of your claim tool for the file. The module's own text has the settings.
- `claude_ops.hooks.standing_text` is a hook for SessionStart and UserPromptSubmit that keeps the text of one file in front of every session, also after a compaction. It adds the whole text word for word when a session begins and after each compaction, and in a running session at its next turn. It looks into the transcript whether the text arrived, adds it again when it did not, and adds a changed file once. It adds nothing in the middle of a turn, and after two tries that did not arrive it writes a fault and is silent until the next compaction. A text longer than one hook may add goes in parts of whole sections, one command with `--part N --of M` for each, and `--check` says how many it needs. `--quiet S` adds nothing until S seconds after a person's last message, `--sent REGEX` names the messages of a program, and `--kept FOLDER` leaves out a session whose kept rules hold the text. `--arrived TRANSCRIPT` prints what a session has and since when. A fault stops nothing and goes to `faults.log` in its state folder.
- `claude_ops.touch` keeps a closed conversation in Anthropic's prompt cache, so that opening it later reads it instead of writing it again whole. `touch.touch(resume_command, folder)` starts Claude Code with the line that would open the conversation, as a copy that is not kept, and ends it as soon as the answer begins. It says how much was read and how much was written (`found_nothing` is true when the conversation was not cached any more). The conversation's file does not change, and no hook and no MCP server runs. A caller looks at the time of the last answer first, because a touch after the cache has run out, or on another account, pays for everything.

Every function that starts a process takes `env`, for callers that build their child environment themselves.

## Wake a chat when something new happens

This is for a job that should bring a chat in to look at something (new issues on a repo, a particular email, a failed build) instead of sending you a notification. A scheduler (launchd, cron or systemd) runs a small script every few minutes, and the script sends one prompt into the chat only when there is something new.

```python
from pathlib import Path
from claude_ops.watch import State, lock, run_source

with lock(Path("/tmp/repo-watch.lock")) as got:
    if got:
        state = State(Path.home() / ".local/state/repo-watch/state.json")
        run_source(state, "issues", fetch=list_issue_ids,
                   describe=lambda new: f"[repo-watch] {len(new)} new issue(s). Please read them and tell me what you think.",
                   target="my-chat")
```

`run_source` handles the parts that went wrong for me in earlier versions.

- The first run records what is already there and sends nothing.
- Items are marked as seen only after the send succeeded. If the chat is closed, the same items are offered again on the next run.
- A source that fails several runs in a row (an expired token, for example) sends one alert into the chat instead of going quiet.
- The lock stops two runs from sending the same thing.

A job that fires on a calendar (a Friday reminder, a monthly payment) has no source to read, so `remind` takes the period instead. The scheduler can fire it twice in a period, in case the chat is closed or the machine sleeps, and the first shot that is handed over ends the period.

```python
from claude_ops.watch import remind

result = remind(Path.home() / ".local/state/rent/state.json", "2026-11", "Please pay the rent.", "my-chat")
```

The message opens with its period, so a queue that joins identical open messages keeps a new month apart from last month's. The result is "sent", "already-done" or what the send said instead, which belongs in the job's log.

A reminder about something that has to be done, such as a payment, should not end when it is delivered, because a delivered reminder says nothing about whether the payment was made. `remind_until_confirmed` keeps the period open and asks again every two days (`every_s`) until `confirm` records it with its evidence. One state file holds many keys, so a whole list of payments can share it.

```python
from claude_ops.watch import confirm, remind_until_confirmed

state = Path.home() / ".local/state/payments.json"
remind_until_confirmed(state, "rent", "2026-11", "Please pay the rent.", "my-chat")
# later, when the person says it is paid or a bank notice shows it
confirm(state, "rent", "2026-11", "bank notice of 2 Nov, 950.00")
```

The result is "confirmed", "waiting", "sent" or what the send said instead. `confirm` refuses an empty evidence, and `confirmation` reads the record back.

To index a mailbox without keeping a copy of it, `claude_ops.mail_facts.facts_of` turns one message into references: the people, the organisations, the amounts, the topics and the message's place, and never its text. `matches(record, "example")` then finds every receipt, failed payment and card decline that names a company, from the records alone. Pass the start of the body as the preview when a snippet is too short to name the company, and list the companies you care about in `known=` so a bank's notice that names one only in its text is found too.

For a mailbox, `claude_ops.gmail.Mailbox` answers the search with the token file and OAuth client file a Google sign-in leaves on disk, so the job needs no browser and no Google client library:

```python
from claude_ops.gmail import Mailbox

box = Mailbox("/path/to/token.json", "/path/to/credentials.json")
fetch = lambda: [m["id"] for m in box.search('in:anywhere -in:spam from:billing@example.org newer_than:14d')]
```

Gmail's default search leaves out Trash and gives no sign of it, so a message someone deleted before the next run is never seen. A search that must not miss a message starts with `in:anywhere -in:spam`.

`box.message(id)` then gives a match's headers, labels, snippet and internalDate (Gmail's arrival time, for a watcher that checkpoints by when a message arrived), and `box.body(id)` the message text itself, the first text/plain part, or the HTML part with its tags stripped, for a watcher that has to read the body and not only match on it.

A request Google fails (a 5xx) or asks to slow down (a 429) is asked again up to three times in all, with a short wait between tries. After that it raises `GmailError`, with Google's words and `status`. Its `needs_sign_in` is true only for a refused sign-in (a 401, or `invalid_grant` from the token exchange), so a job can tell a person to sign in again only when that is what would help.

The `chat-watcher` skill explains the full pattern to Claude, including the launchd file.

## Answer an email thread without the usual faults

`claude-ops email-reply` builds the reply to a Gmail thread and shows it. It sends nothing unless it is given `--send`. Three faults make a hand-built reply go wrong without any sign in the sender's own mailbox. A body written with bare line feeds reaches Outlook and Exchange as one long paragraph. A reply made against an older message, or against the sender's own last message, makes a thread that talks to itself. A reply with only the reply headers reads as a new message. The command takes the newest message of the thread that is not a draft, refuses when that message was sent from the mailbox itself, and builds a plain-text reply with CRLF line breaks, the subject encoded as RFC 2047, `In-Reply-To` and `References` set from the message it answers, and an attribution line with a quote of it.

```bash
claude-ops email-reply --token-file token.json --client-file credentials.json \
    --thread 18c2f00000000000 --body-file reply.txt          # shows the reply, sends nothing
claude-ops email-reply ... --send                            # sends it, reads it back and checks it
```

The body comes from a file and not from an argument, because an apostrophe inside a shell argument is a parse failure that lands far from its cause. After `--send` the message is read back from Gmail, and the command prints `VERIFIED` only when the decoded body has CRLF and no bare line feed, the message is labelled SENT in the same thread, `In-Reply-To` is the message that was answered and the recipient is its sender. A send that fails one of those exits 1 and lists what is wrong. The token needs the gmail.readonly scope to show a reply and gmail.send to send one. In Python, `claude_ops.mail_reply.reply(box, thread_id, body, send=False)` does the same with a `Mailbox`, and `Mailbox.thread`, `raw`, `raw_labels` and `send` are the calls under it.

## Add an event to a Google calendar

`claude_ops.gcal.Calendar` puts an event on a calendar from a job and reads it back by its id. It takes the same two files as the mailbox above, so the job needs no browser and no Google client library, and the token needs a scope that can write events:

```python
from claude_ops.gcal import Calendar, last_like_in

cal = Calendar("/path/to/tokens.json", "/path/to/credentials.json", account="work")
event = cal.add("Team lunch", "2031-03-04T13:00", "2031-03-04T14:00", zone="Europe/Paris", location="Cafe")
print(event["link"], event["minutes"], event["already"])
```

The id comes from the title and the times, so a job that runs twice, or a retry after a failed answer whose insert did go through, leaves one event, and `already` says the insert met an event with that id that was already there. An event a person has deleted stays deleted, and `add` raises `NotConfirmed` naming its status, unless it is called with `revive=True`, for a job that knows the person asked for it again. `cal.can_write()` says whether the token's scopes, as Google reports them, let it add events at all. When the calendar holds something else under that id, for example an event a person has renamed or moved, `add` raises `NotConfirmed` and names the fields.

`account` picks an entry from a token file that holds several accounts. `cal.last_like("lunch")` gives the newest earlier event matching some words, with its length in `minutes`, and `last_like_in({"work": cal, "home": other}, "lunch")` also says which account holds it, for a job that takes the calendar or the length from how the same thing went last time.

## Run something at a weekday time in a time zone

`claude_ops.cron` reads a cron schedule in a named zone, so a loop that already runs every minute
can decide itself what is due instead of keeping one launchd plist or crontab line per job.

```python
from claude_ops import cron
when = cron.due("0 10 * * sat", last_run, now, zone="Europe/Berlin")   # None, or the time it names
```

The wall time stays the same across a clock change: Saturday 10:00 in Berlin is 09:00 UTC in
winter and 08:00 UTC in summer. `cron.parse` raises ValueError for a schedule that is not one.

## Move a due date back to a banking day

A payment to another bank is not carried out on a weekend or a bank holiday. An instant payment is not bound
to this. `claude_ops.bank_days` says on which days such a payment is carried out and moves a date back to the
last of them, into the month before when it has to. For Greece that leaves out the national holidays and the
days the European payment system TARGET is closed, such as Good Friday and Easter Monday of the Western Easter.

```python
import datetime
from claude_ops import bank_days
bank_days.last_banking_day(datetime.date(2027, 1, 1), country="GR")   # datetime.date(2026, 12, 31)
```

Greece (`"GR"`) is the only country so far, with its fixed holidays and the four that follow Orthodox Easter,
for the years 1900 to 2099. A holiday that is moved or added for a single year is not known to it.
The functions take a `datetime.date`. A `datetime` is refused, so pass its `.date()` in the time zone you mean.

## End a block of database reads after a time

`claude_ops.bounded.bounded(conn, seconds)` runs a group of reads under a Postgres statement time limit
and gives the connection back exactly as it was. It never loosens a limit the connection already holds,
it writes the old limit back before the block ends, and a read it cancels leaves the caller's
transaction usable, because the block runs inside a savepoint.

```python
from claude_ops.bounded import bounded
try:
    with bounded(conn, 40):                     # a psycopg 3 connection
        rows = conn.execute("SELECT ... FROM a_slow_view").fetchall()
except psycopg.errors.QueryCanceled:
    rows = None                                 # the read was ended; the transaction goes on
```

Postgres counts each statement alone, so twenty reads in a block of 4 seconds can take 80. With
`bounded(conn, 4, whole=True)` all statements of the block together have those seconds, also the ones a
called function sends on the same connection. Such a block ends at most a tenth of its seconds late, and a
quick one sends no statement more than a plain block.

Let the error leave the block, because one caught inside it leaves the savepoint failed. Only
`statement_timeout` is touched, and blocks nest. The package imports nothing, so a connection only
needs a `transaction()` method. The tests that use a real database run when `CLAUDE_OPS_TEST_PG` names a
throwaway one.

## End a program that was told to stop

`claude_ops.stopping.exit_on_stop(within=60)` turns SIGTERM into an ordinary exit, so every `finally` and
`with` runs, and it gives that clean-up a limit.

```python
from claude_ops.stopping import exit_on_stop
exit_on_stop(within=60)             # at the start of main
```

The usual handler, `lambda *_: sys.exit(143)`, can leave a program standing for ever. The signal can land right
after the main thread has taken a lock, for example the one of a database connection, and the clean-up then
waits for a lock that only the waiting thread could release. With a limit the program writes where each thread
stood to standard error and ends with code 1. A healthy clean-up runs whole and the code is 143. A second
SIGTERM does not cut it. A program with a handler of its own calls `end_after(seconds)` there, just before it raises.

## A request sent again is the same request

A caller that gets no answer in time does not know whether its request was carried out. Sent again, the work can be done
twice. `claude_ops.same_ask` gives both sides one key for it. The caller sends the key in the `Idempotency-Key` header
and asks once more with the same key when the answer never came. The server answers a key it has seen with the answer
of the first request, also while that one is still being worked out.

```python
from claude_ops import same_ask

key = same_ask.new_key()                                    # the caller
got = same_ask.once_more(lambda first_at: post(order, same_ask.headers(key, first_at)), timed_out)

ASKS = same_ask.Asks()                                      # the server, one for the process
key, first_at = same_ask.read(request.headers)
ask = ASKS.begin(key, about=(path, body), first_at=first_at)
if not ask.first:
    return ask.wait(60)
with ask:
    ask.answer(place(order))
```

A key that comes back for another request raises `OtherAsk`. `ASKS.state(key)` says "running", "ended" or None for a key
it does not know. The answers are kept in memory for ten minutes, so a server that was restarted knows none of them. The
second send says when the first went out, and a server that has not known every request since then raises `Forgotten`
and carries out nothing, so a restart between the two never does the work twice. Work that must hold across a restart needs the key where the work itself is recorded, such as a unique column.

## Keep a program on one version while its checkout moves

A program that runs from a git checkout loads some modules late. When a deployment moves the checkout in between, a new
module meets old ones and the program fails with `cannot import name ...`, although neither version has a fault.
`claude_ops.one_version.keep`, called first in the package's own `__init__.py`, ends that.

```python
# mypackage/__init__.py
from claude_ops import one_version
one_version.keep("mypackage")        # ["mypackage"], or [] when there is nothing to keep
```

Every module of the package that loads later comes from the commit the checkout was on when the program began, also one
the new version took away. A file that did not change costs one look at its time, and only a changed one asks git. The
next start of the program has the new version. It does nothing in a checkout that is on a branch, because an edit there is
meant to be loaded.

Not covered are files that are no Python modules, and other programs that this one starts. A long-running program
keeps its version until it is restarted, for the modules it loads late too.

## One line of JSON under a length

A job that logs each run as one line of JSON often keeps the line short with a slice,
`json.dumps(record)[:4000]`. The slice cuts the text where the limit falls, so a long line no longer
parses, and its end, usually the reason and the error, is lost. `fit` shortens the content instead and
always returns JSON no longer than the limit:

```python
from claude_ops.json_line import fit
print(fit({"status": "held", "copied": 120, "files": paths, "reason": why}, 4000))
```

Numbers, true, false and null are kept, so counts survive. A list keeps its first entries and ends with
`"(N more left out)"`, a long text keeps its start and says how many characters it left out, and the
fields in `whole` (by default `reason` and `error`) keep their whole value, a list or an object as well as
a text, at any depth (inside a list entry or a nested object too, when the entry holding them is kept). They
are shortened too only when no form that keeps them whole fits with everything else at its shortest, which
happens when they are longer than the limit or fit alone but not beside the rest. An object with more than 40 keys keeps its numbers, flags, nulls and
`whole` fields and its first few other keys, and gains `keys_left_out`, how many keys it left out. A
shortened record gains `shortened_from`, the length of its full text, and a record that already holds
`shortened_from` keeps its own value, so a record shortened twice still gives its first full length.
`indent` and `default` are `json.dumps`' own.

## Check that a shorter answer lost nothing

When a tool's answers are made shorter, `claude_ops.answer_diff` compares the old answer with the new one and lists what is gone.

```python
from claude_ops.answer_diff import missing, unused

dropped = {"meta.took_ms": "nobody reads it"}
reworded = {"There are {n} files in {dir}.": "{dir}: {n} files"}
used = set()
for old, new in situations:  # pairs of strings, as many situations as you have
    assert missing(old, new, dropped, reworded, used) == []
assert unused(used, dropped, reworded) == []  # entries that no situation needed
```

Two JSON objects or lists are compared field by field. Every old value has to be at the same path in the new answer, which may hold more. A path is written `a.b`, an item of the list `a` is `a[]`, and a key that holds a dot or a bracket is `["a.b"]`. A list may be reordered, as long as every old item has a new item of its own that holds all of it.

Anything else is compared as text, as is each string inside JSON. Every old sentence has to be a whole sentence of the new text, in any order. A sentence ends at a line break, or at a `.` or `!` that a blank and a capital letter follow. It goes on after a `?`, a number or a common abbreviation, so `1. Stop the server` is one sentence. An abbreviation it does not know still ends a sentence before a capital letter. When it reports a sentence that is there, a line break in the new answer makes the end clear.

Order is not checked. A line that moved under another heading, a pair `[5, 10]` that became `[10, 5]`, and a repeated line of text that is now there once are not reported.

A dropped path also covers everything under it, and a value there that changed. A reworded template is one sentence. Both sides have the same `{name}` places, with the same values.

## Know when a session finished or stalled

A background agent or a chat you handed work to can stop moving without saying so. A tool call that never returns and a usage limit both look like work in progress. `claude-ops stall` waits on the session's transcript and exits when something happened.

```bash
claude-ops stall ~/.claude/projects/<folder>/<chat id>/subagents/agent-<id>.jsonl
claude-ops stall /path/to/folder --minutes 20 --max-hours 4 --done-file /path/to/folder/DONE
```

It checks once a minute and prints one line when it ends.

| Result | Exit | When |
|---|---|---|
| finished | 0 | the newest message is the assistant's end of turn (for a folder, every transcript in it ended) |
| done | 0 | the done file exists and is not empty |
| gone | 0 | the path was removed |
| error | 1 | the session stopped on an API error, such as a usage limit |
| stalled | 1 | nothing under the path changed for `--minutes` (30 by default) |
| timeout | 2 | it was still changing after `--max-hours` (12 by default) |

Run it as a background command next to the work, and the end of that command tells the session that started it. A stall line says what the session was waiting on, for example a tool call with no result. In Python it is `claude_ops.watch.stall(...)`, which takes the clock and the sleep as arguments, and `stall_check(...)` looks once.

## What each chat, model and piece of work cost, by the hour

```
claude-ops meter keep --days 7
claude-ops meter spent --days 7 --by session_id,model,effort
```

`keep` adds up every quarter of an hour once and stores the sums beside the raw rows, so a question about a month is
answered in a moment. Run it about every hour. It counts each quarter half an hour after its end and once more a day
later, and an interrupted run goes on where it stopped. `spent` adds the quarters up by chat, account, model, effort
level or work item, in dollars at list price and in tokens, and counts the youngest time fresh. A quarter that nobody
counted is named under `uncounted` and never read as zero. In Python, `claude_ops.meter_slots.totals(cuts, by=...)`
takes any moments to cut at, for example the midnights of a week.

## What every Claude model costs, in one table

Prices written into a script go stale without anybody noticing. `model-prices` reads Anthropic's public price page, with no key, and keeps the numbers in one file that every script can ask:

```bash
claude-ops model-prices --update   # read the page now. Once a day is enough
claude-ops model-prices            # the table, how old it is and what changed
```

```python
from claude_ops import model_prices
model_prices.cost("claude-opus-5-6", input=1200, read=90_000, write_1h=3000, output=800)   # one request, in dollars
model_prices.rates("claude-haiku-5-5", prompt=150_000).output                              # its price for long prompts
```

It has the five prices of each model the page names (input, loading the cache for 5 minutes or an hour, reading it again, output) and the steps of a model whose price depends on the length of the prompt. When the page cannot be read or looks different, the old table stays as a whole, and the answer says why and how old it is. A model that is not in it raises `UnknownModel`. An effort level has no price of its own, since it only changes how many tokens are written. Fast mode, batches and a fixed region are not in the table.

Some numbers stand on no price page, for example what a dollar of each model takes from a subscription limit. The same file keeps them, and refuses one that does not say how it is known:

```bash
claude-ops model-prices --keep numbers.json   # {"limit/opus": {"value": 60, "low": 55, "high": 65, "unit": "...", "how": "measured", ...}}
claude-ops model-prices --efforts             # which effort levels each model has in Claude Code, and where it starts
```

`how` is measured, published or calculated. Each number names who found it, on what, its source and its unit, and a measured one also its range and the number of cases. When a new value is outside the range of the last one, it is kept and named, because then the range or the limit was not what you thought. A day without a result (`"value": null` with `why`) keeps the last good number with its own date. In Python these are `model_numbers.keep` and `model_numbers.value`.

## Which model does this job

A cheap model does many small jobs as well as a large one, and a test says whether it did. `pick-worker` gives each job to the worker that costs least on average, and to the next one when the check fails. No model decides in it. Every result changes the next choice, so a model that gets worse at one kind of job loses it after a few failures and gets one job in ten to come back.

```bash
claude-ops pick-worker before card.json --folder copy     # the check has to fail before the work begins, or it proves nothing
claude-ops pick-worker choose card.json                   # the worker, its model and effort, and why, with the numbers
claude-ops pick-worker after card.json --folder copy --worker small --price 0.36   # runs the check and keeps the result
claude-ops pick-worker choose card.json                   # done, or the next worker, who starts in a fresh copy
claude-ops pick-worker show                               # how each worker does in each kind of job
```

A card is one JSON object:

```json
{"id": "job-1", "kind": "small-code", "what": "Round half up in total()", "where": ["shop"], "writes": ["shop/total.py"],
 "from": "4f1c2d9e", "done_when": "A total of 0.5 is 1", "not_allowed": ["a change of the test"],
 "check": {"name": "pytest", "args": ["tests/test_total.py"]}, "tests": ["tests/test_total.py"], "waits": false, "tokens": 900}
```

Your config names the workers, the kinds of jobs and the checks (`python3 -m pydoc claude_ops.pick_worker` has every field). It can keep files and words away from cheap models, ask for a trial with at least half right before a model may write code, and name conditions that you confirm at each call with `--held`. A card can only name a check from your config, never bring a command. Whatever is missing or unknown in a card never goes to a cheap model. A job that only looks something up can be checked as well. The worker writes the exact words and their file as JSON, and `claude-ops pick-worker quotes answer.json docs` says whether they stand there. For code, a changed test or a change outside `writes` is a failed try, even when the check passes. So is a changed file that your config keeps for the strongest worker, whatever the card says. A card that writes a folder in which such a file could lie goes to the strongest worker, and a pattern in `writes` makes the card unclear.

A file that git ignores, such as `.env`, shows in no diff, and the check can read it. `before` therefore keeps a digest of each file that git does not show (from its size and times, the content is never opened), and `after` counts the try as failed when one is new, changed or gone, or when the settings, the hooks or the info folder in `.git` changed. `after` has to run in the folder that `before` saw, which is the top of its checkout, or it keeps no result for a cheap model. The check runs with empty caches for Python, pytest, mypy and ruff in a temporary folder, so a planted cache is not read, and nothing in your folder is deleted. The last worker is not refused. `pydoc` also lists what is not covered.

`choose` only answers. It starts nothing, and you start the worker in whatever way you do that. The result of a job counts as right when its check passes, so `pick-worker to-read` lists the ones that somebody should still read, and `read --wrong` turns one around.

## How much of your limit is used, in tenths of a point

```bash
claude-ops meter limits                      # one reading, kept and printed
claude-ops meter serve --limits-every 90     # the collector keeps one every 90 seconds as well
```

A status line shows whole points of the weekly limit, and one point can be hours of work. Claude Code itself knows tenths, and this asks it with its own request for the usage. That uses no model, so it costs nothing of the limit, and takes about a second. The readings stand in the table `limits` of the meter's store, beside the tokens of each minute, with the account and the time. It reads no sign-in, so only the account Claude Code is signed in to has readings. The request is not documented, so a new version of Claude Code may change it. A reading that fails is said in the collector's log with its reason and never kept as a number.

## What each kind of token costs your weekly limit

```
claude-ops meter fit
```

The subscription's usage meter publishes no formula. This works the weights out from what the meter's store
already holds, the percentage your status lines reported and the tokens Claude Code's telemetry counted (see
`claude-ops meter statusline`, `serve` and `on`). `weights` is in points (1% of the weekly limit) per million
tokens. `weeks` shows, for each week, how far off the weights fitted on earlier weeks were, beside the client's
fixed ratios scaled on the same data. Use the weights only while they are the closer of the two. `weights` is
null until there is enough to fit.

## Two Claude accounts on one Mac

Every Claude Code chat on a Mac reads one login, a keychain item. With two accounts, `claude_ops.accounts` lets a program keep a copy of each account's login and move the chats from one to the other when the one in use runs out, without a browser.

```python
from claude_ops import accounts
login = accounts.read_item(accounts.LIVE_SERVICE, "<mac user>")    # the login in use
accounts.write_item("my-saved-login-a", "<mac user>", login)       # a copy of it
accounts.usage(login["claudeAiOauth"]["accessToken"])              # 5-hour and weekly percent, and resets
accounts.decide("a", {"a": usage_a, "b": usage_b}, now)            # Decision(action="switch", account="b", ...)
accounts.choose("a", {"a": usage_a, "b": usage_b}, now)            # "b", or None
```

- `write_item` passes the login to `security -i` on stdin, so it is never on a command line.
- `decide` says what to do about the account in use, read against every account's usage: `stay`, `switch` to an account with room (its weekly limit under `FLOOR`, 90%, its session limit usable, the one with the most weekly room first), or `pause` until a reset. A block on the session limit alone that resets within `SHORT_WAIT` (an hour) is waited out rather than switched away from, since a switch moves every session; when no account has room, the wait is for the earliest time one has it, and that account is the one to switch to then. The account in use is spent at 98% of either limit, or when a chat hit its limit (`limit_hit(transcript)`, whose kind `decide` takes as `hit`). An account whose usage cannot be read is never chosen.
- `decide(..., holds={"a": accounts.HOLD, "b": accounts.HOLD})` also leaves an account that is held, for a user who slows the sessions down from some share of the weekly limit onwards (`HOLD` is 80%). The account in use is held at or above its share, and the sessions move to the account with the most room among those under their own share, so they move on the first reading after the other account resets instead of waiting for the stop. A held account is never switched to for this, so two held accounts stay put. Without `holds` nothing is held.
- `next_switch("a", usages, now, burn=..., settings={...})` says when `decide` will first say "switch", for a line that tells a person when the sessions move. It gives the moment, the account and whether the moment is an estimate from the pace, or None when the account in use gets its new week first.
- `pace(usages, now, burn=accounts.burn(readings, now))` says whether the weekly room left lasts until the next weekly reset of any account at the present pace, so the sessions are slowed only when it does not. `burn` is the points of weekly share spent per hour across the accounts over the last `BURN_WINDOW` (three hours), from each account's readings and the time each was first read, and a fall is a reset that spends nothing. The room is each account's stop less `PACE_MARGIN` (5 points) less its share, added up, and the answer's `hold` is True when that room is less than the burn times the hours to the soonest reset. It is None, and holds nothing, when the pace or an account's weekly usage is not known. A point is one percent of an account's own week, so accounts with weeks of different sizes are added as if they were equal.
- `level(current, usages, now, holds=..., limits=...)` says how close the sessions are to the end of the weekly room they can still use, in steps, for a user who slows down by fixed shares rather than at a projected pace. It is 0 while another account is under its own share (the one `decide` moves the sessions to at the hold, in `Level.to`), and otherwise 1, 2 or 3 as the room left comes within 25, 10 and 3 points (`LEVELS`). The room left is the points before the weekly stop of the account in use and of every other account still under its own share in `holds` (an account with no share there counts while `decide` still switches to it at that stop), so once every other account is past its hold the levels count the account in use alone.
- A limit scoped to one model stops only that model, and a session on it does not change model by itself, so `model_level(usage, model, now)` gives that limit the same steps as the week: 1, 2 and 3 as it comes within 25, 10 and 3 points of `MODEL_STOP` (90%), and `full` at the stop. `model_for(ladder, usage, now, current=...)` names the model a session should run on, the first of its ladder (the most wanted first) under its own stop. A model the account reports no limit for always has room. A session that left a model goes back only once that limit is `MODEL_BACK` (5) points under the stop or has reset, so a reading that falls by a point moves nothing. The answer is no model when every one is at its stop, which is for the person to decide, and it says so apart from usage that is unknown, where nothing should move. `model_row` finds the limit by the first words of the model's name (`weekly/fable` binds `claude-fable-5-2`, and `weekly/opus-6` does not bind `claude-opus-5-6`), and `same_model` reads an alias or a context suffix as the model.
- `claude_ops.model_switch.switch_model(session, model)` then moves a running session in tmux to that model, by typing `/model` into it. It answers Claude Code's box "Switch model?" only when the box names the wanted model, closes a question about paid credits without accepting it, and puts the default model for new sessions back, which a typed `/model` changes. See below.
- `choose` keeps the earlier rule, any other account usable now (both limits under 98%) when the one in use is spent, soonest first; a caller moves to `decide` by name.
- `renew` renews a saved copy with its refresh token. Never renew the login in use: renewing replaces the refresh token, and the chats holding the old one are signed out.
- When the token endpoint refuses the refresh token itself (OAuth's `invalid_grant`: it expired, was revoked or was already used), `renew` raises `LoginExpired`, with the endpoint's own words in `detail`. No retry brings that login back, so a caller can stop retrying and ask for a new sign-in (`sign_in.SignIn`). Any other refusal comes through as an `HTTPError` with its code, headers and body, since it may pass on a later try.
- Running chats move to the new login by themselves. Their Remote Control sessions do not; send each chat `/remote-control` again. A chat whose Remote Control is still on answers with a menu (its link, "Disconnect this session", "Show QR code", "Continue") that stays open, and takes no message, until a key closes it. `update.rc_menu(screen)` sees it, and `inject.press(target, "Escape")` closes it and leaves Remote Control on.
- The keychain item is not the whole login. Claude Code also names the signed-in account, without any secret, in the `oauthAccount` block of `~/.claude.json`, and `/login` writes both. A switch that writes only the keychain leaves the config naming the old account: Claude Code then records the old account as the owner of every new Remote Control session, and `config.login_digest` does not move. `accounts.read_account(path)` gives the block, `accounts.write_account(path, block, backup=...)` replaces it and nothing else (written beside the file and renamed over it only while the file still holds what was read, since running chats rewrite it every minute or two; an equal block is not written), and `accounts.account_block(profile)` builds one from `accounts.profile(token)` for an account whose block was never kept.
- A chat whose login stopped working stays open and answers every message with "Login expired · Please run /login", and the app that lists Remote Control sessions drops it. `update.login_lost(screen)` reads that answer from the chat's screen, and `update.remote_control_state(transcript)` reads whether the session's Remote Control is active, off, disconnected or unavailable from its own system records, so a supervisor can say so instead of counting the chat as running and its messages as delivered.

A session takes a new model from its input line alone, so a program that moves one types what a person would type:

```python
from claude_ops import model_switch
got = model_switch.switch_model("build", "claude-sonnet-5-6", ready=lambda: turn_ended("build"))
got.done, got.outcome, got.words       # True, "switched", "Set model to Sonnet 5.6 and saved as your default for new sessions"
```

- It types onto an empty input line only, and asks `ready` just before, for what the screen cannot say, such as whether the turn has ended. Hold back whatever else writes to the session while it runs, because the next message can arrive before the box does.
- `outcome` says what was seen: `switched` or `already` when the session runs on the model, `kept`, `credits`, `refused`, `asked` or `other_box` when it does not, `busy`, `unsent` or `own_session` when nothing was typed, and `unanswered` when no answer came in time (50 s) or tmux failed after the command went out, so the session's model is not known.
- The settings file's `model` and `modelSettings` are put back as they were (`kept_defaults`), and every other setting is left as it is found at the end. A default that somebody set to another model meanwhile is left alone. A settings file that cannot be read before the switch stops it (`busy`). One that cannot be read or written after it, in several tries, leaves the outcome as it is and is said in `got.default_lost`, and `put_defaults(before)` tries that part again. To move several sessions at once, hold `kept_defaults()` around all of them and pass `settings=None` to each. It raises `DefaultLost`, with the values in `before`, when it could not put them back.
- `model_box(screen)` reads the box without pressing anything.
- `switch_effort(session, level)` does the same for the effort level (`low`, `medium`, `high`, `xhigh`, `max`), by typing `/effort`. The session may be in the middle of a turn, and then the level counts from its next turn on. On Opus and Sonnet from 5.5, Fable from 5.1 and Haiku 5.5 the cached conversation stays as it is. An older model asks before it reads the whole conversation again, and that question is closed (`asked`). The level Claude Code saves as the default for new sessions is put back.
- `update.effort_now(transcript)` says what level the session is on, from its newest answer or an `/effort` after it, and the last change of it: `typed` and `typed_at` for one made between two turns, `was` for one that shows only between two answers.
- `update.model_now(transcript, since=started)` says what model the session is on, from its newest answer or a `/model` after it, and what the newest `/model` set and when. `model_of` reads answers alone, so right after a switch it still names the model before it. The time tells a model somebody chose in the session from one its start gave it.

A saved copy whose refresh token stopped working needs a new sign-in, but `/login` replaces the login every session uses. `claude_ops.sign_in` signs one account in on the side, in a config folder of its own:

```python
from claude_ops import accounts, sign_in
s = sign_in.SignIn.start("a@example.org")            # runs `claude auth login --claudeai` in a new folder
page = s.url()                                       # the sign-in page; show it where the person is signed in
got = s.wait(timeout=600)                            # SignedIn(login, block, email), once the person allows it
accounts.write_item("my-saved-login-a", "<mac user>", got.login)
```

- The program runs with `CLAUDE_CONFIG_DIR` and `CLAUDE_SECURESTORAGE_CONFIG_DIR` set to that folder, so its login goes to a keychain item named after the folder (`sign_in.side_service(folder)`) and its `oauthAccount` block to the folder's own `.claude.json`. The live item and `~/.claude.json` are never read or written.
- A stand-in `open` comes first on its PATH, so no browser opens. `url()` is the address the program asked to open, with the program's own local listener as the place the page returns to, so the person's Allow on that page completes the sign-in.
- `wait` raises `SignInFailed` when the program fails or nobody allows it in time, and `WrongAccount` when the page was signed in to another account than the email given. Every way out, `cancel()` too, deletes the side item and the folder, so the new login exists only in what `wait` returned. Where it goes next (a saved copy, or the live item when the live login is dead) is the caller's decision.

A Remote Control session keeps the title it was first made with. `claude_ops.remote.set_title` gives it a new one through the sessions API, with the login of the account that owns the session, and reads it back, so no browser has to be signed in to that account:

```python
from claude_ops import accounts, remote
s = remote.remote_session(transcript)                              # {"row", "account"}
login = accounts.login_for(s["account"], [(accounts.LIVE_SERVICE, "<mac user>"), ("my-saved-login-b", "<mac user>")])
remote.set_title(s["row"], "build", login["claudeAiOauth"]["accessToken"])   # {"ok", "title", "changed"}
```

## Skills

```bash
claude-ops install skills            # copies them to ~/.claude/skills
```

| Skill | What it is for |
|---|---|
| claude-ops | running many chats with these tools, and the traps of iTerm2, tmux and transcripts |
| chat-watcher | building a scheduled watcher that wakes one chat, as above |
| mentor | one chat gives another a task with the standard it must meet, then checks the result itself |
| rover | running something that cuts the Mac off its own wifi, then bringing the wifi back |

## Hooks

```bash
claude-ops install hooks             # prints the settings to add
claude-ops install hooks --write     # adds them to ~/.claude/settings.json and keeps a backup
```

The installed hooks run as `claude-ops hook <name>`. To run one through the interpreter instead, write `python3 -P -m claude_ops.hooks.<name>` (Python 3.11 or later). Without `-P`, `python3 -m` puts the session's working folder first on the import path, so a file there named like a module the hook imports would run in its place.

`ask-what-you-need` (Stop hook). I ask my chats to end long reports with a section called "What I need from you". Questions written there as prose were easy to miss, and then they came back in the next report. This hook keeps the turn going when that section asks for something and Claude did not use AskUserQuestion. It answers through `additionalContext`, so the terminal shows it as Stop hook feedback, not as an error. The heading can be changed with `CLAUDE_OPS_ASK_HEADING`. It lets the turn end on any unexpected input, and it never holds the same stop twice. A section that starts with "Nothing" is let through unless it says a question waits for the person ("on your phone", "on your list", "awaiting your answer"; `CLAUDE_OPS_ASK_WAITING` sets the phrase as a regular expression, or `off`). Such a line must name the question's id (8 hexadecimal characters with at least one digit), or it is held once. When `CLAUDE_OPS_ASK_OPEN_COMMAND` names a command that prints the ids of the open questions, a line whose ids are all missing from that output is held once too. A command that is missing, fails, runs longer than 10 seconds or prints no id lets the turn end. A report without headings is read by how its paragraphs open. `CLAUDE_OPS_ASK_DECIDE` is the opening that asks for a decision (for example `You need to decide`), and a line that starts with it is held like the section. `CLAUDE_OPS_ASK_NO_DECISION` is the opening that says nothing is asked (for example `You do not need to do anything`), and it is read like a section that starts with "Nothing". Neither is set at first, and the section is still read when they are.

`context-check` and `context-mark` (PostToolUse and PostCompact hooks). In a long chat, the summary Claude Code writes when the context is full can lose details. These hooks count the tokens written since the last compaction with Anthropic's count_tokens API, and at 85% of the context they tell Claude to write its own structured summary first and then run /compact. They need an Anthropic API key in `~/.claude/anthropic-api-key` (or the file in `CLAUDE_OPS_API_KEY_FILE`). A small chat never calls the API. The limit, the threshold and the /compact prompt are settings, listed at the top of `hooks/context_monitor.py`.

`guide_files` (PreToolUse hook on Skill, and SessionStart hook on compact). Claude Code puts the text of every skill a session opened back after each compaction, for as long as the conversation lives. For a guide to one job that is text the model reads again long after the job. This hook answers the call with the path of the skill's file and asks for the Read tool, because the text of a file does not come back. After a compaction it names those files in one line, so that a job that still goes on can read its guide again. `--keep <skill>` opens a skill as before, which you want for one that holds rules and for a long one that a job needs over many compactions. A skill whose text is made at the call, that runs in a helper, or that brings tools, a model or an effort always opens as before. Run it as `python3 -P -m claude_ops.hooks.guide_files`.

`no-session-links` (PreToolUse hook, on Bash, Write, Edit, MultiEdit and the GitHub MCP tools). Claude Code can be told by its own environment to end each commit with a line that names the session, and a session id is a durable pointer into a private conversation. This hook refuses a tool call that would put a link to a Claude Code session (a `claude.ai/code/` address), a `Claude-Session` trailer or the id of a session transcript on this machine into git, GitHub or a file inside a repository. On a `git commit` it also scans what the commit would record: the staged changes, the tracked changes too for `-a` or when the same command runs `git add`, and the files such an add names, which are not staged yet when the hook runs. It follows `git -C <dir>`, the options before the subcommand and a `cd` earlier in the command, and a refusal names the file and line, never the id. A commit made where the hook cannot see it (inside a script, by `cherry-pick` or `am`) is read at `git push`, which is refused when a commit no remote has yet carries one. Transcripts are read from `~/.claude/projects`, or from `CLAUDE_CONFIG_DIR` when it is set. With `--refuse-coauthor` (off by default, as in `python3 -P -m claude_ops.hooks.no_session_links --refuse-coauthor` or in the `args` of a hook chain step) it also refuses, in the same places as a `Claude-Session` trailer, a line that is a `Co-Authored-By` trailer naming Claude, in any letter case, or any trailer with `noreply@anthropic.com`. A trailer that names another co-author and a sentence that only mentions one go through. On anything unexpected it lets the call through: a broken hook must never stop work. A step that only reads, and hands nothing on, may name an id beside a command that publishes, so reading a log whose folder is named for a session beside a `gh pr view` goes through. Every other step is read, and a line with a step the hook does not know (another program, a function, a shell fed by a pipe) is judged whole. A path that holds an id goes through where it only says where a file is (`gh pr comment 5 -F /tmp/<id>/note.md`), and is refused where it becomes text a reader sees: the output of `ls` or `find` piped into a comment, a variable or a `$(...)` inside a `--body`, or a listing written into the file that is sent or committed. A program the hook does not know may print each word it is given and the folder it runs in, so both count as text, and an error message that goes the same way as the output names its file. A file that is sent is read also when its name comes from a loop, from the output of a command such as `ls`, from `read` or from a default (`${F:-note.md}`), up to 50 values, and a name the line does not show (`mktemp`) is not followed. So is one whose text reaches the command on its standard input, through `<`, `exec <`, a `<(...)`, a `$(cat FILE)` in a here-document, or a pipe from a group, a loop or a program that prints its files (`cat`, `head`, `sort`, `awk` and their like). Which part such a program prints is not known, so the whole file is judged. A file that only a program's own script names (`sed '1r FILE'`) is not followed, nor is what any other program prints.

`public-voice` (PreToolUse hook, on the same tools). Someone who keeps private projects beside public ones has words that must never reach the public side (the names of private projects and machines, internal paths and addresses, personal details). This hook refuses a tool call that would put one into a repository that is public on GitHub. It reads the content of a Write or Edit, a `git commit` or `git tag` message, a `gh pr`, `gh issue`, `gh release`, `gh repo` or `gh api` text, the text a here-document, `echo` or `printf` writes into a file there and the new text a `sed -i` or `perl -i -p` substitution puts in one, what a `git commit` would record and what a `git push` would publish (read the same way `no-session-links` reads them, file names and messages included), and a GitHub MCP call that writes. The words are regular expressions in a JSON file kept outside every repository (`~/.config/claude-ops/public-voice.json`, or the file named in `CLAUDE_OPS_PUBLIC_VOICE_CONFIG`). The module docstring in `hooks/public_voice.py` describes its keys, among them words allowed only in the user's own personal repositories and lists another program keeps in its own file. Without that file nothing is refused. Facts that must not even stand in a refusal, such as a birth date, go into `hidden_terms`. For them the refusal names the place and not the words, and `--terms` leaves them out. `python3 -P -m claude_ops.hooks.public_voice --terms` prints the list for a CI check that reads it from a secret. Visibility is asked with `gh repo view`, only when a term matched, and cached for six hours.

`protected-checkouts` (PreToolUse hook, on Bash, Write, Edit, MultiEdit and NotebookEdit). Some folders are production checkouts that only a deploy step should move: a service runs from them, and the deploy moves them to a new commit only after its tests passed, then restarts what changed. This hook refuses a git command that would change one by hand (checkout, reset, pull, merge, commit and the rest, reached by `cd`, `git -C` or `--work-tree`, with the folder named directly or through a variable the same line assigned), a `git worktree remove` or `move` of one, and a write or edit of a file inside one. Reading stays allowed (log, show, status, diff, fetch, `stash list`), and so does `git worktree add` of a new folder. The folders are regular expressions in `~/.config/claude-ops/protected-checkouts.json` (`{"patterns": ["/worktrees/[^/]+-live(/|$)"]}`, or the file named in `CLAUDE_OPS_PROTECTED_CHECKOUTS_CONFIG`), or `--pattern` when run as `python3 -P -m claude_ops.hooks.protected_checkouts`. Without patterns nothing is refused. A command that starts a shell script runs what stands in the file, which the hook does not see on the line. With `"scripts": {"mode": "refuse"}` in the file it reads such a script as if its lines had been typed (up to 64 KB, one level deep, also behind `claude-ops detach --`). A Python file and a script that `xargs` starts are not read. `"mode": "count"` tries this out first. It refuses nothing and writes the time and the script's path into a log for each script it would refuse, or could not read.

`merge-gate` (PreToolUse hook, on Bash and the GitHub MCP server's `merge_pull_request`). Some repositories merge only through a ship script, which runs the whole suite on the branch rebased onto the newest main branch, under a lock, before it merges. This hook refuses a session's own merge in one of them: `claude-ops merge`, `gh pr merge` (with `--repo`, or run in a clone of it), `gh api -X PUT repos/<owner>/<name>/pulls/<n>/merge`, and the MCP server's merge. The ship script runs its merge from its own process, not as a session's tool call, so it goes through. The repositories are in `~/.config/claude-ops/merge-gate.json` (`{"repositories": ["example-org/service"], "message": "Ship it with tools/ship.sh."}`, or the file named in `CLAUDE_OPS_MERGE_GATE_CONFIG`), or `--repo` when run as `python3 -P -m claude_ops.hooks.merge_gate`. Without repositories nothing is refused.
The same file may hold an `approval` list, for repositories whose pull requests merge by hand once someone approved the head being merged (`{"approval": {"repositories": ["example-org/library"], "command": ["approved"], "message": "Ask the reviewer."}}`). For a merge in one of them the hook reads the pull request's head from GitHub when the call is made and runs the command with the repository, the number and that sha. Exit 0 lets the merge through. Anything else refuses it with the command's last line, and so does a command that fails, does not answer within `timeout` seconds (20), a head GitHub does not give, or a merge whose number the hook cannot read. A merge that would take a later head is refused there too (`gh pr merge --auto`, `claude-ops merge --follow-head`, and GraphQL's `enablePullRequestAutoMerge` in any repository while the list is set), and so is a command the hook cannot read that names `merge` and a listed repository.

`guarded-labels` (PreToolUse hook, on Bash and the GitHub MCP tools). Some labels change what a tool does with a pull request, such as one that sends it ahead of a merge queue. Every session on a machine usually signs in to GitHub as the same account, so any of them can add such a label. This hook refuses a session's own addition of a guarded label unless the rule names that session: `gh pr edit` or `gh issue edit` with `--add-label`, `gh pr create` or `gh issue create` with `--label`, a `gh api` write to an issue's labels whose fields or JSON name it, and a GitHub MCP call whose `labels` name it. A program that adds the label from its own process, after its own check of who asks, goes through. Taking a label off is never refused. The rules are in `~/.config/claude-ops/guarded-labels.json` (`{"rules": [{"repositories": ["example-org/service"], "labels": ["queue:first"], "sessions": ["<session id>"], "message": "Ask the release session."}]}`, or the file named in `CLAUDE_OPS_GUARDED_LABELS_CONFIG`, or `--config` when run as `python3 -P -m claude_ops.hooks.guarded_labels`). A rule with no sessions refuses every session, and one with no repositories applies to every repository. Without rules nothing is refused.

`mail-guard` (PreToolUse hook, on the mail tools it is configured for). A session that can send mail can send it anywhere, and a sent message cannot be taken back, while a person reads a draft before it goes. This hook lets a draft through and logs it, and lets a send through only when a rule allows it (the account, the thread and every recipient in To, Cc and Bcc match one rule) or when an unused, unexpired approval record for exactly that message (account, recipients, thread and a hash of the body) is in the approvals folder, which it then marks used. A record that lists `attachments` (`[{"name": ..., "sha256": ...}]`) also approves exactly those files, so the hook reads each file the send attaches and refuses a different number of files, a file whose contents are not an approved one, or a file it cannot read or that is not named by an absolute path. Order and file names do not count, contents do, and a record without the field leaves attachments alone. Whatever the person approves with writes those records. The session runs as the same user, so it could write a record itself. With a `verify` command in the configuration the hook never reads the folder and asks that command about the exact message (the account, the recipients, the thread, the hash of the body, every attached file with its hash, and under `arguments` every other argument of the send as the tool gets it, such as the subject or whether the body is HTML, as JSON on its standard input), and only exit 0 with `allow` as the first line lets the send through. A send or a draft with a line break in an address, the subject or another argument that becomes a header is refused before any rule or approval, because a tool that writes it as it is would start a new header there, a hidden recipient included, which nobody sees when they read the draft. Every other control character but a tab is refused with it. A call of a send tool that the hook cannot read is refused too. Anything else is refused with the reason. `"mode": "observe"` logs what it would refuse and refuses nothing, to try a rule set first. The tools, rules, folder and log are in `~/.config/claude-ops/mail-guard.json` (or the file named in `CLAUDE_OPS_MAIL_GUARD_CONFIG`, or `--config` when run as `python3 -P -m claude_ops.hooks.mail_guard`). Without a configuration nothing is checked.

`permission-request` (PermissionRequest hook). Claude Code raises a permission prompt before a tool call it will not run unasked, and the prompt waits in the terminal. A session that runs while nobody sits at that terminal stops there until someone walks over, and this happens for some calls even in bypassPermissions mode. This hook answers every prompt at once. It first asks the configured `verify` command, with the request on its standard input, and the call runs only when `verify` exits 0 with `allow` as its first line. Anything else is declined, and the configured `forward` command is started so it can ask the person wherever they are. The hook waits for it only as long as its own time limit allows, and tells the session what forward did: the call was sent to the person (forward exited 0), it could not be sent (any other exit, with the last line of forward's output as the reason), or it was still being sent when the hook had to answer, in which case forward finishes on its own. In every case the session is told to carry on with other work. When they approve, the session is told to run the call again and `verify` says yes. The approval is never read from a place the session could write, such as a file, because the session runs as the same user and would approve its own prompt, so `verify` should ask something only the person can change. Each prompt is one line in the log, with what forward did. The configuration is a JSON file named by `CLAUDE_OPS_PERMISSION_REQUEST_CONFIG` (`--config` when run as a module) with `log`, `verify`, `forward`, an optional `message` and an optional `timeout`, which should equal the time limit the settings file gives the hook (30 seconds when it is not set). With no readable configuration it says nothing, and Claude Code shows its own prompt.

`held-worktrees` (PreToolUse hook, on Bash). Some tools work on a branch in the background for a long time, such as a ship queue that waits its turn, rebases the branch, tests it and puts it back as it recorded it when a batch fails. A session's rebase, reset, amend, push or branch switch in that worktree meanwhile is undone by the put-back. This hook refuses those while the process holding the worktree is alive. The tool writes a file named after its pid, listing the worktrees it holds, into a folder named in `~/.config/claude-ops/held-worktrees.json` (`{"holders": "/tmp/ship.lock.worktrees", "message": "..."}`, or `CLAUDE_OPS_HELD_WORKTREES_CONFIG`, or `--holders` when run as `python3 -P -m claude_ops.hooks.held_worktrees`). A file whose process is gone holds nothing, and a plain commit on top and every read stay allowed. A run the tool already started does not include that commit, so it stays on the branch and needs its own change afterwards. A tool that reads the worktree itself while it runs (to build a tree of its own from the worktree's HEAD, say) is misled by such a commit too, so `"commits": "refuse"` in the file (or `--commits refuse`) refuses a plain commit in a held worktree as well, and its refusal omits the sentence that says a commit on top is kept. Any other value keeps the default, `"allow"`.

`conflict-markers` (PreToolUse hook, on Bash). A rebase, merge or cherry-pick that stops on a conflict writes marker lines into the file (`<<<<<<< `, a line of seven `=` signs, `>>>>>>> `, and `||||||| ` with the diff3 style). git refuses to continue while the file is unmerged, but a `git add` of the file as it is marks it merged, and the next `git rebase --continue` or `git commit` records the markers as content. This hook refuses a `git add` whose files hold such a line (the tracked changes and the untracked files it names, read from the working tree), a `git commit` that would record one (read as `no-session-links` reads a commit), and a `git rebase --continue`, `git merge --continue`, `git cherry-pick --continue`, `git revert --continue` or `git am --continue` while one is staged. A marker inside a line is text, and a line of eight or more `=` signs is a rule. A refusal names the file and line, and on anything unexpected the call goes through. A line that settles the file first and stages it after goes through, and one that stages it first does not. When what the file will hold is known (`git checkout --ours`, `claude-ops union`, a copy of a file that holds no marker) the same line may commit it too. After a `sed -i` or a script that names the markers it may only stage it, since what such an edit leaves is known once it has run, and the commit goes in the next command. A check of the file on the same line lets the commit go along when its failure stops the line, as in `! grep -qE '^(<<<<<<<|=======|>>>>>>>)' FILE && git add FILE && git commit -m "..."`: it names the file, finds every kind of marker line, and is joined by `&&` all the way to the commit. `git diff --check` joined the same way counts for each file whose marker lines git names. Its pattern may hold the start of the line, groups, bars, classes, a number as a count, the three signs and a space, which every grep reads the same way, and any other pattern is not believed. A check that prints a count, or one with a `;` or a newline after it, does not stop the commit and is not believed.

`kept-out` (PreToolUse hook, on Bash, Write, Edit, MultiEdit and NotebookEdit). Some files are read again by every later session, such as the instructions, the skills and a session's memory notes, so a line written there is a standing instruction. A path into a folder of throwaway scripts named in one makes that folder something every later session runs, and a scan of those files finds the line only after it is saved. This hook refuses the write itself when its new text matches a rule's pattern in a file the rule covers: the content of a Write, the new text of an Edit, each edit of a MultiEdit, the new cell of a NotebookEdit, and text a Bash command writes into the file (a here-document, `echo` or `printf` redirected, or piped into `tee`, and the new text of a `sed -i` or `perl -i -p` substitution). Only the new text is read, so an edit that leaves an old line alone goes through. A rule's `files` are globs on the absolute path (`*` stays inside one folder, `**/` is any number of folders, `~` is the home folder), checked against the path and against the real path with links followed, its `text` is a regular expression whose first group is the name `allow` may let through, and its `message` is added to the refusal. The rules are in `~/.config/claude-ops/kept-out.json` (`{"rules": [{"files": ["~/notes/*.md"], "text": "~/scratch/([A-Za-z0-9_.-]+)", "message": "Name the script by what it does."}]}`, or the file named in `CLAUDE_OPS_KEPT_OUT_CONFIG`, or `--config` when run as `python3 -P -m claude_ops.hooks.kept_out`). Without rules nothing is refused, and on anything unexpected the call goes through.

`raise-gate` (Stop hook). A session that uses tools it did not write is the only witness to their faults, and the cost of reporting one lands on that session while the benefit lands on everyone else. This hook keeps the turn going when a call to a watched tool failed since the user last spoke and the final message has no line that starts with its heading (default `Raised upstream`) and names an item id or says `none` with a reason. With `"openings": ["I raised"]` in its file a sentence counts as well, such as `I raised 5e186818 about it` or `I raised nothing, because the refusal was right`. The watched tools, the programs, the output shapes that count for a command and the shapes that never count are in its JSON file (`--config`, else `CLAUDE_OPS_RAISE_GATE_CONFIG`, else `~/.config/claude-ops/raise-gate.json`), and without one it holds nothing. With `raised_command` it asks a command of yours what the session recorded in this turn, and an item or a note that names the failed tool and says what went wrong counts, with no line in the message. The text that holds a turn says for each failed tool how often it was called, such as `open: 20 calls, 1 failed since the last user record`. That record is the newest one that is not a tool result, and Claude Code can write one itself in the middle of a turn, so earlier calls of the turn can be missing from the count. It fails open and does not loop.

`clock-ahead` (PreToolUse hook, on Bash, Write, Edit and MCP tools). A session that reports what it saw often writes the time of a reading from memory, and the guess is nearly always a few minutes late in the day, because the work since the reading feels longer than it was. A reader who compares that time with a log then goes to the wrong minute. This hook refuses text that holds a time of day more than a minute and at most 15 minutes ahead of the local clock, with one line that names the time and the clock, so the session reads the clock and writes it again. It reads the arguments of the MCP tools and the flags of the commands its JSON file names, with `messages` a git commit message and the text of a gh command that writes, and with `files` the lines a Write, an Edit, a Bash here-document or redirect, or a `sed -i` or `perl -i -p` substitution adds to a file that matches one of its patterns (a notes folder, for example). A time with a zone or an offset, a time on another day, code and quotes, a time after a word such as after, until or between (a time still to come), a correction (`not 13:22`) and what an `allow` pattern matches are left alone. Its file is `--config`, else `CLAUDE_OPS_CLOCK_AHEAD_CONFIG`, else `~/.config/claude-ops/clock-ahead.json`, and without one it reads nothing. The name of another weekday beside a time is a date, as `10 Mar` is.

A program that stores such texts can look further ahead with `claude_ops.claimed_times`. A time an hour ahead is usually a plan, so the hook leaves it alone, but "I measured it at 14:40" written at 13:55 is wrong however it is meant. `claimed_times.claims(text, now)` reads the verb and the date beside the time, and returns each time the text says is past and the clock has not reached, up to 90 minutes ahead. It is written to miss a wrong time rather than refuse a good sentence, and it reads English only.

`relative-time` (PreToolUse hook, on Bash, Write, Edit and MCP tools). A note, a ticket or a commit message is read later than it is written, often days later, and words such as today, yesterday, this morning, tonight and an hour ago are true only at the moment of writing. A reader a week later is told the wrong day, and nothing in the text says so. This hook refuses text that holds such a word with no date in the same sentence, with one line that names the word and today's date, so the session writes the date it means. It reads the same texts as `clock-ahead`, from the same keys. A word with a date beside it (`today, 9 Mar`, `yesterday (2026-03-08)`), code and quotes, a placeholder in braces (`{today}`) that a tool fills in, a string listed in `placeholders` in the same sentence, a word inside a longer name and what an `allow` pattern matches are left alone. `words` replaces the list of words judged, `ago` (on unless set false) also judges an amount of time followed by ago, and `remedy` adds a sentence to the refusal. Its file is `--config`, else `CLAUDE_OPS_RELATIVE_TIME_CONFIG`, else `~/.config/claude-ops/relative-time.json`, and without one it reads nothing. With `--stamp` a call whose words all stand in a field that `stamp_fields` names for that tool goes through instead, with one line added at the end of that text that says on which day it was written (`(Written on 9 Mar 2026.)`), and the session is told. That is never done in a shell command or a file.

`unexplained-words` (PreToolUse hook, on MCP tools and Bash). A project builds up words of its own, and a session that works in it uses them in messages to a person who never learned them. This hook reads the arguments of the MCP tools and the flags of the commands its JSON file names (a `program` may name a subcommand, such as `send.sh tell`), and refuses a message that uses a word of the `glossary` and nowhere says what it is. The refusal gives the word's plain meaning, so the sender writes the plain thing or explains the word and sends again. A word is explained by brackets, an article or "which" right after it (`the relay (the program that passes calls on)`), by "is" or "means" (`a relay is a program that passes calls on`), by standing in brackets after the plain words, or by a phrase of its `explained_by`. All texts of one call are read as one message. A word in code, in a path or in a longer name (`relay.py`) is left alone, and so is what an `allow` pattern matches. With `"mode": "count"` nothing is refused, and each message that would have been is one line in `log` with the time, the tool and the glossary words, never the text, so the rate is known before anything is refused. Its file is `--config`, else `CLAUDE_OPS_UNEXPLAINED_WORDS_CONFIG`, else `~/.config/claude-ops/unexplained-words.json`, and without one it reads nothing.

`zulu-time` (PostToolUse hook, on Bash). Many tools print times in UTC and mark them with a Z, such as `2026-11-30T13:26:43Z`, and nothing in such a time says it is not the reader's clock. A session that copies the digits into a report is wrong by the zone's offset. After a command, this hook finds each distinct time ending in Z in what it printed and adds one line of context, for example `2026-11-30T13:26:43Z is 14:26:43 in Europe/Berlin (UTC+01:00)`, with the date when the local day differs. The offset is read for that instant, so winter and summer times each get their own. It says nothing for a time with no zone (`13:26`), a time with its own offset (`+02:00`), a date with no time, a time with no date, a word that only ends in Z, or a time whose local reading equals the UTC one (a machine on UTC). The zone is `CLAUDE_OPS_TIMEZONE`, else `TZ`, else the machine's own. At most `CLAUDE_OPS_ZULU_MAX` times (default 5) are noted for one command, and the rest are counted.

`stale-status` (PreToolUse hook, on Bash, Write, Edit and MultiEdit). `$?` is the status of the most recent command, and a command substitution is a command, so `cmd; echo "$(date +%H:%M) cmd exited $?"` prints the status of `date`, nearly always 0, and a script that logs or tests it reports success for a command that failed. This hook refuses a write that puts such a line in a shell script (a file whose name ends in `.sh` or whose first line runs sh or bash). It reads the content of a Write, an Edit or MultiEdit applied to the file as it is (only a line the file did not already have is refused), and text a Bash command writes into the file (a here-document, `echo` or `printf` redirected, piped into `tee`, or the replacement of a `sed -i` or `perl -i -p` substitution). It refuses a `$?` read later in the same simple command as a `$(...)` or a backtick substitution, since the shell expands a command's words from left to right (`cmd; echo $(date) exited $?` and `a=$(date) rc=$?` read the status of `date` too). A command ends at `;`, `&`, `|`, a parenthesis or the end of a line, and the body of an unquoted here-document belongs to the command that opened it, which the shell expands first. Single quotes, a quoted here-document, comments, an escaped `\$?`, `rc=$?` on its own statement, a `$?` before the substitution, a `$?` inside a substitution of its own and a `$?` inside `$(( ... ))` with no substitution before it go through, and so does the command line given to the Bash tool itself, except for the background case below. Text with no `$?` or `${?` (a Write's, or the file's after an Edit) is not scanned. The refusal names the line and gives the fix, `cmd; rc=$?` and then `$rc`. On anything unexpected the call goes through.

The same hook refuses a Bash call run in the background (`run_in_background`) that would report a failed check as a success. Such a call is reported by its exit status, which is the status of its last command. So `gh pr checks 12 --watch; echo "rc=$?" >> log` ends with 0 when the checks are red, and so does `gh pr checks 12 --watch 2>&1 | tail -5`. A call is refused when it runs a gate (`gh pr checks --watch`, `gh run watch --exit-status`, or `claude-ops checks --wait`), named by the program's own name even when it is given with its folder, whose status does not reach the call's exit, because another command runs after it, its output is piped without pipefail, or `||` runs a command other than a failing exit when it fails. These go through. The watch as the only or last command, joined to the next with `&&`, tested in an `if`, `elif`, `while` or `until` condition or after `!`, with `set -e` before it, piped after `set -o pipefail`, followed by `|| exit 1`, and a call whose first exit after the watch is `exit "$rc"` of a variable saved with `rc=$?` straight after the watch, or an `exit $?` straight after it. A watch in the body of a `for`, `while` or `until` loop is refused unless `|| exit 1` after it or `set -e` before it ends the loop at the first failure, since a loop gives only its last round's status. A command in the foreground is not read, since its output and status are read when it ends. The refusal says how the status is lost and gives the fix, `set -o pipefail` for a pipe, `|| exit 1` for a loop and otherwise `gh pr checks 12 --watch; rc=$?; echo "rc=$rc" >> log; exit $rc`. `PIPESTATUS` is a bash variable and reads empty in zsh, so the fix does not use it.

`plain-voice` (PreToolUse hook, on Bash and the GitHub MCP tools). GitHub shows every line break in the body of a pull request, an issue, a comment or a release, so text wrapped at 72 or 100 columns, as a commit message is, reads with each sentence cut in the middle of a line. This hook joins such a body before the call runs, in a `gh pr|issue|release|repo` command, a `gh api` call or a GitHub MCP call. The same text with each paragraph on one line is saved to a file, and the call is changed to send it (an `updatedInput`, with a line of `additionalContext` saying so): an MCP call gets the joined text, and in a gh command only the words that carry the text change (an inline `--body` or `--notes` becomes `--body-file` or `--notes-file`, a body file or a here-document is pointed at the saved file, a `gh api` field becomes `-F key=@file`). The caller's own file is never edited. The hook grants no permission, so the user's permission rules judge the changed call. When the command cannot be changed exactly (the text is built with `$` or backticks, or the gh call shares its line with other commands), it is refused and the saved file is named instead. Code, tables, lists, headings and quotes are left as they are. It can also refuse phrases from a list in `~/.config/claude-ops/plain-voice.json` (a regular expression and why, matched against the prose only, the joined text included, with an allow list), for a person who does not want em-dashes or the like in what they read. A pattern with `"quoted_ok": 80` lets a match through inside a double-quoted span of up to 80 characters that does not read as a whole sentence, because that is copied text such as an error message, and `quoted_log` names a file where each such pass is recorded. `claude-ops unwrap-github [--repo owner/name] [--apply]` finds what you already posted with broken paragraphs (issue and pull request bodies, your comments, release notes) and rewrites each with its paragraphs joined; without `--apply` it only reports.

`open-question` (PreToolUse and PostToolUse hook on AskUserQuestion, and SessionStart). Claude Code writes a tool call to the session's transcript only once the call has returned, so while a question box waits for an answer the transcript does not name it. A program that holds messages for a session while it asks something, or shows the question somewhere else, cannot learn from the transcript that a box is open. This hook keeps the open call (its id and questions) in `~/.local/state/claude-ops/questions/<session id>.json` (or the folder in `CLAUDE_OPS_QUESTIONS`) from the moment it starts, and removes it when the call returns or the session starts or ends. `open_question(session, records)` reads it back, and gives None once the transcript's records hold the call's result. It prints nothing and never refuses a call.

`ignores-stdin` (PreToolUse hook, on Bash). Some programs are wrappers that take what they run as arguments and never look at their standard input. Put one on the far side of a pipe and the shell is happy, the exit status is 0, and nothing comes out, so an empty result is indistinguishable from a search that found nothing and the silence becomes a stated fact. `rtk proxy` is the default case: `lister | rtk proxy grep x` prints nothing at all, while the same search over a written-out file prints its matches. This hook refuses a simple command that a pipe feeds whose program and leading words are one of the configured commands (with assignments and wrappers in front of it ignored, and the program matched by its file name, so an absolute path counts), and a here-document given to one of them. It does not refuse a pipe such a command writes into (`rtk proxy git log | head` is fine), nor `&&` or `||` before one, nor a pipe inside a quoted argument, which is the shape that works and the one the refusal suggests (`rtk proxy bash -c 'cmd | grep x'`). A here-document body is data rather than shell words, so a command that merely quotes the bad shape in one passes. The commands are words in `~/.config/claude-ops/ignores-stdin.json` (`{"commands": ["rtk proxy"], "message": "..."}`, or the file named in `CLAUDE_OPS_IGNORES_STDIN_CONFIG`), or `--command` when run as `python3 -P -m claude_ops.hooks.ignores_stdin`, and with neither the default `rtk proxy` is used.

`chain` (any hook event) runs several of these hooks in one interpreter, in the order of a config file, so a tool call starts one Python and not one for each hook. The first step that refuses ends it. A step that cannot run is skipped, and the chain leaves a line about it in a folder of that config file's own under `~/.local/state/claude-ops/hook-chain`, which `python3 -P -m claude_ops.hooks.chain --config FILE --broken` prints as JSON. For a step that raised an error the line has the error's type, the file name and the line number, never its message. Each call a step refused leaves a line there too, with the time, the step, the tool, the session and the call's id, which `--refusals` prints, so you can see which refusals happened and how often a session meets the same one. The line never holds the call. With `when_broken` a step names the calls that are refused while it cannot run, a push or a sent mail for example, and all others go on. A step whose own `--config` file is missing or is no JSON counts as one that cannot run. So does a hook that says it could not judge the call. Every judging hook here ends through `claude_ops.hooks.ending`, which says so for an error nobody expected, settings, a term list or a pattern that cannot be read, a git or GitHub that did not answer in time, and a command line whose quotes the parser cannot pair. A refusal always comes first. A new hook takes the same ending, and a test fails until it does. The chain also keeps its own time, because Claude Code lets a call go on when a hook runs past its timeout. After `limit_s` seconds (24, for a hook timeout of 30) it stops, refuses the calls a step without an answer guards, and asks to run them again. When a check refuses what it should let through, `claude-ops chain-step off STEP --why "..."` takes that one step out from the next call on, `claude-ops chain-step on STEP` puts it back in its place, and `claude-ops chain-step list` shows each step and why one is out. `--broken` names such a step too, so a check that was forgotten can be found. A step whose settings hold `keep`, a sentence that says who may take it out, is refused by `off` with that sentence. The module's own text has the config file.

`flows` (PreToolUse, PostToolUse and Stop hook). One frame for many small checks. Each check is one small function, or a pattern with a sentence, and is set to off, counts or holds. While it counts it only writes a line with its name, the tool, the result and the milliseconds, never a word of the call. A call whose fields mark it as an alarm is never held, and a shell command with the comment `# meant so: <why>` passes. `flows cases` runs calls written as data, and `flows past` shows what a check would have done to earlier calls. The settings are described at the top of `claude_ops/hooks/flows.py`.

`outgoing` (functions for `flows`). Three checks of a text before it goes to a person or to another session. `form` looks for bare web addresses, ids in place of an explanation and sentences that are too long, `doubt` for a hedge word with no check named beside it, and `order` for work that forbids something without a line `Not allowed:`. Each one names all its faults in one answer. The settings are described at the top of `claude_ops/hooks/outgoing.py`.

`outgoing_turn` (functions for `flows`). Five checks that compare what goes out with the conversation just before it. `pictures` asks for a look at each picture after its last change, `sourced` for a reading behind a sentence that says how something stands, `counted` for the place where a number was read, `passed_on` for the line `Not allowed:` of an order that is handed on, and `helper` for the kind, the type and the model of a helper. The settings are described at the top of `claude_ops/hooks/outgoing_turn.py`.

`steps-before` (functions for `flows`). Four checks of what has to stand before an act. `runs` holds a program that needs somebody's word first, such as the making of a repository, `read_first` holds a mail or a reply to a person whose conversation this session never read, `asked_well` a question whose recommended choice has no words under it or a second question that decides nothing, and `layer_named` a pull request that adds a file of code and does not say where general code went. The settings are described at the top of `claude_ops/hooks/steps_before.py`.

`rtk-rewrite` (PreToolUse hook, on Bash). rtk is a command-line proxy that runs a common development command and prints a shorter form of its output, which costs a session fewer tokens to read. This hook puts `rtk` in front of the commands it knows (`git status` becomes `rtk git status`, `cat f` becomes `rtk read f`, and the same for gh reads, grep, ls, cargo, pytest, pip, ruff, the JavaScript and Go tools and a few more), so a session gets the short output without having to remember the proxy. Only the first line of a command is judged and changed, and later lines run as written. One leading `cd <folder> &&` is kept as it is and the rest of the line is judged as if it began the command (`cd repo && git status` becomes `cd repo && rtk git status`), when the folder is one plain word. A quoted folder, one with a variable, `cd -` and a second `cd` run as written, and a plain grep's relative path is read against that folder. A grep or rg is rewritten only in the plain `grep PATTERN [PATH]` form, because `rtk grep` has its own short options with other meanings, and a plain grep on a folder gets `-r` when rtk is version 1 or later, which reads a folder path as a file without it. Only gh reads are rewritten (`pr`, `issue` and `run` with `view`, `list`, `checks`, `status` or `diff`), and not with `--json`, `--jq` or `--template`, whose exact output a script needs. A `git commit` with a message file, a command that already runs rtk and a command with a here-document run as written. The answer is an `updatedInput` with the changed command and no permission of its own, unless `--allow` is passed, which also answers "allow" as rtk's own hook does. With no `rtk` on PATH (or the binary `--rtk BIN` names) it gives no answer. Run it as `python3 -P -m claude_ops.hooks.rtk_rewrite [--allow] [--rtk BIN]`, or as the last step of a hook chain, so the checks before it judge the command as written.

`wide-kill` (PreToolUse hook, on Bash). One mistyped pattern or one stray `-1` can end every process a session may end, including the ones remote access depends on (the network, the SSH daemon, a screen sharing server), and nothing can be done from outside once they are gone. This hook refuses the wide shapes and has no approval path, because a person who is away cannot give one. It refuses `kill -1`, `kill 0`, `kill 1`, a negative pid unless a process of that group descends from the Claude Code process running the hook (a background task the session started, written as the group's number), a negative pid built from a variable (except `-$!`), `killall`, `pkill -u` and `pkill -v`, more than three targets, and a pattern kill (`pkill`, or `pgrep` or `ps | grep` feeding `kill` through `$(...)`, backticks or `xargs`) when the processes the pattern selects are more than three or include a protected one. The processes are read with `pgrep`, and the pattern is also tried against the protected names, labels and paths, so a pattern that would reach one is refused even when it is not running. It lets through `kill <pid>`, `kill -TERM $!` and `lsof -ti:<port> | xargs kill`, reads inside `bash -c` and `eval`, and treats single-quoted text and here-document bodies as data. The refusal says to end one process by its pid or a server by its port. The protected entries are in `~/.config/claude-ops/wide-kill.json` (`{"protected": {"names": [], "labels": [], "paths": []}, "max_targets": 3, "message": "..."}`, or `--config`, or `CLAUDE_OPS_WIDE_KILL_CONFIG`), and without the file the structural rules still apply. A program that signals processes itself can make the same check first with `claude_ops.killguard` (`killguard.require(pids)`, or `python3 -m claude_ops.killguard 123 456` from a script), which refuses pid 1, 0 and -1, a process group the caller did not start, and more than three targets.

## Playwright profile slots

If you run several Playwright MCP servers, each with its own browser profile, two chats can try to use the same profile and get "Browser is already in use".

```bash
claude-ops slots                     # free, in use (with the browser's pid) or stale
claude-ops slots --first-free        # prints the first free profile name
claude-ops slots --release-stale     # removes locks left by a browser that crashed
```

Chrome marks a profile in use with a `SingletonLock` link whose target ends with the pid of the browser, so the lock itself says whether the profile is taken. The target of that link is a name and not a file, so `os.path.exists` says False even for a held lock. claude-ops reads the link instead.

## Restore chats that disappeared

Claude Code removes old transcripts over time. If another tool keeps copies (the episodic-memory plugin keeps every chat in `~/.config/superpowers/conversation-archive`), this copies back the ones that are missing.

```bash
claude-ops restore --dry-run
claude-ops restore
```

It never overwrites a chat that exists, it keeps each file's original time, and it refuses when more than 200 chats are missing at once (`--max`), because that usually means a wrong path and not lost chats. Set `CLAUDE_OPS_ARCHIVE` for another archive folder.

## Rover

```bash
claude-ops rover path                # where the scripts are
claude-ops rover launch mission.sh   # runs the mission detached, then brings the wifi back
```

Some jobs cut the network the chat reaches the Mac over (joining a device's setup network, changing router settings). The harness runs the mission script with a time limit, then power-cycles the wifi and joins your home network again, and a timer forces that return even if the mission hangs. A separate root watchdog (`netwatchdog.sh`, run by launchd every minute) brings the wifi back if the harness itself dies. The `rover` skill has the install steps and the rules we learned.

## See what is using the internet connection

```bash
python3 -m claude_ops.net_use --seconds 20
```

One sample of what the Mac downloads, on macOS. It prints the bytes the network interface counted, which programs took them from the internet (traffic inside the home network is left out, and bytes of connections that have already ended are shown as unknown), and the address the most processes are connected to at once.

## Limits

- iTerm2 sending, the "maybe running" check and the rover scripts are macOS only.
- The check for "is this Claude Code" reads the name of the program in front (node, claude, or a version number). Another node program would also pass, which is why the log exists.
- The inject log is a record, not a security boundary. Any program running as your user can type into your terminals without using claude-ops.

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/pytest
```

The tests use temporary chat folders, fake senders and fake lock links, so they need no running chats.

## Related projects

- [claude-human](https://github.com/drkostas/claude-human) shows a Mac window on a phone, sends phone notifications and asks a person to do a step an agent cannot do.
- [margin](https://github.com/drkostas/margin) publishes a repository's markdown to an Outline wiki and brings the comments back to an agent.
- [ditto-code](https://github.com/drkostas/ditto-code) runs Claude Code on a local model.

## License

MIT
