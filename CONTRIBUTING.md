# Contributing

Thanks for your interest in Cross-Agent Handoff! Contributions of all sizes are welcome: bug reports, docs, tests and features.

## Getting started

```bash
git clone https://github.com/ydvanuragcreates/cross-agent-handoff.git
cd cross-agent-handoff
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
python -m pytest -q
```

You need Python 3.11+ and git. The tests create throwaway git repositories, so git must be on your `PATH`.

### Web UI (`frontend/`)

You need Node 18+.

```bash
cd frontend
npm install
npm run dev        # http://localhost:5173, proxies /api to `handoff serve` on :8765
npm test           # Vitest
npm run build      # type-checks, then writes the production build into src/agent_handoff/webui/
```

Run `handoff serve` in another terminal while you use `npm run dev`.

## Making a change

1. Open an issue first for anything bigger than a small fix, so we can agree on the approach.
2. Create a branch from `main`.
3. Keep changes focused, and add or update tests for any behaviour you change.
4. Make sure `python -m pytest -q` passes. If you touched `frontend/`, make sure `npm test` and `npm run build` pass too. CI (`.github/workflows/tests.yml`) runs all of this on every pull request on Linux, macOS and Windows, and once against PostgreSQL. To run the PostgreSQL job locally, set `AGENT_HANDOFF_TEST_POSTGRES_URL` (for example `postgresql+psycopg://postgres:pw@localhost:5432/postgres`) and install `.[dev,postgres]`.
5. Open a pull request that describes what changed and why.

## Ground rules for this project

These are core guarantees. Please don't weaken them in a PR:

- **No handoff reaches another agent without developer approval.** All state changes go through `HandoffService` and the transitions in `state.py`.
- **No secrets in packages.** New fields that hold free text must go through the redactor, and the final leak gate must stay in place.
- **The user's repository is read-only.** No commits, stashes, resets or edits to the user's files.
- **No invented provider APIs.** Agent integrations must use documented, official interfaces.

## Good first contributions

- More secret patterns in `security.py` (with tests).
- Better messages in the drift report or the briefing.
- Docs and usage examples.

## Reporting security issues

If you find a way to leak secrets or bypass approval, please don't open a public issue. Use GitHub's **private vulnerability reporting** (the repo's Security tab, then "Report a vulnerability").
