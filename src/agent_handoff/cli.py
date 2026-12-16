"""``handoff`` command-line interface.

Source agents call ``checkpoint``; the developer calls ``show``/``approve``/
``reject``; destination agents call ``inbox``/``resume``/``start``/``complete``.

``approve`` refuses to run non-interactively or from inside an agent session.
Agents execute commands without a terminal, so they cannot approve their own
handoffs.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

from .agents import KNOWN_AGENTS, UnknownAgent, detect_current_agent, resolve_agent, running_inside_agent
from .models import CheckpointInput, HandoffPackage, HandoffSummary, HandoffTrigger
from .security import SecretLeakError
from .service import HandoffConfig, HandoffError, HandoffService, load_checkpoint_input
from .state import HandoffStatus, InvalidTransition
from .storage import ConcurrentModification, NotFound

# Indirection points so tests can simulate a terminal.
is_interactive: Callable[[], bool] = lambda: sys.stdin.isatty() and sys.stdout.isatty()  # noqa: E731
prompt: Callable[[str], str] = input

TEMPLATE = {
    "objective": "Add rate limiting to the public API",
    "original_instructions": "Use a token bucket per API key; 100 req/min default.",
    "summary": "Middleware written and wired in; tests for burst behaviour still failing.",
    "status": "interrupted",
    "completed_tasks": ["Implemented TokenBucket class in app/ratelimit.py"],
    "current_task": "Fix burst test in tests/test_ratelimit.py",
    "pending_tasks": ["Add per-key overrides", "Document configuration"],
    "decisions": [{"summary": "In-memory buckets for now", "rationale": "Single instance deployment"}],
    "constraints": ["Do not add Redis yet"],
    "known_issues": [
        {
            "description": "test_burst fails: refill happens before first request",
            "attempted_fixes": ["Moved refill after consume"],
        }
    ],
    "test_results": [{"command": "pytest tests/test_ratelimit.py", "outcome": "failed", "summary": "1 failed, 6 passed"}],
    "dependencies": [],
    "next_steps": ["Fix refill ordering", "Run full test suite"],
    "files_touched": ["app/ratelimit.py", "app/main.py", "tests/test_ratelimit.py"],
}


def _developer() -> str:
    try:
        return f"developer:{getpass.getuser()}"
    except Exception:
        return "developer"


def _service(args: argparse.Namespace) -> HandoffService:
    return HandoffService(HandoffConfig.for_project(args.project))


def _id(svc: HandoffService, ref: str) -> str:
    return svc.resolve_id(ref)


def _fmt_summary(s: HandoffSummary) -> str:
    dest = s.destination_agent.agent if s.destination_agent else "-"
    return (
        f"{s.handoff_id[:12]}  {s.status.value:<16} {s.source_agent.agent:>12} -> {dest:<12} "
        f"{s.created_at:%Y-%m-%d %H:%M}  {s.objective[:60]}"
    )


def _format_relative_expiry(expires_at: datetime, now: datetime) -> str:
    seconds = (expires_at - now).total_seconds()
    minutes = int(abs(seconds) // 60)
    days, remainder = divmod(minutes, 24 * 60)
    hours, minutes = divmod(remainder, 60)
    if days:
        duration = f"{days}d {hours}h"
    elif hours:
        duration = f"{hours}h" + (f" {minutes}m" if minutes else "")
    elif minutes:
        duration = f"{minutes}m"
    else:
        return "in less than a minute" if seconds > 0 else "expired less than a minute ago"
    return f"in {duration}" if seconds > 0 else f"expired {duration} ago"


def _print_review(pkg: HandoffPackage, s: HandoffSummary) -> None:
    p = print
    p(f"Handoff     {s.handoff_id}")
    p(f"Status      {s.status.value}   (revision {s.checkpoint_revision})")
    p(f"Trigger     {pkg.trigger.value}")
    p(f"Source      {pkg.source_agent.agent} ({pkg.source_agent.provider})")
    if pkg.destination_agent:
        p(f"Destination {pkg.destination_agent.agent}")
    if s.expires_at:
        expiry = s.expires_at.astimezone(timezone.utc)
        relative = _format_relative_expiry(expiry, datetime.now(timezone.utc))
        p(f"Expires     {expiry:%Y-%m-%d %H:%M} UTC ({relative})")
    p("")
    p(f"Objective:  {pkg.task.objective}")
    if pkg.task.summary:
        p(f"Summary:    {pkg.task.summary}")
    p("")
    p("Completed:")
    for t in pkg.progress.completed_tasks or []:
        p(f"  [x] {t.description}")
    if pkg.progress.current_task:
        p(f"  [~] {pkg.progress.current_task.description}  (in progress)")
    p("Pending:")
    for t in pkg.progress.pending_tasks:
        p(f"  [ ] {t.description}")
    p("")
    ws = pkg.workspace
    p(f"Workspace:  {ws.working_directory}  branch={ws.git_branch}  head={(ws.head_commit or '-')[:10]}")
    for c in ws.changes:
        flag = "" if c.provenance.value == "verified" else f"  <{c.provenance.value}>"
        sens = "  <sensitive: content withheld>" if c.sensitive else ""
        p(f"  {c.change_type:<10} {c.path}{flag}{sens}")
    if pkg.decisions:
        p("Decisions:")
        for d in pkg.decisions:
            p(f"  - {d.summary}")
    if pkg.known_issues:
        p("Known issues:")
        for i in pkg.known_issues:
            p(f"  - {i.description}")
    if pkg.test_results:
        p("Tests:")
        for t in pkg.test_results:
            p(f"  - {t.command}: {t.outcome} ({t.source})")
    p("Next steps:")
    for n in pkg.next_steps:
        p(f"  - {n}")
    if pkg.continuation_instructions:
        p(f"Developer instructions: {pkg.continuation_instructions}")
    if pkg.validation:
        p("Validation:")
        for f in pkg.validation:
            p(f"  [{f.severity}] {f.code}: {f.message}")
    p(f"Agents available: {', '.join(sorted(KNOWN_AGENTS))}")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def cmd_init(args: argparse.Namespace) -> int:
    svc = _service(args)
    print(f"Handoff store ready at {svc.config.home}")
    return 0


def cmd_template(args: argparse.Namespace) -> int:
    print(json.dumps(TEMPLATE, indent=2))
    return 0


def cmd_schema(args: argparse.Namespace) -> int:
    model = HandoffPackage if args.which == "package" else CheckpointInput
    print(json.dumps(model.model_json_schema(), indent=2))
    return 0


def _read_input(args: argparse.Namespace) -> CheckpointInput:
    if args.from_file:
        text = sys.stdin.read() if args.from_file == "-" else Path(args.from_file).read_text(encoding="utf-8")
        return load_checkpoint_input(text)
    if not args.objective:
        raise HandoffError("provide --from FILE (see `handoff template`) or at least --objective")
    return CheckpointInput(
        objective=args.objective,
        summary=args.summary or "",
        pending_tasks=args.pending or [],
        next_steps=args.next or [],
    )


def _source_agent(args: argparse.Namespace):
    if args.agent:
        return resolve_agent(args.agent, args.session)
    detected = detect_current_agent()
    if detected:
        return detected
    raise HandoffError("could not detect the source agent; pass --agent")


def cmd_checkpoint(args: argparse.Namespace) -> int:
    svc = _service(args)
    data = _read_input(args)
    s = svc.create_handoff(
        data,
        _source_agent(args),
        HandoffTrigger(args.trigger),
        actor=f"agent:{args.agent}" if args.agent else _developer(),
        idempotency_key=args.idempotency_key,
        test_command=args.test_command,
        ttl=timedelta(hours=args.ttl_hours) if args.ttl_hours else None,
    )
    pkg = svc.get_package(s.handoff_id)
    print(f"Checkpoint saved. Handoff {s.handoff_id} is {s.status.value}.")
    for f in pkg.validation:
        print(f"  [{f.severity}] {f.code}: {f.message}")
    print("")
    print("Nothing has been sent to another agent. The developer must review and approve:")
    print(f"  handoff show {s.handoff_id[:12]}")
    print(f"  handoff approve {s.handoff_id[:12]} --to <agent>")
    return 0


def cmd_recheckpoint(args: argparse.Namespace) -> int:
    svc = _service(args)
    s = svc.recheckpoint(_id(svc, args.id), _read_input(args), actor=_developer(), test_command=args.test_command)
    print(f"Handoff {s.handoff_id[:12]} now at revision {s.checkpoint_revision}; status {s.status.value}.")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    svc = _service(args)
    statuses = [HandoffStatus(x.upper()) for x in args.status] if args.status else None
    rows = svc.list_handoffs(statuses, all_projects=args.all)
    if not rows:
        print("No handoffs.")
    for s in rows:
        print(_fmt_summary(s))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    svc = _service(args)
    hid = _id(svc, args.id)
    pkg = svc.get_package(hid, args.revision)
    if args.json:
        print(pkg.model_dump_json(indent=2))
        return 0
    _print_review(pkg, svc.get_summary(hid))
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    if running_inside_agent() or not is_interactive():
        print(
            "Refusing to approve: approval must be given by the developer in an interactive terminal,\n"
            "not by an agent or a script. Run this command yourself.",
            file=sys.stderr,
        )
        return 3
    svc = _service(args)
    hid = _id(svc, args.id)
    summary = svc.get_summary(hid)
    if summary.status != HandoffStatus.PENDING_APPROVAL:
        raise HandoffError(f"handoff is {summary.status.value}, not PENDING_APPROVAL")
    dest = resolve_agent(args.to)
    instructions = args.instructions
    if args.instructions_file:
        instructions = Path(args.instructions_file).read_text(encoding="utf-8")
    _print_review(svc.get_package(hid), summary)
    print("")
    print(f"Destination: {dest.agent} ({dest.provider})")
    if instructions:
        print(f"Your instructions: {instructions}")
    answer = prompt(f"Type '{hid[:8]}' to approve this handoff (anything else aborts): ").strip()
    if answer != hid[:8]:
        print("Not approved. Nothing was sent.")
        return 1
    svc.approve(
        hid,
        actor=_developer(),
        destination=dest,
        continuation_instructions=instructions,
        reviewed_revision=summary.checkpoint_revision,
    )
    print("Approved.")
    if args.no_dispatch:
        print(f"Deliver later with: handoff dispatch {hid[:12]}")
        return 0
    path = svc.dispatch(hid, actor=_developer())
    print(f"Delivered to {dest.agent}'s mailbox: {path}")
    print("")
    print(f"In {dest.agent}, ask it to run:")
    print(f"  handoff resume {hid[:12]} --agent {dest.agent}")
    return 0


def cmd_dispatch(args: argparse.Namespace) -> int:
    svc = _service(args)
    hid = _id(svc, args.id)
    path = svc.dispatch(hid, actor=_developer())
    print(f"Delivered: {path}")
    return 0


def cmd_reject(args: argparse.Namespace) -> int:
    svc = _service(args)
    s = svc.reject(_id(svc, args.id), actor=_developer(), reason=args.reason)
    print(f"Handoff {s.handoff_id[:12]} rejected.")
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    svc = _service(args)
    s = svc.cancel(_id(svc, args.id), actor=_developer(), reason=args.reason)
    print(f"Handoff {s.handoff_id[:12]} cancelled.")
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    svc = _service(args)
    rows = svc.inbox(args.agent)
    if not rows:
        print(f"No handoffs waiting for {args.agent}.")
    for s in rows:
        print(_fmt_summary(s))
    return 0


def _session(args: argparse.Namespace) -> str:
    if args.session:
        return args.session
    detected = detect_current_agent()
    if detected and detected.agent == args.agent and detected.session_id:
        return detected.session_id
    return os.environ.get("AGENT_HANDOFF_SESSION") or uuid.uuid4().hex[:12]


def cmd_resume(args: argparse.Namespace) -> int:
    svc = _service(args)
    if args.id:
        hid = _id(svc, args.id)
    else:
        waiting = [s for s in svc.inbox(args.agent) if s.status == HandoffStatus.DISPATCHED]
        if not waiting:
            print(f"No dispatched handoffs waiting for {args.agent}.")
            return 1
        if len(waiting) > 1:
            print("Several handoffs are waiting; pass one id:")
            for s in waiting:
                print(_fmt_summary(s))
            return 1
        hid = waiting[0].handoff_id
    received = svc.receive(hid, args.agent)
    session = _session(args)
    print(received.briefing)
    print("")
    print(f"Package files: {received.mailbox_path}")
    if args.no_ack:
        print("(not acknowledged; run `handoff ack` when ready)")
        return 0
    ack = svc.acknowledge(hid, args.agent, session)
    note = " (already acknowledged by this session)" if ack.already_acknowledged else ""
    print(f"Acknowledged as {args.agent} session {session}{note}.")
    print(f"Use --session {session} with `handoff start` and `handoff complete`.")
    return 0


def cmd_ack(args: argparse.Namespace) -> int:
    svc = _service(args)
    session = _session(args)
    ack = svc.acknowledge(_id(svc, args.id), args.agent, session)
    print(f"{ack.status.value}; session {session}{' (repeat)' if ack.already_acknowledged else ''}")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    svc = _service(args)
    s = svc.start(_id(svc, args.id), args.agent, args.session)
    print(f"Handoff {s.handoff_id[:12]} is {s.status.value}.")
    return 0


def cmd_complete(args: argparse.Namespace) -> int:
    svc = _service(args)
    s = svc.complete(_id(svc, args.id), args.agent, args.session, args.summary)
    print(f"Handoff {s.handoff_id[:12]} is {s.status.value}.")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    svc = _service(args)
    report = svc.verify(_id(svc, args.id))
    if args.json:
        print(report.model_dump_json(indent=2))
    else:
        for m in report.messages:
            print(m)
    return 0 if report.clean else 2


def cmd_events(args: argparse.Namespace) -> int:
    svc = _service(args)
    for e in svc.events(_id(svc, args.id)):
        trans = f"{e.from_status or ''}->{e.to_status}" if e.to_status else ""
        print(f"{e.at:%Y-%m-%d %H:%M:%S}  {e.kind:<22} {trans:<34} {e.actor}  {json.dumps(e.detail) if e.detail else ''}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import secrets

    import uvicorn

    from .api import create_app

    token = secrets.token_urlsafe(24)
    app = create_app(HandoffConfig.for_project(args.project), approval_token=token)
    print(f"Approval token (enter it in the UI to approve handoffs; never stored on disk): {token}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="handoff", description="Developer-approved handoffs between AI coding agents.")
    ap.add_argument("--project", default=".", help="project directory (default: current)")
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the .agent-handoff store").set_defaults(fn=cmd_init)
    sub.add_parser("template", help="print an example checkpoint input").set_defaults(fn=cmd_template)
    sp = sub.add_parser("schema", help="print JSON schema")
    sp.add_argument("which", choices=["package", "input"], nargs="?", default="package")
    sp.set_defaults(fn=cmd_schema)

    def add_input(p: argparse.ArgumentParser) -> None:
        p.add_argument("--from", dest="from_file", help="checkpoint input JSON file, or '-' for stdin")
        p.add_argument("--objective")
        p.add_argument("--summary")
        p.add_argument("--pending", action="append", help="pending task (repeatable)")
        p.add_argument("--next", action="append", help="next step (repeatable)")
        p.add_argument("--test-command", help="run this test command and record the real result")

    cp = sub.add_parser("checkpoint", help="save progress and queue a handoff for approval")
    cp.add_argument("--agent", help=f"source agent ({', '.join(KNOWN_AGENTS)}); auto-detected if possible")
    cp.add_argument("--session", help="source agent session id")
    cp.add_argument("--trigger", default="manual", choices=[t.value for t in HandoffTrigger])
    cp.add_argument("--idempotency-key")
    cp.add_argument("--ttl-hours", type=float)
    add_input(cp)
    cp.set_defaults(fn=cmd_checkpoint)

    rp = sub.add_parser("recheckpoint", help="capture a new revision of a pending handoff")
    rp.add_argument("id")
    add_input(rp)
    rp.set_defaults(fn=cmd_recheckpoint)

    lp = sub.add_parser("list", help="list handoffs")
    lp.add_argument("--status", action="append")
    lp.add_argument("--all", action="store_true", help="all projects in this store")
    lp.set_defaults(fn=cmd_list)

    sp = sub.add_parser("show", help="review a handoff")
    sp.add_argument("id")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--revision", type=int)
    sp.set_defaults(fn=cmd_show)

    ap_ = sub.add_parser("approve", help="(developer) approve and deliver a handoff")
    ap_.add_argument("id")
    ap_.add_argument("--to", required=True, help="destination agent")
    ap_.add_argument("--instructions", help="continuation instructions for the destination agent")
    ap_.add_argument("--instructions-file")
    ap_.add_argument("--no-dispatch", action="store_true")
    ap_.set_defaults(fn=cmd_approve)

    for name, fn, h in [("reject", cmd_reject, "reject a handoff"), ("cancel", cmd_cancel, "cancel a handoff")]:
        p = sub.add_parser(name, help=h)
        p.add_argument("id")
        p.add_argument("--reason")
        p.set_defaults(fn=fn)

    dp = sub.add_parser("dispatch", help="(re)deliver an approved handoff")
    dp.add_argument("id")
    dp.set_defaults(fn=cmd_dispatch)

    ip = sub.add_parser("inbox", help="handoffs delivered to an agent")
    ip.add_argument("--agent", required=True)
    ip.set_defaults(fn=cmd_inbox)

    rs = sub.add_parser("resume", help="(destination agent) load, verify and acknowledge a handoff")
    rs.add_argument("id", nargs="?")
    rs.add_argument("--agent", required=True)
    rs.add_argument("--session")
    rs.add_argument("--no-ack", action="store_true")
    rs.set_defaults(fn=cmd_resume)

    ak = sub.add_parser("ack", help="acknowledge receipt")
    ak.add_argument("id")
    ak.add_argument("--agent", required=True)
    ak.add_argument("--session")
    ak.set_defaults(fn=cmd_ack)

    for name, fn in [("start", cmd_start), ("complete", cmd_complete)]:
        p = sub.add_parser(name)
        p.add_argument("id")
        p.add_argument("--agent", required=True)
        p.add_argument("--session", required=True)
        if name == "complete":
            p.add_argument("--summary")
        p.set_defaults(fn=fn)

    vp = sub.add_parser("verify", help="compare checkpoint with the live workspace")
    vp.add_argument("id")
    vp.add_argument("--json", action="store_true")
    vp.set_defaults(fn=cmd_verify)

    ep = sub.add_parser("events", help="audit log for a handoff")
    ep.add_argument("id")
    ep.set_defaults(fn=cmd_events)

    sv = sub.add_parser("serve", help="run the local HTTP API")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8765)
    sv.set_defaults(fn=cmd_serve)
    return ap


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (
        HandoffError,
        NotFound,
        UnknownAgent,
        InvalidTransition,
        ConcurrentModification,
        SecretLeakError,
        ValidationError,
        json.JSONDecodeError,
    ) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
