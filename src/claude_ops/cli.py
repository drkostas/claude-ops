"""claude-ops command line."""
from __future__ import annotations

import argparse
import functools
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from importlib import resources
from pathlib import Path

from . import __version__, chat, inject, restore, sessions, slots, unsaved
from .waiting import span, span_words

SKILLS = ("claude-ops", "chat-watcher", "mentor", "rover")

HOOKS = {
    "Stop": [{"hooks": [{"type": "command", "command": "claude-ops hook ask-what-you-need"}]}],
    "PostToolUse": [{"hooks": [{"type": "command", "command": "claude-ops hook context-check"}]},
                    {"matcher": "Bash",
                     "hooks": [{"type": "command", "command": "claude-ops hook zulu-time"}]}],
    "PostCompact": [{"hooks": [{"type": "command", "command": "claude-ops hook context-mark"}]}],
    "PermissionRequest": [{"hooks": [{"type": "command", "command": "claude-ops hook permission-request"}]}],
    "PreToolUse": [{"matcher": "Bash|Write|Edit|MultiEdit|mcp__github__.*",
                    "hooks": [{"type": "command", "command": "claude-ops hook no-session-links"}]},
                   {"matcher": "Bash|Write|Edit|MultiEdit|mcp__github__.*",
                    "hooks": [{"type": "command", "command": "claude-ops hook public-voice"}]},
                   {"matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit",
                    "hooks": [{"type": "command", "command": "claude-ops hook protected-checkouts"}]},
                   {"matcher": "Bash|mcp__github__.*",
                    "hooks": [{"type": "command", "command": "claude-ops hook plain-voice"}]},
                   {"matcher": "Bash|mcp__github__merge_pull_request",
                    "hooks": [{"type": "command", "command": "claude-ops hook merge-gate"}]},
                   {"matcher": "Bash",
                    "hooks": [{"type": "command", "command": "claude-ops hook held-worktrees"}]},
                   {"matcher": "Bash",
                    "hooks": [{"type": "command", "command": "claude-ops hook conflict-markers"}]},
                   {"matcher": "Bash|mcp__github__.*",
                    "hooks": [{"type": "command", "command": "claude-ops hook guarded-labels"}]},
                   {"matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit",
                    "hooks": [{"type": "command", "command": "claude-ops hook kept-out"}]},
                   {"matcher": "Bash|Write|Edit|MultiEdit|mcp__.*",
                    "hooks": [{"type": "command", "command": "claude-ops hook clock-ahead"}]},
                   {"matcher": "Bash|Write|Edit|MultiEdit|mcp__.*",
                    "hooks": [{"type": "command", "command": "claude-ops hook relative-time"}]},
                   {"matcher": "Bash|Write|Edit|MultiEdit",
                    "hooks": [{"type": "command", "command": "claude-ops hook stale-status"}]}],
}


def _ago(ts: float) -> str:
    s = max(0, time.time() - ts)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit} ago"
    return "just now"


def _print_sessions(rows: list[dict], as_json: bool) -> None:
    if as_json:
        print(json.dumps(rows, indent=1))
        return
    for e in rows:
        live = " (maybe running)" if e.get("maybe_live") else ""
        print(f"{_ago(e.get('active_at') or e['mtime']):>9}  {sessions.label(e)[:60]:60}  {e['id']}{live}")
        print(f"{'':11}{sessions.resume_command(e)}")


def cmd_sessions(a) -> int:
    idx = sessions.annotate(sessions.build_index(force=a.refresh))
    if a.query:
        idx = sessions.find(idx, a.query)
    _print_sessions(idx[: a.limit], a.json)
    return 0


def cmd_search(a) -> int:
    hits = sessions.deep_search(a.text)
    idx = {e["id"]: e for e in sessions.annotate(sessions.build_index())}
    rows = sorted((idx[s] for s in hits if s in idx), key=lambda e: e.get("active_at") or e["mtime"], reverse=True)
    _print_sessions(rows[: a.limit], a.json)
    return 0 if rows else 1


def cmd_inject(a) -> int:
    if a.list:
        live = inject.iterm_sessions() if a.transport == "iterm" else inject.tmux_sessions()
        for k, v in sorted(live.items()):
            mark = "claude" if inject.looks_like_claude(a.transport, v) else "-"
            print(f"{mark:7} {k}\t{v.get('name', '')}")
        return 0
    if not a.target:
        print("--target is required", file=sys.stderr)
        return 2
    text = Path(a.file).read_text() if a.file else (a.text if a.text is not None else sys.stdin.read())
    r = inject.inject(a.target, text, transport=a.transport, enter=not a.no_enter, force=a.force, keep_text=a.keep_text)
    print(json.dumps(r))
    return {"sent": 0, "no-session": inject.NO_SESSION, "not-claude": inject.NOT_CLAUDE,
            "not-ready": inject.NOT_READY}.get(r["result"], 1)


