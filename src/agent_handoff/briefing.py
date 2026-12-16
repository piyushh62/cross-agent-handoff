"""Render a handoff package as a Markdown briefing for the receiving agent.

The briefing is the human/agent-readable twin of ``package.json``. It leads
with the verification protocol so the receiving agent inspects the workspace
before trusting anything in it.
"""

from __future__ import annotations

from .models import DriftReport, HandoffPackage, Provenance


def _bullets(items: list[str], empty: str = "_None recorded._") -> str:
    return "\n".join(f"- {i}" for i in items) if items else empty


def render_briefing(pkg: HandoffPackage, drift: DriftReport | None = None, *, cli: str = "handoff") -> str:
    dest = pkg.destination_agent.agent if pkg.destination_agent else "<destination>"
    hid = pkg.handoff_id
    ws = pkg.workspace
    out: list[str] = []
    a = out.append

    a(f"# Handoff {hid}")
    a("")
    a(
        f"You are continuing a coding task started by **{pkg.source_agent.agent}** "
        f"({pkg.source_agent.provider}). The developer reviewed and approved this handoff"
        + (f" to **{dest}**." if pkg.destination_agent else ".")
    )
    a("")
    a("## Before you change anything")
    a("")
    a("This checkpoint is a starting point, not ground truth. Before modifying files:")
    a("")
    a("1. Read the workspace drift report below. If it is not clean, inspect the listed files first.")
    a("2. Open the modified/created files and confirm the described progress is really there.")
    a("3. Do not redo tasks listed as completed unless you find they are broken or missing.")
    a("4. If the checkpoint and the code disagree, trust the code and tell the developer.")
    a(f"5. When you begin work, run: `{cli} start {hid} --agent {dest}`")
    a(f"6. When done, run: `{cli} complete {hid} --agent {dest} --summary \"...\"`")
    a("")

    if pkg.continuation_instructions:
        a("## Developer instructions for this continuation")
        a("")
        a(pkg.continuation_instructions)
        a("")

    a("## Objective")
    a("")
    a(pkg.task.objective)
    a("")
    if pkg.task.original_instructions:
        a("### Original instructions")
        a("")
        a(pkg.task.original_instructions)
        a("")
    a(f"**Status at checkpoint:** {pkg.task.status.value}  ")
    a(f"**Trigger:** {pkg.trigger.value}")
    a("")
    if pkg.task.summary:
        a("### Progress summary (reported by source agent)")
        a("")
        a(pkg.task.summary)
        a("")

    a("## Progress")
    a("")
    a("### Completed")
    a(_bullets([t.description + (f" — {t.notes}" if t.notes else "") for t in pkg.progress.completed_tasks]))
    a("")
    if pkg.progress.current_task:
        a("### In progress when interrupted")
        a(f"- {pkg.progress.current_task.description}")
        a("")
    a("### Pending")
    a(_bullets([t.description + (f" — {t.notes}" if t.notes else "") for t in pkg.progress.pending_tasks]))
    a("")
    a("## Next steps")
    a(_bullets(pkg.next_steps))
    a("")

    a("## Workspace")
    a("")
    a(f"- Directory: `{ws.working_directory}`")
    if ws.is_git_repo:
        a(f"- Branch: `{ws.git_branch or '(detached HEAD)'}` at `{(ws.head_commit or '(no commits)')[:12]}`")
    else:
        a("- Not a git repository: file changes could not be verified.")
    if ws.git_diff_reference:
        a(
            f"- Diff of tracked changes: `diff.patch` (sha256 {ws.git_diff_reference.sha256[:12]}"
            + (", truncated" if ws.git_diff_reference.truncated else "")
            + ")"
        )
    a("")
    if ws.changes:
        a("| File | Change | Provenance |")
        a("|---|---|---|")
        for c in ws.changes:
            note = " (content withheld: sensitive)" if c.sensitive else ""
            a(f"| `{c.path}`{note} | {c.change_type} | {c.provenance.value} |")
        a("")
    contradicted = [c.path for c in ws.changes if c.provenance == Provenance.CONTRADICTED]
    if contradicted:
        a("> The source agent claimed to change these files but git shows no change: " + ", ".join(contradicted))
        a("")

    if drift is not None:
        a("## Workspace drift since checkpoint")
        a("")
        a(("**Clean.** " if drift.clean else "**Drift detected.** ") + " ".join(drift.messages))
        a("")

    a("## Technical decisions")
    a(_bullets([d.summary + (f" — {d.rationale}" if d.rationale else "") for d in pkg.decisions]))
    a("")
    a("## Constraints")
    a(_bullets(pkg.constraints))
    a("")
    a("## Known issues")
    issues = []
    for i in pkg.known_issues:
        s = ("[resolved] " if i.resolved else "") + i.description
        if i.attempted_fixes:
            s += " (tried: " + "; ".join(i.attempted_fixes) + ")"
        if i.error_excerpt:
            s += f"\n  ```\n  {i.error_excerpt}\n  ```"
        issues.append(s)
    a(_bullets(issues))
    a("")
    a("## Test results")
    a(
        _bullets(
            [
                f"`{t.command}`: **{t.outcome}** ({t.source})" + (f" — {t.summary}" if t.summary else "")
                for t in pkg.test_results
            ]
        )
    )
    a("")
    if pkg.dependencies:
        a("## Dependencies")
        a(_bullets(pkg.dependencies))
        a("")
    if pkg.validation:
        a("## Validation findings")
        a(_bullets([f"[{f.severity}] {f.code}: {f.message}" for f in pkg.validation]))
        a("")
    if pkg.security.redaction_count:
        a(
            f"_Note: {pkg.security.redaction_count} secret value(s) were redacted from this handoff. "
            "Obtain credentials from the developer's environment, never from this file._"
        )
        a("")
    return "\n".join(out)
