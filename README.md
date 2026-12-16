# Cross-Agent Handoff

**Move an unfinished coding task from one AI coding agent to another (for example Claude Code to Codex) without losing context, and only with the developer's approval.**

When a coding agent hits a usage limit, gets interrupted, or you just want to switch tools, the work in progress is usually lost: what was done, what's left, which files changed, what was tried. This project saves that state as a validated, secret-free **handoff package**. You review it and approve it, and then the next agent picks it up and checks it against the real repository before continuing.

> **Status: Phase 1 (checkpoint and handoff) is complete.** This README describes only what's built so far.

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

## Quick start

Requires Python 3.11+ and git.

```bash
pip install -e ".[dev]"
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

**3. The destination agent continues** (ask Codex to run):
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
| `serve` | developer | Start the local HTTP API (prints the approval token) |

### HTTP API (`handoff serve`, default `127.0.0.1:8765`)

| Method | Path | Token needed |
|---|---|---|
| GET | `/api/health`, `/api/agents`, `/api/handoffs`, `/api/handoffs/{id}`, `/api/handoffs/{id}/events`, `/api/handoffs/{id}/verify` | no |
| POST | `/api/handoffs` (create checkpoint) | no |
| POST | `/api/handoffs/{id}/approve`, `/reject`, `/cancel`, `/dispatch` | **yes** (`X-Approval-Token`) |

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
├── agents.py      Known agents (claude-code, codex) and detection
├── cli.py         `handoff` command
└── api.py         FastAPI app
tests/             59 tests against real temporary git repositories
```

## Handoff statuses

`DRAFT → CHECKPOINTED → PENDING_APPROVAL → APPROVED → DISPATCHED → ACKNOWLEDGED → IN_PROGRESS → COMPLETED`

Side exits: `REJECTED` and `CANCELLED` (terminal), and `FAILED` (for example on expiry), from which a handoff can only go back through `PENDING_APPROVAL`; it never skips approval.

---

## Tests

```bash
python -m pytest -q        # 59 passed
```

| Scenario | Covered by |
|---|---|
| Developer manually initiates a handoff | `test_manual_handoff_creates_checkpoint` |
| Checkpoint is created; repository untouched | `test_manual_handoff_creates_checkpoint`, `test_checkpoint_does_not_modify_repository` |
| Usage-limit trigger is recorded (detection itself is not built yet) | `test_usage_limit_trigger_is_recorded` |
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

---

## Known limitations of Phase 1

- **No automatic usage-limit detection yet.** Handoffs are started manually; the trigger type (`usage_limit`, `session_interrupted`, `manual`, ...) is recorded but not detected.
- **Delivery is mailbox-only.** After approving, you tell the destination agent to run `handoff resume`.
- **Only Claude Code is auto-detected** (via `CLAUDECODE=1`). Codex is named with `--agent codex`.
- **The approval checks are a safeguard, not a sandbox.** An agent running as the same OS user could in theory get around the terminal check.
- **Redaction is pattern-based.** Unusual custom secret formats may not be recognized; sensitive files are excluded by name.
- **No web UI yet.** Review and approval happen in the CLI or through the HTTP API.
- **Expiry is checked lazily** whenever the tool is used; there is no background job.

---

## Contributing

Contributions are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, ground rules and good first issues.

## License

[MIT](LICENSE)