def cmd_chat(a) -> int:
    if a.action == "list":
        for row in chat.listing():
            print(f"{row['tmux']:30} {row.get('command', ''):8} {'attached' if row.get('attached') else ''}")
        return 0
    if not a.name:
        print("a chat name is required", file=sys.stderr)
        return 2
    if a.action == "end":
        r = chat.end(a.name)
        print(json.dumps(r))
        return 0 if r["result"] == "ended" else 1
    if a.action == "show":
        ok, detail = chat.show_in_iterm(f"claude-{a.name}")
        print(detail)
        return 0 if ok else 1
    r = chat.new(a.name, Path(a.cwd), claude_args=a.args, trust=a.trust, show=not a.no_show, wait=a.wait)
    print(json.dumps(r, indent=1))
    if r.get("waiting_on"):
        print(f"\n{r['waiting_on']} {r['fix']}", file=sys.stderr)
    return 0 if r["result"] in ("started", "exists") else 1


def cmd_slots(a) -> int:
    root = Path(a.root) if a.root else slots.ROOT
    if a.release_stale:
        print("\n".join(slots.release_stale(root)) or "no stale locks")
        return 0
    if a.first_free:
        free = slots.first_free(root)
        print(free or "")
        return 0 if free else 1
    for s in slots.status(root):
        print(f"{s['slot']:16} {s['state']}" + (f" (pid {s['pid']})" if s["pid"] else ""))
    return 0


def cmd_unsaved(a) -> int:
    try:
        if a.what == "copy":
            out = unsaved.copy(a.folder)
        elif a.what == "restore":
            out = unsaved.restore(a.folder, a.ref, into=a.into, dry_run=a.dry_run)
        elif a.what == "prune":
            out = unsaved.prune(a.folder, days=a.days, dry_run=a.dry_run)
        else:
            out = [dict(c, files=[n for _, _, n in unsaved.files(a.folder, c["ref"])])
                   for c in unsaved.copies(a.folder)]
    except RuntimeError as e:  # no checkout, or git refused
        print(e, file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2))
    return 0


def cmd_restore(a) -> int:
    r = restore.restore(max_missing=a.max, dry_run=a.dry_run)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp} {r['result']} missing={r['missing']} restored={len(r.get('restored', []))}")
    for p in r.get("restored", [])[:20]:
        print(f"  {p}")
    return 1 if r["result"] == "refused" else 0


def cmd_hook(a) -> int:
    if a.name == "no-session-links":
        from .hooks import no_session_links
        return no_session_links.main(["--refuse-coauthor"] if a.refuse_coauthor else [])
    if a.name == "permission-request":
        from .hooks import permission_request
        return permission_request.main([])
    if a.name == "public-voice":
        from .hooks import public_voice
        return public_voice.main([])
    if a.name == "protected-checkouts":
        from .hooks import protected_checkouts
        return protected_checkouts.main([])
    if a.name == "plain-voice":
        from .hooks import plain_voice
        return plain_voice.main([])
    if a.name == "merge-gate":
        from .hooks import merge_gate
        return merge_gate.main([])
    if a.name == "held-worktrees":
        from .hooks import held_worktrees
        return held_worktrees.main([])
    if a.name == "conflict-markers":
        from .hooks import conflict_markers
        return conflict_markers.main([])
    if a.name == "guarded-labels":
        from .hooks import guarded_labels
        return guarded_labels.main([])
    if a.name == "kept-out":
        from .hooks import kept_out
        return kept_out.main([])
    if a.name == "no-restore":
        from .hooks import no_restore
        return no_restore.main([])
    if a.name == "stray-refs":
        from .hooks import stray_refs
        return stray_refs.main([])
    if a.name == "stale-status":
        from .hooks import stale_status
        return stale_status.main([])
    if a.name == "clock-ahead":
        from .hooks import clock_ahead
        return clock_ahead.main([])
    if a.name == "relative-time":
        from .hooks import relative_time
        return relative_time.main([])
    if a.name == "unexplained-words":
        from .hooks import unexplained_words
        return unexplained_words.main([])
    if a.name == "mail-guard":
        from .hooks import mail_guard
        return mail_guard.main([])
    if a.name == "wide-kill":
        from .hooks import wide_kill
        return wide_kill.main([])
    if a.name == "rtk-rewrite":
        from .hooks import rtk_rewrite
        return rtk_rewrite.main([])
    if a.name == "chain":
        from .hooks import chain
        return chain.main([], age=None)
    if a.name == "raise-gate":
        from .hooks import raise_gate
        return raise_gate.main([])
    if a.name == "zulu-time":
        from .hooks import zulu_time
        return zulu_time.main([])
    if a.name == "ask-what-you-need":
        from .hooks import ask_what_you_need
        return ask_what_you_need.main()
    if a.name == "open-question":
        from .hooks import open_question
        return open_question.main()
    from .hooks import context_monitor
    return context_monitor.main(["mark"] if a.name == "context-mark" else ["check"])


