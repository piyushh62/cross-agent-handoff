# Cross-Agent Handoff

[![tests](https://github.com/ydvanuragcreates/cross-agent-handoff/actions/workflows/tests.yml/badge.svg)](https://github.com/ydvanuragcreates/cross-agent-handoff/actions/workflows/tests.yml)
[![PyPI](https://img.shields.io/pypi/v/cross-agent-handoff)](https://pypi.org/project/cross-agent-handoff/)

**Move an unfinished coding task from one AI coding agent to another (for example Claude Code to Codex) without losing context, and only with the developer's approval.**

When a coding agent hits a usage limit, gets interrupted, or you just want to switch tools, the work in progress is usually lost: what was done, what's left, which files changed, what was tried. This project saves that state as a validated, secret-free **handoff package**. You review it and approve it, and then the next agent picks it up and checks it against the real repository before continuing.

> **Status: all four phases are complete:** checkpoint and handoff, cross-agent integration (with a web UI), usage monitoring, and reliability testing. This README describes only what's built so far.

---

## How a handoff flows

```
 ┌──────────────┐   checkpoint   ┌──────────────────┐  developer   ┌──────────┐  dispatch  ┌─────────┐
 │ Source agent │ ─────────────▶ │ PENDING_APPROVAL │ ───────────▶ │ APPROVED │ ─────────▶ │ Mailbox │
 │ (Claude Code)│                └──────────────────┘   approves   └──────────┘            └────┬────┘
 └──────────────┘                         │ reject / cancel                                      │ resume
                                          ▼                                                      ▼
                                  REJECTED / CANCELLED      COMPLETED ◀── IN_PROGRESS ◀── ACKNOWLEDGED
                                                                         (destination agent: Codex)
```

1. **Checkpoint:** the source agent reports its progress. The system captures the real git state, checks the agent's claims against it, and strips secrets.
2. **Review:** the handoff waits as `PENDING_APPROVAL`. Nothing has been sent to any agent yet.
3. **Approve:** you pick the destination agent, optionally add instructions, and approve in your own terminal.
4. **Deliver:** the package is written to the destination agent's mailbox folder.
5. **Resume:** the destination agent loads it, compares it with the live repo, acknowledges it, and continues.

---

## What Phase 1 delivers

### 1. Checkpointing that doesn't blindly trust the agent
- The agent's report (objective, completed and pending tasks, decisions, known issues, test results, next steps) is validated with **Pydantic** schemas.
- The workspace is captured from **git**: branch, HEAD commit, every changed file with a content hash, and a diff of tracked changes.
- **Claims are checked against git:**
  - a file the agent says it changed but git shows untouched is marked `contradicted`;
  - changes the agent didn't mention are added automatically and reported.
- With `--test-command "pytest -q"`, tests are **actually run** and recorded as `executed` rather than `reported`.
- **Read-only:** it never commits, stashes, resets or discards your changes.

### 2. A versioned handoff package
- The package carries a schema version (`"version": 1`): the task, progress, workspace snapshot, decisions, constraints, known issues, test results, dependencies, next steps, validation findings and a security report.
- The diff is stored as a **separate file referenced by sha256**, not pasted into the JSON.
- Checkpoints are versioned. Re-checkpointing creates revision 2, 3 and so on, and any earlier review becomes void.

### 3. Developer approval, enforced
- `DISPATCHED` can only be reached from `APPROVED`, and `APPROVED` only from `PENDING_APPROVAL`. Tests verify this.
- Approval is tied to the **exact revision you reviewed**. If the checkpoint changed in the meantime, approval is refused (`StaleReview`).
- `handoff approve` only runs in an **interactive terminal** and refuses inside a Claude Code session, so an agent can't approve its own handoff. You confirm by typing part of the handoff ID.
- The HTTP API requires an **approval token** that is generated each time the server starts, shown only to you, and never saved to disk.
- Every approval is stored together with the exact package that was released and its hash.

### 4. Secret protection
- **Sensitive files** (`.env`, `*.pem`, SSH keys, `credentials.json`, `*.tfvars`, and so on) are listed by name only; their contents are never included.
- **Pattern redaction** covers:
  - Anthropic, OpenAI, GitHub, GitLab, AWS, Slack, Google, Stripe and npm keys;
  - JWTs, bearer tokens and private-key blocks;
  - passwords embedded in URLs;
  - `PASSWORD=...` / `api_key: ...` style assignments.
- **Environment redaction:** the values of secret-named environment variables in the current process (`*_TOKEN`, `*_SECRET`, `*_API_KEY`, ...) are replaced wherever they appear.
- **Final leak gate:** every package and diff is scanned again right before it is stored or delivered, and the operation is blocked if anything still looks like a secret.

### 5. Persistence and audit trail
- Everything is stored in SQLite (WAL mode) under `<project>/.agent-handoff/`. Set `AGENT_HANDOFF_DATABASE_URL` to use PostgreSQL instead.
- The store keeps handoffs, checkpoint revisions, approval and rejection records, and an **audit log of every event**, including refused attempts.
- Status changes are **compare-and-set**, so two processes can't both win the same transition.
- State survives an application restart.
- `.agent-handoff/` contains its own `.gitignore`, so your repository and your own `.gitignore` are never modified.

### 6. Offline mailbox delivery
- Approved handoffs go to `.agent-handoff/mailbox/<agent>/<id>/`:
  - `package.json`: the approved, redacted package;
  - `BRIEFING.md`: a readable briefing for the next agent;
  - `diff.patch`: the redacted diff;
  - `MANIFEST.json`: a sha256 hash for each file.
- Files are written atomically, re-delivery is idempotent, and any change to the files after delivery is detected.
- The destination agent doesn't need to be online when the handoff is delivered.

### 7. Safe continuation by the next agent
- `handoff resume --agent codex` loads the package and **compares it with the live repository**: HEAD moved, branch changed, files edited again, new changes, or changes since committed or reverted.
- The briefing tells the agent to verify before modifying anything, and to trust the code over the checkpoint.
- **Duplicate prevention:**
  - the first acknowledgment binds the handoff to one agent session;
  - a repeat ack from the same session is a no-op;
  - other sessions are refused and logged;
  - only the owning session can `start` and `complete`.
- **Expiry:** a handoff that nobody picks up expires (default 72 hours). It is then withdrawn from the mailbox and can be re-checkpointed and approved again, possibly for a different agent.
- **Delivery failures:** a failed delivery is logged and leaves the handoff `APPROVED`, so `handoff dispatch <id>` can safely retry it.

---

## What Phase 2 adds: cross-agent integration

### 8. Agent adapters (runtime detection, documented interfaces only)
- `BaseAgentAdapter`, with `ClaudeCodeAdapter` and `CodexAdapter`, gives every agent one interface: identity, capability detection, session detection, resume prompt, headless command and setup instructions.
- Detection happens at runtime: is the CLI on `PATH`, and what does `--version` say? `handoff agents` shows the result. If a CLI is missing, that's reported honestly, and the mailbox still works.
- Adapters use only **officially documented** entry points:

| | Claude Code | Codex CLI |
|---|---|---|
| Headless start | `claude -p "<prompt>"` | `codex exec "<prompt>"` (read-only sandbox by default) |
| MCP registration | `claude mcp add --scope project …` / `.mcp.json` | `codex mcp add …` / `[mcp_servers.…]` in `config.toml` |
| Edit guard | `PreToolUse` hook (exit code 2 blocks the edit) | `PreToolUse` hook on `apply_patch` (exit code 2 blocks it; added in Phase 3) |
| Detect "running inside" | `CLAUDECODE=1` | none documented, so none claimed |

- **Other agents** can be added with `register_adapter(MailboxOnlyAdapter("name", "provider"))` (mailbox only) or by subclassing `BaseAgentAdapter`.

### 9. MCP server
- `handoff mcp --agent <name>` runs a stdio MCP server. `handoff connect <agent>` prints the exact command or config to register it. Nothing in your agent config is changed for you.
- Tools: `handoff_checkpoint`, `handoff_inbox`, `handoff_resume`, `handoff_start`, `handoff_complete`, `handoff_verify`, `handoff_project_status`.
- **There is deliberately no tool to approve, reject, dispatch or launch.** Those stay developer-only.
- Each agent session starts its own server process, so that process acts as the session identity for acknowledgment and ownership.
- MCP is used only for interoperability. The state machine and storage stay in the core service.

### 10. One agent per project (project lock)
- Approving a handoff takes a **project lock**. A second handoff for the same project can't be approved (`ProjectBusy`) until the first one completes, fails or is cancelled.
- The lock is released automatically on every ending. A stale lock left behind by a crash is reclaimed.
- `handoff status` and the `handoff_project_status` tool show who owns the project.
- **Edit guard for Claude Code:** `handoff guard --agent claude-code`, installed as a `PreToolUse` hook, blocks edits while another agent owns the project. If the guard itself errors, it allows the edit, so a bug can't lock you out.

### 11. Retry, reassign and recovery
- **Ack timeout:** a delivered handoff that isn't acknowledged within 24 hours (configurable) fails, and the package is withdrawn.
- **`handoff reopen <id>`** sends a failed handoff back for a fresh approval, to the same or a different agent. Approval is never skipped.
- **`handoff fail <id> --reason ...`** lets you release a handoff whose agent session died.
- **Delivery attempts, launches, retries and refusals** are all recorded in the audit log.

### 12. Opt-in headless launch
- `handoff launch <id>` prints the official headless command. `--execute` runs it in the foreground so you see everything. It is developer-only, like `approve`.
- Extra agent flags go after `--`, for example `handoff launch <id> --execute -- --sandbox workspace-write` lets Codex edit files. Nothing grants permissions by default.

### 13. Web UI
A local React app, served by `handoff serve` at `http://127.0.0.1:8765/`:

- **Dashboard:** each agent's availability, version, capabilities, active session, current task and last activity; who owns the project; counts by status; handoffs waiting for your review.
- **Handoff Center:** pending, in-flight, completed and failed handoffs, with search.
- **Review screen:** task, completed and remaining work, next steps, modified files (each marked *confirmed by git*, *claimed, not in git* or *reported only*), a live drift check, decisions, constraints, known issues, tests and validation warnings. The decision panel lets you choose the destination agent, edit the continuation instructions, and approve, reject, cancel, retry delivery, mark failed or reopen, depending on the status.
- **Execution timeline:** Source agent → Checkpoint → Handoff package → Developer approval → Destination agent → Acknowledgment → Continued execution, showing exactly where a handoff is waiting or where it failed.
- **Technical inspector:** handoff JSON, agent adapter details and setup commands, checkpoint revisions and approval records with hashes, acknowledgment events, delivery errors and retries, the full audit log, and the redacted diff.

The Review tab is the readable view; the Technical inspector is the detailed one for developers.

**Security:**
- Developer actions need the approval token that `handoff serve` prints in your terminal. The UI keeps it only in that browser tab.
- The server only answers requests addressed to `localhost`, which protects against DNS rebinding.
- The UI can't run commands or launch agents.

It supports light and dark mode and works on phone-sized screens.

---

## What Phase 3 adds: usage monitoring

### 14. Only documented signals, labelled by how much to trust them

Every signal is normalized into one of four kinds, plus a reliability label. **A usage limit is only reported as reached when the provider says so.**

| Signal | Comes from | Kind | Reliability |
|---|---|---|---|
| Claude Code `StopFailure` hook, `error: rate_limit` | documented hook | **limit reached** | provider reported |
| Claude Code `StopFailure`, any other error (server, billing, auth, ...) | documented hook | session interrupted | provider reported |
| Claude Code status line `rate_limits.five_hour` / `seven_day` at or above 85% | documented status line JSON | possible exhaustion | threshold |
| Codex `PostModelRequest` with `status: failed` and an error text mentioning a limit / 429 | documented hook (free-text error only) | possible exhaustion | heuristic |
| Codex `PostModelRequest` failed for another reason | documented hook | request failed (info only) | provider reported |
| Codex `Interrupt` hook | documented hook | session interrupted | provider reported |

Codex documents no structured usage-limit event, so for Codex nothing is ever reported as "limit reached". No private interfaces are scraped and no undocumented behaviour is relied on.

### 15. What happens, step by step (Claude Code)

1. **Before the limit:** the status line reports usage. Crossing 85% records a *possible exhaustion* event (once per reset window), and the next prompt carries a one-time reminder to Claude (`UserPromptSubmit` hook) to save a checkpoint with `handoff_checkpoint`. The reminder says plainly that this does not hand anything off.
2. **At the limit:** `StopFailure` with `rate_limit` arrives. If Claude already saved a checkpoint, the system **refreshes** it against the current workspace and marks the trigger `usage_limit`, keeping Claude's own words. If not, the system **prepares an automatic checkpoint** from what is reliably known: the git state, the session's first prompt and Claude's last message (kept from the `Stop` hook). It's clearly labelled `AUTO_CHECKPOINT`: written by the system, not the agent.
3. **Either way the handoff waits in `PENDING_APPROVAL`.** No destination is chosen and nothing is delivered. You review it in `handoff show`, the web UI or the dashboard, exactly like a manual handoff.

Manual handoff (`handoff checkpoint`) still works everywhere, and it's the only path for agents without signals.

### 16. Setup and policy

- `handoff connect claude-code` / `handoff connect codex` now also print the monitoring hooks (and, for Claude Code, the status line). Nothing is written to your agent config; you paste it yourself. Codex only runs hooks you trust via `/hooks`.
- Already have a Claude Code status line? Use `handoff statusline --wrap "<your command>"`; your output is shown first.
- Hooks always exit 0 and stay quiet: a monitoring problem never blocks or breaks your agent session.
- Behaviour is configurable in `.agent-handoff/config.json`:

```json
{ "monitoring": {
    "warn_at_percent": 85,
    "auto_checkpoint_on_limit": true,
    "auto_checkpoint_on_possible_exhaustion": false,
    "auto_checkpoint_on_interruption": false,
    "nudge_agent": true } }
```

- `handoff usage` and the dashboard's **Usage & limits** section show the latest levels and every event, with what the system did about it (recorded, agent reminded, checkpoint prepared or refreshed) and a link to the handoff.
- Prompts and agent messages kept for automatic checkpoints are redacted, truncated and stored only in the local `.agent-handoff/` database.

---

## What Phase 4 adds: reliability

Phase 4 tested the system the way it fails in real life: several processes at once, processes killed halfway through, restarts at every step. Those tests found real bugs, which are fixed.

### 17. Real concurrency (separate OS processes, not threads)

Six processes race on the same SQLite database at the same moment:

| Race | Result |
|---|---|
| 6 sessions acknowledge one handoff | exactly one wins; the others are told which session owns it |
| 6 identical `start` calls from the owner | one `started` event; all callers get `IN_PROGRESS` |
| 6 handoffs for one project approved at once | exactly one gets the project lock; the rest get `ProjectBusy` |
| 6 dispatches of one approved handoff | one delivery, one `dispatched` event; every caller gets the same mailbox path |
| 6 checkpoints with the same idempotency key | one handoff |
| approve and reject racing | exactly one decision is recorded |

**Bugs found and fixed:**
- Losing processes got a bare `ConcurrentModification` instead of a meaningful answer. Operations now re-read the state and answer properly ("already acknowledged by session X", or an idempotent success).
- Two processes opening a brand-new project at the same moment (for example an agent's hook and the MCP server) crashed with `table already exists`. Schema creation now survives that race.
- A dispatch that lost the race on the mailbox rename failed, even though the identical package had just been delivered. It now counts as success.

### 18. Crash recovery (`handoff doctor`)

Tests kill a process with `os._exit` (no cleanup, like `kill -9` or a power cut) at each dangerous point, then restart:

| Killed while... | What's left | What `recover()` / `handoff doctor` does |
|---|---|---|
| building a checkpoint | handoff stuck in `DRAFT` | after 15 minutes marks it failed; a retry with the same idempotency key starts over (it used to return the dead attempt forever) |
| between the mailbox write and the status update | files delivered, status still `APPROVED`; the agent is refused | finishes the delivery (the developer already approved it) |
| writing the mailbox | a hidden temp dir; nothing visible to the agent | removes old temp dirs and reports "approved but not delivered: run `handoff dispatch`" |
| failing/cancelling, before the mailbox cleanup | a stale package (already refused by status) | removes it; the project lock was already released atomically |
| inside the acknowledgment transaction | nothing: the database rolls back | (another session can acknowledge) |

`handoff doctor` also reports handoffs that have been `IN_PROGRESS` with no activity for 24 hours, but it never fails them automatically. `handoff serve` runs the same recovery at startup. Recovery never approves or delivers anything the developer hasn't approved.

### 19. Randomized testing against the safety rules

12 random runs of 70 steps mix valid and invalid developer, agent and system operations: wrong agents and sessions, stale reviews, expiry, edits to the workspace, restarts and recovery. Every handoff state is reached. After **every** step the test checks:
- at most one handoff holds the project lock, and it's the one the lock table names;
- the status always equals the last transition in the audit log, and the log is continuous;
- nothing is dispatched without a developer approval in the same cycle, and never by an agent;
- at most one acknowledging session per cycle, and only it can start or complete;
- the mailbox package is byte-for-byte what the developer approved.

Also tested: a restart at every one of the 9 reachable statuses (state, audit log, package and lock survive, and the workflow continues), and 9 kinds of workspace change after a checkpoint (edited again, file deleted, reverted, committed, stashed, branch switched, unrelated edit, `.env` added), each reported correctly to the receiving agent.

---

## Quick start

Requires Python 3.11+ and git.

```bash
pip install cross-agent-handoff               # includes the web UI
pip install "cross-agent-handoff[postgres]"   # optional: PostgreSQL support
```

**From source** (for development):
```bash
pip install -e ".[dev]"
cd frontend && npm install && npm run build && cd ..   # builds the web UI (Node 18+)
```

**Open the UI:**
```bash
handoff serve        # prints the URL and your approval token
```

**1. Source agent saves progress** (nothing is sent anywhere):
```bash
handoff template > progress.json          # example input; the agent fills it in
handoff checkpoint --agent claude-code --from progress.json --test-command "pytest -q"
```

**2. You review and approve** (in your own terminal):
```bash
handoff list
handoff show <id>
handoff approve <id> --to codex --instructions "Fix the failing burst test first"
# or: handoff reject <id> --reason "..."   /   handoff cancel <id>
```

**Connect your agents once** (optional, enables MCP tools):
```bash
handoff agents                 # what's installed, what each agent supports
handoff connect codex          # prints `codex mcp add agent-handoff -- ...`
handoff connect claude-code    # prints `claude mcp add ...` + optional edit-guard hook
```

**3. The destination agent continues.** Over MCP, it calls `handoff_resume`. Without MCP, ask it to run:
```bash
handoff resume --agent codex              # shows briefing + drift report, acknowledges
handoff start <id> --agent codex --session <session>
handoff complete <id> --agent codex --session <session> --summary "what was done"
```

### All commands

| Command | Who | Purpose |
|---|---|---|
| `checkpoint` | source agent / developer | Save progress and queue a handoff for approval |
| `recheckpoint <id>` | source agent / developer | Capture a new revision (voids the earlier review) |
| `list`, `show <id>` | developer | List and review handoffs (`--json` for raw package) |
| `approve <id> --to <agent>` | developer | Approve and deliver (interactive only) |
| `reject <id>`, `cancel <id>` | developer | Stop a handoff |
| `dispatch <id>` | developer | Retry delivery of an approved handoff |
| `inbox --agent <agent>` | destination agent | See handoffs delivered to it |
| `resume [id] --agent <agent>` | destination agent | Load, verify against the repo, acknowledge |
| `ack`, `start`, `complete` | destination agent | Acknowledgment and execution lifecycle |
| `verify <id>` | anyone | Compare the checkpoint with the live workspace |
| `events <id>` | anyone | Audit log |
| `schema [package\|input]` | anyone | Print JSON schema |
| `agents` | anyone | Detect installed agents and their capabilities (`--json`) |
| `connect <agent>` | developer | Print MCP registration and edit-guard setup for an agent |
| `mcp --agent <agent>` | agent (started by it) | Run the stdio MCP server |
| `status` | anyone | Which agent currently owns this project |
| `guard --agent <agent>` | hook | Exit 2 (block) if another agent owns the project |
| `launch <id> [--execute] [-- args]` | developer | Start the destination agent headless |
| `reopen <id>` | developer | Send a failed handoff back for approval |
| `fail <id> --reason ...` | developer | Mark a handoff failed and release the project |
| `hook <agent> <event>` | hook (run by the agent) | Usage monitoring; always exits 0 |
| `statusline [--wrap CMD]` | Claude Code status line | Record usage levels and show them |
| `usage [--json]` | anyone | Usage levels and usage events for this project |
| `doctor` | developer | Repair leftovers of interrupted processes; report what needs you |
| `serve` | developer | Start the local HTTP API (runs recovery, prints the approval token) |

### HTTP API (`handoff serve`, default `127.0.0.1:8765`)

| Method | Path | Token needed |
|---|---|---|
| GET | `/api/health`, `/api/agents`, `/api/handoffs`, `/api/handoffs/{id}`, `/api/handoffs/{id}/events`, `/api/handoffs/{id}/verify` | no |
| POST | `/api/handoffs` (create checkpoint) | no |
| GET | `/api/project/status`, `/api/usage` | no |
| POST | `/api/handoffs/{id}/approve`, `/reject`, `/cancel`, `/dispatch`, `/reopen`, `/fail` | **yes** (`X-Approval-Token`) |

The API deliberately has no endpoint that runs commands.

---

## Project structure

```
src/agent_handoff/
├── models.py      Pydantic schemas (CheckpointInput, HandoffPackage v1, ...)
├── state.py       Handoff statuses and allowed transitions
├── workspace.py   Read-only git inspection
├── verify.py      Claim validation and workspace drift detection
├── security.py    Secret detection, redaction and leak gate
├── storage.py     SQLAlchemy store with compare-and-set transitions and audit log
├── service.py     Orchestration: the only code that changes handoff state
├── mailbox.py     Atomic, tamper-evident filesystem mailbox
├── briefing.py    Markdown briefing for the receiving agent
├── adapters.py    BaseAgentAdapter, ClaudeCodeAdapter, CodexAdapter, registry
├── monitoring.py  Usage signal normalization (documented payloads only) and policy
├── usage.py       UsageMonitor: record signals, remind, prepare/refresh checkpoints
├── agents.py      Agent identity helpers (backed by the adapter registry)
├── mcp_server.py  MCP server: handoff tools for agents (no approval tools)
├── cli.py         `handoff` command
├── api.py         FastAPI app (also serves the built web UI)
└── webui/         built UI (generated by `npm run build`, not committed; included in PyPI releases)
frontend/          React + TypeScript + Vite source for the web UI
├── src/pages/     Dashboard, HandoffCenter, HandoffDetail (review, timeline, inspector)
├── src/timeline.ts  derives the 7-stage timeline from the audit log
└── src/logic.test.ts  Vitest unit tests
tests/             165 backend tests against real temporary git repositories
├── test_reliability.py  multi-process races, hard crashes, workspace conflicts
└── test_model.py        randomized invariant checking, restart at every status
```

## Handoff statuses

`DRAFT → CHECKPOINTED → PENDING_APPROVAL → APPROVED → DISPATCHED → ACKNOWLEDGED → IN_PROGRESS → COMPLETED`

Side exits: `REJECTED` and `CANCELLED` (terminal), and `FAILED` (for example on expiry), from which a handoff can only go back through `PENDING_APPROVAL`; it never skips approval.

---

## Tests

```bash
python -m pytest -q        # 165 passed (backend, about 4 minutes)
cd frontend && npm test    # 11 passed (timeline, formatting and usage logic)
```

| Scenario | Covered by |
|---|---|
| Developer manually initiates a handoff | `test_manual_handoff_creates_checkpoint` |
| Checkpoint is created; repository untouched | `test_manual_handoff_creates_checkpoint`, `test_checkpoint_does_not_modify_repository` |
| Claude Code reaches a usage limit during a task | `test_limit_without_checkpoint_prepares_automatic_one`, `test_limit_refreshes_the_agents_own_checkpoint`, `test_hook_stop_failure_creates_checkpoint` |
| A limit is never claimed without a provider signal | `test_other_claude_errors_are_interruptions_not_limits`, `test_codex_limit_text_is_only_a_heuristic`, `test_heuristic_and_threshold_signals_do_not_checkpoint_by_default` |
| Near-limit reminder, once per window | `test_reminder_once_per_window_and_skipped_after_checkpoint`, `test_threshold_events_deduplicated_per_reset_window` |
| Monitoring hooks never break the agent | `test_hook_never_fails_the_agent`, `test_codex_stop_hook_prints_json` |
| Secrets in prompts and error details | `test_secrets_in_signals_and_prompts_are_redacted` |
| Agent claims checked against git | `test_agent_claims_are_validated_against_git` |
| Application restarts during a pending handoff | `test_restart_preserves_pending_handoff` |
| Developer rejects / approves | `test_reject`, `test_approve_then_dispatch`, CLI and API tests |
| Nothing proceeds without approval | `test_nothing_delivered_before_approval`, `test_no_path_to_dispatch_without_approval`, CLI refusal tests, API token tests |
| Approval of an outdated review | `test_stale_review_refused` |
| Codex receives and acknowledges | `test_codex_receives_and_acknowledges`, `test_full_cli_flow` |
| Duplicate delivery, acknowledgment and execution | `test_duplicate_delivery_and_ack`, `test_concurrent_transition_loses_cleanly` |
| Handoff not acknowledged in time | `test_unacknowledged_handoff_expires` |
| Handoff contains sensitive information | `test_secrets_never_reach_package_or_mailbox`, `test_security.py` |
| Workspace changes after checkpoint | `test_drift_detected_after_checkpoint` |
| Delivery fails and is retried | `test_delivery_failure_then_retry` |
| Tampered mailbox files | `test_tampered_mailbox_detected` |
| Two agents attempt to modify the same project | `test_project_lock_prevents_two_agents`, `test_cli_guard_blocks_other_agent`, `test_stale_lock_is_reclaimed` |
| Destination fails to acknowledge, then retry or another agent | `test_ack_timeout_then_reassign`, `test_stale_ack_after_reopen_rejected` |
| Adapters detect capabilities and use documented commands | `test_detect_*`, `test_headless_commands_use_documented_entry_points`, `test_setup_instructions` |
| Agents work through MCP; no approval over MCP | `test_mcp_tools_end_to_end`, `test_mcp_server_has_no_approval_tools` |
| Opt-in launch is developer-only | `test_launch_command_and_execution`, `test_cli_launch_prints_by_default_and_refuses_inside_agent` |
| Upgrading a Phase 1 store | `test_phase1_store_is_migrated` |
| Web UI API: token check, host check, diff, UI serving | `test_api.py` (`test_auth_check`, `test_rejects_foreign_host_header`, `test_serves_built_ui`, ...) |
| Test command output doesn't show up as drift | `test_test_command_output_does_not_cause_drift` |
| Timeline shows where a handoff waits or failed | `frontend/src/logic.test.ts` |
| Parallel processes: ack, start, approve, dispatch, create, approve-vs-reject | `test_parallel_*` in `test_reliability.py` |
| Process killed at each dangerous point, then recovery | `test_crash_*`, `test_recover_*`, `test_doctor_*` |
| Application restarts at every status | `test_restart_at_every_status[...]` |
| Git workspace changes after checkpoint (9 kinds) | `test_workspace_conflict_is_reported_to_the_receiving_agent[...]` |
| Safety rules under random operation sequences | `test_random_operation_sequences_keep_invariants[...]` |

---

## Known limitations

- **Usage-limit detection is only as good as the providers' signals.** Claude Code's `rate_limit` doesn't say *which* limit (5-hour, 7-day or an API 429). Usage percentages reach the status line only for Pro/Max subscribers or a gateway spend limit, and only after the first response. Codex has no structured limit signal at all, so Codex limits are only ever *possible* (heuristic) and don't create checkpoints by default.
- **An automatic checkpoint knows less than one the agent writes.** It has the real file changes, the first prompt and the agent's last message, but no list of completed or remaining tasks. That's why the agent is reminded near the limit, and why the automatic one is labelled for careful review.
- **An agent can't be woken up by the system.** Delivery is to the mailbox. The agent picks it up when you start it (MCP `handoff_resume` or the CLI) or when you run `handoff launch --execute`.
- **Only Claude Code is auto-detected.** Codex documents no "running inside Codex" signal, so Codex has to be named with `--agent codex`. Both agents can now be edit-guarded with a hook.
- **The adapters haven't been run against live `claude` / `codex` installs in CI.** They're tested against the documented command shapes.
- **The approval checks are a safeguard, not a sandbox.** An agent running as the same OS user could in theory get around the terminal check.
- **Redaction is pattern-based.** Unusual custom secret formats may not be recognized; sensitive files are excluded by name.
- **Expiry and recovery run lazily.** They run whenever the tool is used, at `handoff serve` startup, and on `handoff doctor`; there is no background job.
- **PostgreSQL is tested in CI only.** CI runs the full suite on Linux, macOS and Windows (SQLite), and on the PostgreSQL server that ships with the Ubuntu runner, with a fresh database per test. Set `AGENT_HANDOFF_TEST_POSTGRES_URL` to an admin URL to do the same locally.
- **`mcp` is pinned below 2.0.** Version 2 renamed the server API; the MCP server hasn't been migrated yet.

---

## Contributing

Contributions are welcome! See [CONTRIBUTING.md](https://github.com/ydvanuragcreates/cross-agent-handoff/blob/main/CONTRIBUTING.md) for setup, ground rules and good first issues.

## License

[MIT](https://github.com/ydvanuragcreates/cross-agent-handoff/blob/main/LICENSE)
