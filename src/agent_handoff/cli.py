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
import subprocess
import sys
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

from .adapters import all_adapters, default_server_argv, get_adapter
from .agents import UnknownAgent, detect_current_agent, known_agents, resolve_agent, running_inside_agent
from .models import CheckpointInput, HandoffPackage, HandoffSummary, HandoffTrigger
from .security import SecretLeakError
from .service import HandoffConfig, HandoffError, HandoffService, load_checkpoint_input
from .state import HandoffStatus, InvalidTransition
from .storage import ConcurrentModification, NotFound, ProjectBusy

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


def _print_review(pkg: HandoffPackage, s: HandoffSummary) -> None:
    p = print
    p(f"Handoff     {s.handoff_id}")
    p(f"Status      {s.status.value}   (revision {s.checkpoint_revision})")
    p(f"Trigger     {pkg.trigger.value}")
    p(f"Source      {pkg.source_agent.agent} ({pkg.source_agent.provider})")
    if pkg.destination_agent:
        p(f"Destination {pkg.destination_agent.agent}")
    if s.expires_at:
        p(f"Expires     {s.expires_at:%Y-%m-%d %H:%M} UTC")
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
    p(f"Agents available: {', '.join(sorted(known_agents()))}")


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


def _refuse_unless_developer(action: str) -> bool:
    if running_inside_agent() or not is_interactive():
        print(
            f"Refusing to {action}: this must be done by the developer in an interactive terminal,\n"
            "not by an agent or a script. Run this command yourself.",
            file=sys.stderr,
        )
        return True
    return False


def _print_next_steps(svc: HandoffService, hid: str, agent: str) -> None:
    adapter = get_adapter(agent)
    print("")
    print(f"Next, start {adapter.display_name if adapter else agent} in this project and tell it:")
    print(f"  {adapter.resume_prompt(hid) if adapter else f'Run: handoff resume {hid[:12]} --agent {agent}'}")
    if adapter and adapter.find_executable() and adapter.headless_command(hid):
        print("")
        print(f"Or launch it headless now (you watch the output):  handoff launch {hid[:12]} --execute")


def cmd_approve(args: argparse.Namespace) -> int:
    if _refuse_unless_developer("approve"):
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
    _print_next_steps(svc, hid, dest.agent)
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


def cmd_agents(args: argparse.Namespace) -> int:
    statuses = [a.detect() for a in all_adapters()]
    if args.json:
        print(json.dumps([s.to_dict() for s in statuses], indent=2))
        return 0
    for st in statuses:
        state = f"installed ({st.version})" if st.installed else "not installed"
        print(f"{st.agent:<12} {st.display_name:<14} {state}")
        print(f"{'':<12} capabilities: {', '.join(st.capabilities)}")
        for n in st.notes:
            print(f"{'':<12} note: {n}")
    return 0


def cmd_connect(args: argparse.Namespace) -> int:
    adapter = get_adapter(args.agent)
    if adapter is None:
        raise UnknownAgent(f"unknown agent '{args.agent}'")
    root = str(HandoffConfig.for_project(args.project).project_root)
    setup = adapter.setup(default_server_argv(root, adapter.agent))
    print(f"Connecting {adapter.display_name} to this project. Nothing is changed for you; run or paste these yourself.\n")
    if setup.mcp_command:
        print("1. Register the handoff MCP server:")
        print("   " + subprocess.list2cmdline(setup.mcp_command))
        print("")
    if setup.mcp_config_snippet:
        print("   ...or add it to the config file directly:")
        print(setup.mcp_config_snippet)
        print("")
    if setup.guard_snippet:
        print("2. Optional: block edits while another agent owns this project:")
        print(setup.guard_snippet)
        print("")
    if setup.monitor_snippet:
        print("3. Optional: usage monitoring (merge into the same file if it exists):")
        print(setup.monitor_snippet)
        print("")
    for n in setup.notes:
        print(f"Note: {n}")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import run_stdio

    run_stdio(HandoffConfig.for_project(args.project), args.agent)
    return 0