def _package_dir(name: str) -> Path:
    return Path(str(resources.files("claude_ops") / name))


def cmd_install(a) -> int:
    if a.what == "skills":
        dest = Path(a.dest).expanduser()
        for s in SKILLS:
            target = dest / s
            if target.exists() and not a.force:
                print(f"skip {target} (exists, use --force to replace)")
                continue
            shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(_package_dir("skills") / s, target)
            print(f"installed {target}")
        return 0
    settings = Path(a.settings).expanduser()
    snippet = {"hooks": {k: v for k, v in HOOKS.items() if k in a.only or not a.only}}
    if not a.write:
        print(f"Add this to {settings} (or run again with --write):\n")
        print(json.dumps(snippet, indent=2))
        return 0
    data = json.loads(settings.read_text()) if settings.exists() else {}
    if settings.exists():
        shutil.copy2(settings, settings.with_name(settings.name + f".bak-{int(time.time())}"))
    hooks = data.setdefault("hooks", {})
    for event, entries in snippet["hooks"].items():
        have = json.dumps(hooks.get(event, []))
        for entry in entries:
            if entry["hooks"][0]["command"] not in have:
                hooks.setdefault(event, []).append(entry)
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(data, indent=2) + "\n")
    print(f"hooks written to {settings} (backup kept next to it)")
    return 0


def cmd_rover(a) -> int:
    d = _package_dir("rover")
    if a.action == "path":
        print(d)
        return 0
    payload = Path(a.payload).resolve()
    if not payload.is_file():
        print(f"payload script not found: {payload}", file=sys.stderr)
        return 2
    cmd = ["caffeinate", "-dimsu", "bash", str(d / "harness.sh"), str(payload)]
    boot = open("/tmp/rover-boot.log", "ab")
    # a new session, so the mission outlives this shell when the network it runs over goes away
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=boot, stderr=boot, start_new_session=True)
    print(f"rover launched (pid {proc.pid}). The flight log is the newest run-*.log in the harness OUTDIR.")
    return 0


def cmd_unwrap_github(a) -> int:
    from . import github_unwrap
    out = github_unwrap.run(a.repo, write=a.apply, limit=a.limit)
    verb = "joined" if a.apply else "to join"
    print(f"{out['fixed'] if a.apply else out['found']} {verb}; failed {len(out['failed'])}; "
          f"archived and skipped {len(out['skipped'])}")
    for f in out["failed"][:20]:
        print(f"  failed: {f}")
    return 1 if out["failed"] else 0


def cmd_merge(a) -> int:
    from . import merge
    print(f"waiting at most {span_words(a.timeout)}", file=sys.stderr, flush=True)
    if len(a.numbers) == 1 and not a.confirm_prod:
        code, said = merge.merge_when_green(a.numbers[0], a.repo, method=a.method,
                                            timeout_s=a.timeout, poll_s=a.poll,
                                            allow_no_checks=a.allow_no_checks,
                                            follow_head=a.follow_head, update_behind=True,
                                            refresh_after_s=a.refresh_checks_after,
                                            dependency_bump=a.dependency_bump, dependency_follow=a.dependency_follow,
                                            dependency_bots=tuple(merge.dependency_bump.UPDATERS) + tuple(a.bot or ()))
        print(said, file=sys.stdout if code == 0 else sys.stderr)
        return code
    if a.dependency_bump or a.allow_no_checks:
        print("--dependency-bump and --allow-no-checks apply to a single pull request only",
              file=sys.stderr)
        return 2
    code, said = merge.cascade(a.numbers, a.repo, method=a.method, timeout_s=a.timeout,
                               poll_s=a.poll, confirm_prod=a.confirm_prod, follow_head=a.follow_head,
                               prod_environment=a.prod_environment,
                               merge_one=functools.partial(merge.merge_when_green, refresh_after_s=a.refresh_checks_after))
    print(said, file=sys.stdout if code == 0 else sys.stderr)
    return code


