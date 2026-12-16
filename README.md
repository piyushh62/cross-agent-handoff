# Cross-Agent Handoff

Move an unfinished coding task from one AI coding agent to another (for example Claude Code to Codex) without losing context. The developer reviews and approves every handoff.

```
source agent ──checkpoint──▶ PENDING_APPROVAL ──developer approves──▶ APPROVED ──dispatch──▶ mailbox
                                                                                          │
                            COMPLETED ◀── IN_PROGRESS ◀── ACKNOWLEDGED ◀── destination resumes
```

## Status

| Phase | State |
|---|---|
| 1. Checkpoint & handoff | **Done**: see below |
| 2. Cross-agent integration (adapters, MCP, retry and lock policies, UI) | Not started. Ack, duplicate prevention and the offline mailbox already exist from Phase 1 |
| 3. Usage monitoring | Not started. The trigger vocabulary (`usage_limit` vs `possible_usage_exhaustion` vs `session_interrupted` vs `manual`) is already in the schema |
| 4. Reliability testing | Partly covered by Phase 1 tests |

## Quick start

```bash
pip install -e ".[dev]"

# 1. Source agent (or you) saves progress. Nothing is sent anywhere.
handoff template > progress.json        # edit, or have the agent write it
handoff checkpoint --agent claude-code --from progress.json [--test-command "pytest -q"]

# 2. Developer reviews and approves in a real terminal.
handoff show <id>
handoff approve <id> --to codex --instructions "Fix the burst test first"

# 3. In Codex: load, verify against the live repo, acknowledge.
handoff resume --agent codex
handoff start <id> --agent codex --session <session>
handoff complete <id> --agent codex --session <session> --summary "..."
```

Other commands: `list`, `inbox`, `reject`, `cancel`, `dispatch` (retry delivery), `recheckpoint`, `verify`, `events` (audit log), `schema`, `serve` (HTTP API).

## How it works

| Module | Responsibility |
|---|---|
| `models.py` | Pydantic schemas. `CheckpointInput` holds the agent's *claims*; `HandoffPackage` (schema `version: 1`) is the validated result. |
| `workspace.py` | Read-only git inspection: branch, HEAD, `status --porcelain -z`, diff, per-file sha256. Never commits, stashes or resets. |
| `verify.py` | Checks claims against git (contradicted or unreported files) and detects drift between the checkpoint and the live workspace. |
| `security.py` | Excludes sensitive files, redacts known key formats, `SECRET=value` assignments, URL passwords and the values of secret-named env vars. Runs a final leak gate on everything stored or delivered. |
| `storage.py` | SQLAlchemy store: handoffs, checkpoint revisions, approvals (with the exact released package and its hash), audit events. Status changes are compare-and-set. |
| `service.py` | The only code that changes state. Enforces the approval gate, idempotency, expiry and single-session ownership. |
| `mailbox.py` | Offline delivery to `.agent-handoff/mailbox/<agent>/<id>/` (`package.json`, `BRIEFING.md`, `diff.patch`, `MANIFEST.json`). Written atomically; checked for tampering on read. |
| `briefing.py` | Markdown briefing for the receiving agent. Tells it to verify first; includes the drift report. |
| `cli.py`, `api.py` | Thin interfaces over the service. |

State lives in `<project>/.agent-handoff/`, which contains its own `.gitignore`, so your repository and your own `.gitignore` are never touched. Set `AGENT_HANDOFF_DATABASE_URL` to use PostgreSQL instead of SQLite.

## Guarantees and how they're enforced

- **No delivery without approval.** The state machine only reaches `DISPATCHED` from `APPROVED`, and `APPROVED` only from `PENDING_APPROVAL`. `receive` and `acknowledge` refuse unreleased handoffs. All of this is tested.
- **Approvals bind to what was reviewed.** Approval names the reviewed revision. A newer checkpoint raises `StaleReview`. The released package is stored with its sha256 and checked again at dispatch and receive.
- **Agents can't approve themselves.** `handoff approve` requires an interactive TTY and refuses when `CLAUDECODE=1` is set. The HTTP API requires an approval token that is generated per server process, printed only to the developer, and never written to disk.
- **No duplicate execution.** The first `acknowledge` binds the handoff to one agent session. A repeat ack from that session is a no-op. Any other session is refused, and the refusal is audited. `start` and `complete` require the owning session.
- **No secrets.** Redaction runs on every string in the package and on the diff, and the leak gate blocks storage or delivery if anything still matches.
- **Restart-safe.** Everything is persisted before it's reported. Dispatch is retryable: the mailbox write is idempotent and the status only advances after the files land.

## Technical decisions

- **Modular monolith, sync SQLAlchemy.** One process, no Redis: compare-and-set updates plus SQLite WAL handle coordination at single-developer scale. Postgres works through the same code.
- **Diffs are stored by reference** (path + sha256) instead of being embedded in the JSON. Untracked file contents are not copied; the receiving agent reads them from disk.
- **The agent registry is static in Phase 1** (`claude-code`, `codex`). It will be replaced by runtime-detected adapters in Phase 2.
- **`--test-command` is CLI-only.** The HTTP API has no endpoint that runs commands.

## Known limitations

- On a single-user machine, an agent running as the same OS user could in principle bypass the TTY check (for example with a pseudo-terminal). The TTY check and the agent-environment check are defence in depth, not a sandbox.
- Only Claude Code is auto-detected (`CLAUDECODE=1`). Codex must be named with `--agent codex` until a documented signal is confirmed in Phase 2.
- Delivery is mailbox-only. Telling the destination agent to run `handoff resume` is currently a manual step for the developer.
- Redaction is pattern-based. Unusual custom secret formats can slip through; sensitive files are excluded by name.
- Expiry (default 72h) is checked lazily whenever the service is used; there's no background sweeper.

## What's next

- **Phase 2:** `BaseAgentAdapter` with `ClaudeCodeAdapter` and `CodexAdapter`, built only on documented entry points and detected at runtime. An MCP server exposing inbox, resume, ack and complete as tools. A per-project lock against concurrent agents, policies for redelivery and ack timeouts, and the React UI (dashboard, handoff center, review screen, timeline, inspector).
- **Phase 3:** research which usage-limit signals each provider documents, normalize them into the existing trigger types, and keep manual handoff everywhere else.
- **Phase 4:** stress tests for restarts mid-transition, concurrent processes and large repos.

## Tests

```bash
python -m pytest -q     # 59 tests, real temporary git repos
```

Spec scenarios covered: 2, 3, 4, 5, 6, 7, 8, 9, 10 (via expiry), 11, 12 and 14. Scenario 1 is covered only as far as recording the trigger; detection is Phase 3. Scenario 13 (two agents, same project) is covered at the handoff level by single-session ownership; a project-wide lock is Phase 2.