def cmd_guard(args: argparse.Namespace) -> int:
    """PreToolUse-style hook: exit 2 (block) if another agent owns the
    project. Fails open on internal errors so a bug here never locks the
    developer out of their own agent."""
    try:
        if not sys.stdin.isatty():
            sys.stdin.read()  # hook payload; not needed beyond draining
        svc = _service(args)
        try:
            allowed, why = svc.edit_allowed(args.agent)
        finally:
            svc.close()
    except Exception as e:  # noqa: BLE001
        print(f"handoff guard: check skipped ({e})", file=sys.stderr)
        return 0
    if allowed:
        return 0
    print(why, file=sys.stderr)
    return 2


def _read_hook_payload() -> dict:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def _hook_project(args: argparse.Namespace, payload: dict) -> str:
    # An explicit --project wins; otherwise the agent's working directory.
    if args.project != ".":
        return args.project
    return str(payload.get("cwd") or ".")


def cmd_hook(args: argparse.Namespace) -> int:
    """Usage-monitoring hook for Claude Code and Codex.

    Always exits 0: a monitoring problem must never block or break the
    developer's agent session. Errors go to stderr (and nowhere else)."""
    from .monitoring import (
        normalize_claude_stop_failure,
        normalize_codex_interrupt,
        normalize_codex_post_model_request,
    )
    from .usage import UsageMonitor

    try:
        payload = _read_hook_payload()
        svc = HandoffService(HandoffConfig.for_project(_hook_project(args, payload)))
    except Exception as e:  # noqa: BLE001
        print(f"handoff hook: skipped ({e})", file=sys.stderr)
        return 0
    out: str | None = None
    try:
        mon = UsageMonitor(svc)
        agent, event = args.agent, args.event
        session = str(payload.get("session_id") or "") or None
        if event == "UserPromptSubmit":
            if session:
                mon.record_prompt(agent, session, str(payload.get("prompt") or ""))
            reminder = mon.reminder_for(agent)
            if reminder:
                out = json.dumps(
                    {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": reminder}}
                )
        elif event == "Stop":
            if session:
                mon.record_agent_message(agent, session, str(payload.get("last_assistant_message") or ""))
        elif agent == "claude-code" and event == "StopFailure":
            # Here last_assistant_message is the API error text, not Claude's
            # work; keep the message recorded by the last Stop hook instead.
            mon.handle(normalize_claude_stop_failure(payload))
        elif agent == "codex" and event == "PostModelRequest":
            ev = normalize_codex_post_model_request(payload)
            if ev:
                mon.handle(ev)
        elif agent == "codex" and event == "Interrupt":
            mon.handle(normalize_codex_interrupt(payload))
        else:
            print(f"handoff hook: nothing to do for {agent} {event}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"handoff hook: skipped ({e})", file=sys.stderr)
    finally:
        svc.close()
    if out:
        print(out)
    elif args.agent == "codex" and args.event == "Stop":
        print("{}")  # Codex expects JSON on stdout from Stop hooks
    return 0


def cmd_statusline(args: argparse.Namespace) -> int:
    """Claude Code status line: records documented usage levels and prints
    a short summary. Optionally wraps the developer's existing command."""
    from .monitoring import parse_claude_rate_limits
    from .usage import UsageMonitor

    raw = ""
    try:
        raw = sys.stdin.read() if sys.stdin is not None and not sys.stdin.isatty() else ""
    except Exception:  # noqa: BLE001
        pass
    wrapped = ""
    if args.wrap:
        try:
            r = subprocess.run(args.wrap, shell=True, input=raw, capture_output=True, text=True, timeout=10)
            wrapped = r.stdout.rstrip("\n")
        except Exception:  # noqa: BLE001
            wrapped = ""
    ours = ""
    try:
        payload = json.loads(raw) if raw.strip() else {}
        svc = HandoffService(HandoffConfig.for_project(_hook_project(args, payload)))
        try:
            mon = UsageMonitor(svc)
            levels = parse_claude_rate_limits(payload, args.agent)
            mon.record_levels(levels)
            ours = mon.status_line(args.agent, levels)
        finally:
            svc.close()
    except Exception as e:  # noqa: BLE001
        print(f"handoff statusline: {e}", file=sys.stderr)
    print(" | ".join(x for x in (wrapped, ours) if x))
    return 0


def cmd_usage(args: argparse.Namespace) -> int:
    from .usage import UsageMonitor

    svc = _service(args)
    try:
        data = UsageMonitor(svc).summary(args.limit)
    finally:
        svc.close()
    if args.json:
        print(json.dumps(data, indent=2, default=str))
        return 0
    print("Usage levels (as last reported by the agent):")
    if not data["levels"]:
        print("  none reported. Claude Code reports them through the status line; see `handoff connect claude-code`.")
    for lv in data["levels"]:
        resets = f", resets {lv['resets_at']:%Y-%m-%d %H:%M} UTC" if lv["resets_at"] else ""
        print(f"  {lv['agent']:<12} {lv['window']:<12} {lv['used_percentage']:5.1f}%{resets}")
    print("\nRecent usage events:")
    if not data["events"]:
        print("  none")
    for e in data["events"]:
        hid = f" -> handoff {e['handoff_id'][:8]}" if e["handoff_id"] else ""
        print(f"  {e['at']:%Y-%m-%d %H:%M} {e['agent']:<12} {e['signal']:<20} [{e['reliability']}] {e['action']}{hid}")
        print(f"      {e['summary']}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    svc = _service(args)
    st = svc.project_status()
    if not st["locked"]:
        print("No agent currently owns this project.")
    else:
        print(f"Owned by {st['agent']} via handoff {st['handoff_id'][:12]} ({st['status']}), since {st['acquired_at']}")
    return 0


def cmd_launch(args: argparse.Namespace) -> int:
    svc = _service(args)
    hid = _id(svc, args.id)
    extra = args.extra
    cmd = svc.launch_command(hid, extra)
    if not args.execute:
        print("Headless command (not run; add --execute to run it here):")
        print("  " + subprocess.list2cmdline(cmd))
        return 0
    if _refuse_unless_developer("launch an agent"):
        return 3
    code = svc.launch(hid, actor=_developer(), extra_args=extra)
    print(f"\n{cmd[0]} exited with code {code}. Check progress with: handoff show {hid[:12]}")
    return code


def cmd_reopen(args: argparse.Namespace) -> int:
    svc = _service(args)
    s = svc.reopen(_id(svc, args.id), actor=_developer())
    print(f"Handoff {s.handoff_id[:12]} is back in {s.status.value}. Approve it again, to the same or another agent:")
    print(f"  handoff approve {s.handoff_id[:12]} --to <agent>")
    return 0


def cmd_fail(args: argparse.Namespace) -> int:
    svc = _service(args)
    s = svc.fail(_id(svc, args.id), actor=_developer(), reason=args.reason)
    print(f"Handoff {s.handoff_id[:12]} marked FAILED; the project lock is released. Use `handoff reopen` to retry.")
    return 0


def _print_recovery(rep, verbose: bool = True) -> None:
    def short(items):
        return ", ".join(x[:12] if "/" not in x else x.split("/")[0] + "/" + x.split("/")[1][:12] for x in items)

    lines = [
        (rep.expired, "expired (deadline passed)"),
        (rep.interrupted_checkpoints, "interrupted checkpoints marked failed"),
        (rep.finished_deliveries, "interrupted deliveries completed"),
        (rep.removed_mailbox_entries, "stale mailbox entries removed"),
        (rep.removed_temp_dirs, "half-written mailbox temp dirs removed"),
    ]
    for items, label in lines:
        if items:
            print(f"repaired: {len(items)} {label}: {short(items)}")
    for hid in rep.needs_dispatch:
        print(f"action needed: {hid[:12]} is approved but not delivered. Run `handoff dispatch {hid[:12]}`.")
    for hid in rep.possibly_abandoned:
        print(
            f"check: {hid[:12]} has been IN_PROGRESS with no activity for a long time. If the agent session died, "
            f"run `handoff fail {hid[:12]} --reason ...` and then `handoff reopen {hid[:12]}`."
        )
    for e in rep.errors:
        print(f"error: {e}")
    if verbose and not (rep.repaired or rep.needs_dispatch or rep.possibly_abandoned or rep.errors):
        print("All good: nothing to repair.")


def cmd_doctor(args: argparse.Namespace) -> int:
    """Repair what interrupted processes left behind; report what needs you."""
    svc = _service(args)
    try:
        rep = svc.recover()
    finally:
        svc.close()
    _print_recovery(rep)
    return 1 if rep.errors else 0


def cmd_serve(args: argparse.Namespace) -> int:
    import secrets

    import uvicorn

    from .api import create_app

    token = secrets.token_urlsafe(24)
    hosts = None if args.host in ("127.0.0.1", "localhost", "::1") else ["127.0.0.1", "localhost", "::1", args.host]
    config = HandoffConfig.for_project(args.project)
    svc = HandoffService(config)
    try:
        _print_recovery(svc.recover(), verbose=False)  # repair leftovers of a previous crash
    finally:
        svc.close()
    app = create_app(config, approval_token=token, allowed_hosts=hosts)
    print(f"Open http://{'127.0.0.1' if args.host in ('0.0.0.0', '::') else args.host}:{args.port}/")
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
    cp.add_argument("--agent", help=f"source agent ({', '.join(known_agents())}); auto-detected if possible")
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

    ag = sub.add_parser("agents", help="detect installed agents and their capabilities")
    ag.add_argument("--json", action="store_true")
    ag.set_defaults(fn=cmd_agents)

    cn = sub.add_parser("connect", help="show how to connect an agent (MCP server, edit guard)")
    cn.add_argument("agent")
    cn.set_defaults(fn=cmd_connect)

    mp = sub.add_parser("mcp", help="run the MCP server over stdio (started by the agent)")
    mp.add_argument("--agent", required=True)
    mp.set_defaults(fn=cmd_mcp)

    gd = sub.add_parser("guard", help="edit-guard hook: exits 2 if another agent owns the project")
    gd.add_argument("--agent", required=True)
    gd.set_defaults(fn=cmd_guard)

    hk = sub.add_parser("hook", help="usage-monitoring hook (run by Claude Code / Codex; always exits 0)")
    hk.add_argument("agent", choices=["claude-code", "codex"])
    hk.add_argument("event", help="hook event name, e.g. StopFailure, UserPromptSubmit, Stop")
    hk.set_defaults(fn=cmd_hook)

    sl = sub.add_parser("statusline", help="Claude Code status line: records usage levels, prints a summary")
    sl.add_argument("--agent", default="claude-code")
    sl.add_argument("--wrap", help="your existing status line command; its output is shown first")
    sl.set_defaults(fn=cmd_statusline)

    us = sub.add_parser("usage", help="usage levels and usage-limit events for this project")
    us.add_argument("--limit", type=int, default=20)
    us.add_argument("--json", action="store_true")
    us.set_defaults(fn=cmd_usage)

    dr = sub.add_parser("doctor", help="repair leftovers of interrupted processes; report what needs you")
    dr.set_defaults(fn=cmd_doctor)

    st = sub.add_parser("status", help="which agent currently owns this project")
    st.set_defaults(fn=cmd_status)

    ln = sub.add_parser(
        "launch",
        help="(developer) start the destination agent headless on a dispatched handoff",
        epilog="Extra arguments for the agent CLI go after --, e.g. `handoff launch <id> --execute -- --sandbox workspace-write`",
    )
    ln.add_argument("id")
    ln.add_argument("--execute", action="store_true", help="actually run it (otherwise just print the command)")
    ln.set_defaults(fn=cmd_launch)

    ro = sub.add_parser("reopen", help="send a FAILED handoff back for approval (retry or another agent)")
    ro.add_argument("id")
    ro.set_defaults(fn=cmd_reopen)

    fl = sub.add_parser("fail", help="mark a handoff failed (e.g. the agent session died)")
    fl.add_argument("id")
    fl.add_argument("--reason", required=True)
    fl.set_defaults(fn=cmd_fail)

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
    argv = list(sys.argv[1:] if argv is None else argv)
    extra: list[str] = []
    if "--" in argv:  # everything after `--` is passed through to the agent CLI (launch only)
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1 :]
    parser = build_parser()
    args = parser.parse_args(argv)
    if extra and args.command != "launch":
        parser.error("arguments after -- are only accepted by `launch`")
    args.extra = extra
    try:
        return args.fn(args)
    except (
        HandoffError,
        NotFound,
        UnknownAgent,
        InvalidTransition,
        ConcurrentModification,
        ProjectBusy,
        SecretLeakError,
        ValidationError,
        json.JSONDecodeError,
    ) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