def cmd_open_pr(a) -> int:
    from . import open_pr
    body = a.body
    if a.body_file:
        try:
            body = open(a.body_file).read()
        except OSError as e:
            print(f"cannot read the body file: {e}", file=sys.stderr)
            return 2
    code, said = open_pr.open_pull_request(repo=a.repo, base=a.base, branch=a.head, title=a.title,
                                          body=body, draft=a.draft, tries=a.tries, wait_s=a.wait)
    print(said, file=sys.stdout if code == 0 else sys.stderr)
    return code


def cmd_rescan(a) -> int:
    from . import rescan
    code, said = rescan.rescan(a.number, a.repo, head=a.head, pattern=a.title or rescan.INCOMPLETE,
                               timeout_s=a.timeout,
                               poll_s=a.poll)
    print(said, file=sys.stdout if code == 0 else sys.stderr)
    return code


def cmd_meter(a) -> int:
    from . import meter
    if a.what == "statusline":
        return meter.statusline_main()
    if a.what == "serve":
        meter.serve(port=a.port, limits_every=a.limits_every)
        return 0
    if a.what == "limits":
        from . import limit_readings
        try:
            print(json.dumps(limit_readings.take(), indent=1))
        except limit_readings.NoReading as e:
            raise SystemExit(f"meter limits: {e}")
        return 0
    if a.what == "read":
        since = time.time() - a.days * 86400 if a.days else None
        print(json.dumps(meter.read_all(since=since)))
        return 0
    if a.what == "env":
        print(json.dumps(meter.env_block(a.port), indent=1))
        return 0
    if a.what == "on":
        print(json.dumps({"changed": meter.turn_on(port=a.port), "path": str(meter.MANAGED)}))
        return 0
    if a.what == "prune":
        print(json.dumps(meter.prune()))
        return 0
    if a.what == "standing":
        print(json.dumps({"read": meter.read_standing(a.folder or os.getcwd()) is not None, **meter.carrying()}, indent=1))
        return 0
    if a.what == "fit":
        from . import meter_fit
        print(json.dumps(meter_fit.report(), indent=1))
        return 0
    if a.what in ("keep", "spent"):
        from . import meter_slots
        now = time.time()
        since = now - (a.days or 1.0) * 86400
        if a.what == "keep":
            print(json.dumps(meter_slots.keep(since, now, seconds=a.seconds)))
            return 0
        by = [k for k in a.by.split(",") if k]
        try:
            print(json.dumps(meter_slots.totals([since, now + meter_slots.SLOT_S], by=by), indent=1))
        except ValueError as e:
            raise SystemExit(f"meter spent: {e}")
        return 0
    if a.what == "items":
        if not a.session:
            raise SystemExit("meter items needs --session <id>")
        print(json.dumps(meter.attribute(a.session, since=time.time() - a.days * 86400), indent=1))
        return 0
    print(json.dumps(meter.report(since=time.time() - a.days * 86400), indent=1))
    return 0


def cmd_sqlite_check(a) -> int:
    from . import sqlite_health
    argv = [a.container, a.path, "--engine", a.engine] + (["--since", a.since] if a.since else []) \
        + (["--json"] if a.json else [])
    return sqlite_health.main(argv)


def cmd_vec_fill(a) -> int:
    from . import vec_fill
    argv = [a.database] + [x for name in (a.table or []) for x in ("--table", name)] \
        + ["--max-ratio", str(a.max_ratio)] + (["--json"] if a.json else [])
    return vec_fill.main(argv)


def cmd_mcp_containers(a) -> int:
    from . import mcp_containers
    argv = (["--stop"] if a.stop else []) + ["--min-age", str(a.min_age)] + (["--json"] if a.json else [])
    return mcp_containers.main(argv)


def cmd_container_recreate(a) -> int:
    from . import container_recreate
    return container_recreate.main([a.name, "--wait", str(a.wait)] + (["--json"] if a.json else []))


def cmd_stall(a) -> int:
    from . import watch
    r = watch.stall(Path(a.path), minutes=a.minutes, max_hours=a.max_hours,
                    done_file=Path(a.done_file) if a.done_file else None, poll_s=a.poll)
    if a.json:
        print(json.dumps(r))
    else:
        print(f"{datetime.now():%H:%M} {r['line']}")
    return watch.STALL_EXIT[r["result"]]


def cmd_layering(a) -> int:
    from . import layering
    return layering.main(a.root, a.package, a.marker or [], a.skip or [], a.json)


def cmd_missing_names(a) -> int:
    from . import missing_names
    argv = ["--base", a.base, *(["--repo", a.repo] if a.repo else []), *sum((["--path", p] for p in a.path or []), []),
            *a.files]
    return missing_names.main(argv)


def cmd_tab_colors(a) -> int:
    from claude_ops import iterm   # noqa: PLC0415
    done = iterm.color_chat_tabs(prefix=a.prefix)
    if done is None:
        print("iTerm2's Python API did not answer (switch it on in iTerm2's settings, and install "
              "the iterm extra)", file=sys.stderr)
        return 2
    for name, color in done.items():
        print(f"{name}: {color}")
    if not done:
        print("every shared window's tabs already differ")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="claude-ops", description="Tools for running many Claude Code chats on one machine.")
    p.add_argument("--version", action="version", version=f"claude-ops {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sessions", help="list chats from every folder, newest first")
    s.add_argument("query", nargs="?", help="filter by title, first message, folder or branch")
    s.add_argument("-n", "--limit", type=int, default=20)
    s.add_argument("--refresh", action="store_true", help="rebuild the index from scratch")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_sessions)

    s = sub.add_parser("search", help="search the full text of every chat")
    s.add_argument("text")
    s.add_argument("-n", "--limit", type=int, default=20)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("inject", help="send a message into a running chat")
    s.add_argument("--target", help="iTerm2 session id, part of its tab name, or a tmux session name")
    s.add_argument("--transport", choices=("iterm", "tmux"), default="iterm")
    s.add_argument("--text")
    s.add_argument("--file")
    s.add_argument("--no-enter", action="store_true", help="paste without submitting")
    s.add_argument("--force", action="store_true", help="send even if the target does not look like Claude Code")
    s.add_argument("--keep-text", action="store_true", help="store the text in the log (off by default, texts can carry secrets)")
    s.add_argument("--list", action="store_true", help="list the sessions that can be reached")
    s.set_defaults(func=cmd_inject)

    for name, (_, said) in TOOLS.items():   # parsed by their own modules (main), listed here for --help
        sub.add_parser(name, help=said, add_help=False)

    s = sub.add_parser("merge", help="merge a pull request only when every check on its head passed")
    s.add_argument("numbers", nargs="+", metavar="number",
                   help="one pull request number, or several to merge in turn (cascade)")
    s.add_argument("--repo", help="owner/name (default: the repository of the current folder)")
    s.add_argument("--method", choices=("merge", "squash", "rebase", "auto"), default="merge",
                   help="auto: the first of merge, squash and rebase the repository allows")
    s.add_argument("--timeout", type=span("m"), default="30", metavar="TIME",
                   help="how long to wait for running checks, 90s, 40m or 2h; a bare number is minutes, where "
                        "checks' is seconds (default 30)")
    s.add_argument("--poll", type=float, default=20, help="seconds between checks")
    s.add_argument("--allow-no-checks", action="store_true",
                   help="merge a pull request that has no checks at all (one pull request only)")
    s.add_argument("--dependency-bump", choices=("patch", "minor"), default=None,
                   help="merge only a bot's update of lockfiles and manifests up to this level "
                        "(exit 6 otherwise; one pull request only)")
    s.add_argument("--dependency-follow", action="store_true",
                   help="with --dependency-bump, also accept a pin followed from entry to entry and another copy "
                        "of a named package that moves no further than the text names")
    s.add_argument("--bot", action="append", metavar="LOGIN",
                   help="another updater whose pull requests --dependency-bump may merge, by the login gh "
                        "prints (Dependabot and Renovate are known); repeatable")
    s.add_argument("--confirm-prod", action="store_true",
                   help="after the last merge, wait for that commit's checks and a deployment of it to succeed")
    s.add_argument("--follow-head", action="store_true",
                   help="merge whatever head is green at the end; without it a head that moves while this "
                        "waits ends it (exit 8) with nothing merged")
    s.add_argument("--refresh-checks-after", type=span("m"), default="2h", metavar="TIME",
                   help="when the checks began longer ago than this and the base has gained commits since, bring the "
                        "pull request up to date once and wait for new checks, 90m or 2h (default 2h)")
    s.add_argument("--prod-environment",
                   help="with --confirm-prod, keep only deployments whose environment name contains this")
    s.set_defaults(func=cmd_merge)

    from .open_pr import DEFAULT_TRIES, DEFAULT_WAIT_S   # the one place those numbers are written
    s = sub.add_parser("open-pr", help="open one pull request for a branch, or print the one already open")
    s.add_argument("--repo", help="owner/name (default: the repository of the current folder)")
    s.add_argument("--base", help="the branch to merge into (default: the repository's own default)")
    s.add_argument("--head", help="the branch to open it from (default: the one checked out here)")
    s.add_argument("--title", default="", help="the pull request's title")
    s.add_argument("--body", default="", help="its description")
    s.add_argument("--body-file", help="read the description from this file instead")
    s.add_argument("--draft", action="store_true", help="open it as a draft")
    s.add_argument("--tries", type=int, default=DEFAULT_TRIES,
                   help="how many times to try while the limit on creating things refuses")
    s.add_argument("--wait", type=float, default=DEFAULT_WAIT_S,
                   help="seconds between tries when GitHub sends no Retry-After of its own")
    s.set_defaults(func=cmd_open_pr)

    s = sub.add_parser("rescan", help="close and reopen a pull request once when its only red checks are runs "
                                      "that could not complete, and judge the new runs")
    s.add_argument("number", help="the pull request number")
    s.add_argument("--repo", help="owner/name (default: the repository of the current folder)")
    s.add_argument("--head", help="act only while this is the pull request's head (exit 8 otherwise)")
    s.add_argument("--title", default=None, help="a regular expression for a run's title that says the app could "
                                                 "not complete (default: 'could not complete', any case)")
    s.add_argument("--timeout", type=span("m"), default="30", metavar="TIME",
                   help="how long to wait for the new runs, 90s, 40m or 2h; a bare number is minutes (default 30)")
    s.add_argument("--poll", type=float, default=20, help="seconds between reads")
    s.set_defaults(func=cmd_rescan)

    s = sub.add_parser("stall", help="wait on a session's transcript until it finishes, stops on an "
                                      "error, or stalls (exit 0, 1 or 2)")
    s.add_argument("path", help="a transcript (.jsonl), a folder of them, or any file or folder a job writes")
    s.add_argument("--minutes", type=float, default=30, help="stalled after this long with no change")
    s.add_argument("--max-hours", type=float, default=12, help="give up after this long (exit 2)")
    s.add_argument("--done-file", help="a file the job writes when it is done, ends the wait once not empty")
    s.add_argument("--poll", type=float, default=60, help="seconds between checks")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_stall)

    s = sub.add_parser("layering", help="list a project's modules that reach no private marker "
                                        "(candidates to move into a package)")
    s.add_argument("root", help="the folder that holds the package")
    s.add_argument("--package", required=True, help="the top package to scan, e.g. app")
    s.add_argument("--marker", action="append", help="an import that means the private side, e.g. psycopg")
    s.add_argument("--skip", action="append", help="a module prefix to leave out, e.g. app.tests")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_layering)

    s = sub.add_parser("missing-names", help="list the names test files need that a base revision's modules "
                                             "do not have, before running them there")
    s.add_argument("--base", required=True, help="the revision the files will run against, e.g. origin/main")
    s.add_argument("--repo", help="the repository (default: the one holding the current folder)")
    s.add_argument("--path", action="append", help="another folder the files import from, relative to the repository")
    s.add_argument("files", nargs="+")
    s.set_defaults(func=cmd_missing_names)

    s = sub.add_parser("chat", help="start, show, end or list chats that run in tmux")
    s.add_argument("action", choices=("new", "show", "end", "list"))
    s.add_argument("name", nargs="?")
    s.add_argument("--cwd", default=".")
    s.add_argument("--args", default="", help="extra arguments for claude")
    s.add_argument("--trust", action="store_true", help="answer the trust-this-folder prompt with yes")
    s.add_argument("--no-show", action="store_true", help="do not open an iTerm2 window")
    s.add_argument("--wait", type=int, default=30)
    s.set_defaults(func=cmd_chat)

    s = sub.add_parser("tab-colors", help="give each chat tab in a shared iTerm2 window its own color")
    s.add_argument("--prefix", default="claude-", help="tmux session names that are chats")
    s.set_defaults(func=cmd_tab_colors)

    s = sub.add_parser("slots", help="Playwright MCP profile locks")
    s.add_argument("--root")
    s.add_argument("--first-free", action="store_true")
    s.add_argument("--release-stale", action="store_true")
    s.set_defaults(func=cmd_slots)

    s = sub.add_parser("restore", help="copy back missing chats from an archive")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--max", type=int, default=200)
    s.set_defaults(func=cmd_restore)

    s = sub.add_parser("unsaved", help="keep a hidden copy of a checkout's uncommitted files, and bring them back")
    s.add_argument("what", choices=["copy", "list", "restore", "prune"])
    s.add_argument("--folder", default=".", help="the git checkout (default: this folder)")
    s.add_argument("--copy", dest="ref", help="restore: this copy, as list prints it (default: the newest)")
    s.add_argument("--into", help="restore: write the files into this folder instead")
    s.add_argument("--days", type=float, default=unsaved.KEEP_DAYS, help="prune: delete copies older than this")
    s.add_argument("--dry-run", action="store_true", help="restore, prune: say what would happen")
    s.set_defaults(func=cmd_unsaved)

    s = sub.add_parser("sqlite-check", help="whether an SQLite database inside a container is intact")
    s.add_argument("container")
    s.add_argument("path", help="the database file's path inside the container")
    s.add_argument("--since", metavar="DURATION", help="also count the damage lines in the log over this time")
    s.add_argument("--engine", default="docker")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_sqlite_check)

    s = sub.add_parser("vec-fill", help="how much of a sqlite-vec table is empty blocks")
    s.add_argument("database")
    s.add_argument("--table", action="append", help="a vec0 table (default: every vec0 table in the database)")
    s.add_argument("--max-ratio", type=float, default=2.0,
                   help="exit 1 when a table holds more than this many times the blocks it needs")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_vec_fill)

    s = sub.add_parser("meter", help="what each chat spends: keep the status line, read the transcripts, "
                                     "collect telemetry, report")
    s.add_argument("what", choices=["statusline", "serve", "read", "env", "on", "prune", "report", "standing", "items", "fit",
                                     "keep", "spent", "limits"])
    s.add_argument("--limits-every", type=float, metavar="SECONDS",
                   help="serve: also keep how much of the limits is used, in tenths of a point, asked of Claude Code this often "
                        "(60 at least)")
    s.add_argument("--session", help="items: the conversation whose spend is split by the work items its turns name")
    s.add_argument("--folder", help="standing: read what a chat started in this folder loads (default: this folder)")
    s.add_argument("--days", type=float, default=1.0, help="report over this many days, or read only files written "
                                                           "in them (0 reads every file)")
    s.add_argument("--by", default="model", help="spent: how to add up, one or more of session_id, account, model, effort, "
                                                 "items and own, with commas between them")
    s.add_argument("--seconds", type=float, help="keep: stop after the piece in which this much time has passed, and let "
                                                 "the next run go on")
    s.add_argument("--port", type=int, default=4318)
    s.set_defaults(func=cmd_meter)

    s = sub.add_parser("mcp-containers", help="list or stop the MCP server containers no live chat runs")
    s.add_argument("--stop", action="store_true", help="stop the orphans (docker stop)")
    s.add_argument("--min-age", type=float, default=120, metavar="MINUTES",
                   help="leave a container younger than this alone (default 120)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_mcp_containers)

    s = sub.add_parser("container-recreate",
                       help="create a container again from a fresh pull of its image, keeping its settings and data")
    s.add_argument("name")
    s.add_argument("--wait", type=float, default=90.0, help="seconds the new container gets to answer (default 90)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_container_recreate)

    s = sub.add_parser("hook", help="run a Claude Code hook (reads the event on stdin)")
    s.add_argument("name", choices=("ask-what-you-need", "context-check", "context-mark", "no-session-links",
                                    "public-voice", "protected-checkouts", "plain-voice", "open-question",
                                    "merge-gate", "held-worktrees", "conflict-markers", "guarded-labels", "kept-out", "no-restore", "mail-guard", "wide-kill",
                                    "clock-ahead", "relative-time", "stale-status", "stray-refs", "raise-gate",
                                    "rtk-rewrite", "chain", "zulu-time", "permission-request", "unexplained-words"))
    s.add_argument("--refuse-coauthor", action="store_true", help="no-session-links also refuses a Claude co-author line")
    s.set_defaults(func=cmd_hook)

    s = sub.add_parser("unwrap-github", help="join the broken paragraphs in what you posted on GitHub")
    s.add_argument("--repo", action="append", help="owner/name (repeatable); every owned one when absent")
    s.add_argument("--apply", action="store_true", help="rewrite them; without it, only report")
    s.add_argument("--limit", type=int, default=None, help="stop after this many")
    s.set_defaults(func=cmd_unwrap_github)

    s = sub.add_parser("install", help="install the skills, or the hooks into settings.json")
    s.add_argument("what", choices=("skills", "hooks"))
    s.add_argument("--dest", default="~/.claude/skills")
    s.add_argument("--force", action="store_true")
    s.add_argument("--settings", default="~/.claude/settings.json")
    s.add_argument("--only", nargs="*", default=[], choices=list(HOOKS))
    s.add_argument("--write", action="store_true")
    s.set_defaults(func=cmd_install)

    s = sub.add_parser("rover", help="where the rover scripts are, or launch a mission detached")
    s.add_argument("action", choices=("path", "launch"))
    s.add_argument("payload", nargs="?", default="mission.sh")
    s.set_defaults(func=cmd_rover)
    return p


#: commands whose module parses its own arguments: name -> (module, one line for --help)
TOOLS = {"union": ("union", "settle a rebase conflict where both sides only added lines"),
         "share-files": ("share_files", "let a new git worktree share equal files with another checkout (APFS)"),
         "left-browsers": ("left_browsers", "list test browsers that go on running after the program that started them"),
         "secret-shapes": ("secret_shapes", "refuse commits that add a line of a known secret shape"),
         "secret-lines": ("secret_lines", "which lines of a text show a password or key, never the value"),
         "mutate": ("mutate", "change code on purpose and check the tests catch it"),
         "plan-apply": ("plan_apply", "apply a written plan's Write and Edit steps exactly"),
         "folder-history": ("folder_history", "keep a git history of a folder of text files, with a private copy"),
         "research": ("research", "keep a research that many helpers do as a tree, in plain files"),
         "heavy": ("heavy", "run heavy jobs one at a time across chats, under a memory cap"),
         "answer-sizes": ("answer_sizes", "how long each tool's answers were, read from the transcripts"),
         "checks": ("checks", "wait for a pull request's checks over REST: 0 passed, 3 failed, 4 unreadable, 2 still running"),
         "ci-run": ("ci_run", "wait for a pull request's workflow run, re-run only a job its runner lost, merge, see it deployed"),
         "runner-diag": ("runner_diag", "steps of a self-hosted runner's jobs that ran far longer than in the last green run"),
         "pr-gate": ("pr_gate", "run a pull request's checks locally at its own head, under a machine lock, with a canary"),
         "restack": ("restack", "rebuild a stack of branches on a new base, settling add-only conflicts"),
         "detach": ("detach", "start a command in its own session, so it outlives the chat"),
         "jobs": ("jobs", "the detached jobs that have not ended, and the ones a restart of the machine ended"),
         "npm-lock": ("npm_lock", "repair an npm lock file against its open security alerts, by the smallest change"),
         "own-share": ("own_share", "run a command so that macOS gives it a share of the processor of its own"),
         "closed-box": ("closed_box", "run a command in a box that refuses every way out it does not name, or prove such a box"),
         "look": ("look", "pictures of web pages at a phone's size, each button's states, and broken layout"),
         "adb-reach": ("adb", "reach an Android device over adb again after a restart undid tcpip"),
         "adb-log": ("adb_log", "cut the adb server's log when it is over a size, while the server runs"),
         "log-cap": ("log_cap", "cut logs that are over a size, keeping each one's end, while their writers run"),
         "log-end": ("log_end", "how a command ended, from its log: the failures and the last lines, no secret"),
         "model-prices": ("model_prices", "what every Claude model costs, read from the public price page and kept as one table"),
         "pick-worker": ("pick_worker", "which model does a job, chosen by a program from what each one got right lately"),
         "messages": ("messages", "what the person typed into chats, and the conversation around it"),
         "tracebacks": ("tracebacks", "Python tracebacks in log files, new since an offset, grouped"),
         "changelog": ("changelog", "the pull requests merged between two commits, oldest first"),
         "changelog-files": ("changelog_files", "a change says what it does in a file of its own, and a release gathers them"),
         "mcp-share": ("mcp_share", "run one copy of a stdio MCP server for every session, started when it is used"),
         "mcp-park": ("mcp_park", "move MCP servers between the configuration and a parked file, or keep only some"),
         "instructions": ("instruction_history", "what changed in the instruction files a chat loaded, from kept copies"),
         "chain-step": ("chain_step", "take one step out of the hook chain and put it back, with the reason written down"),
         "go-facts": ("go_facts", "the checkable facts of a branch tested at one commit and merged at another"),
         "pr-changes": ("pr_changes", "what the open pull requests change, by file and function, against a text"),
         "pr-list": ("pr_list", "every pull request gh lists, never only the newest page, or a reason"),
         "removed-work": ("removed_work", "recent commits whose lines a change would mostly remove, for a reviewer"),
         "moved-text": ("moved_text", "the sentences a text lost when it was split into several files"),
         "risky-lines": ("risky_lines", "lines of a change that delete for good, publish or decide who signs in"),
         "read-change": ("read_change", "a fresh Claude reads one change in a closed folder and says whether to hold it"),
         "fork-guard": ("fork_guard", "scheduled workflows that act on the repository without a fork guard"),
         "package-coverage": ("package_coverage", "whether a project uses what its packages export, and runs "
                                                  "their newest versions"),
         "paper": ("papers", "save the first free copy of a scientific paper that is a PDF, or say what stopped each"),
         "email-reply": ("mail_reply", "show the reply to a Gmail thread, and send it only with --send")}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in TOOLS:
        import importlib   # noqa: PLC0415
        mod = importlib.import_module(f"claude_ops.{TOOLS[argv[0]][0]}")
        return mod.main(argv[1:])
    a = build_parser().parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
