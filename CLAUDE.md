# CLAUDE.md

Guidance for coding agents working in this repository. Keep this file small and practical.

## Architecture Direction (2026-12 Reset)

Butlers is a single-owner personal AI assistant built on PostgreSQL + Python 3.12 + React/Vite.
We are actively simplifying and consolidating the repo into a **maintainable, extensible single-butler platform**:

1. **Preserve raw personal data & connectors** (WhatsApp, Telegram, Gmail, Google Calendar/Drive/Health, OwnTracks, Home Assistant, Spotify, Steam, ActivityWatch, entities/contacts, credentials).
2. **Delete over-engineered ceremony & dead weight** (OpenSpec/pursuit processes, self-healing QA, dark RFC 0038 control-plane/broker/session-host).
3. **Collapse the multi-butler fleet into one extensible super-butler** with modular in-process domain plugins and a clean, flat PostgreSQL schema.
4. **Keep the dashboard focused** on high-value owner surfaces (Chronicles, Approvals, Memory, Entities, Calendar, Chat, Settings) without fleet/ops bloat.

Prefer simple, readable, well-tested code over speculative abstractions, static census guards, or dark feature flags.

## Git & PR Workflow

- Keep the main checkout on `main`; do branch work in a worktree (e.g. `git worktree add /home/orca/.butlers-worktrees/<name> -b <branch> origin/main`).
- Run `./scripts/setup_worktree.sh` and `uv sync --dev` in new worktrees. **Never symlink `.venv`** between worktrees (editable `.pth` points at one checkout).
- Open PRs against `main`; merge through the `alls-green` required check (`gh pr merge <n> --squash --auto`). Remove the worktree before `--delete-branch`.

## Commands

```bash
uv sync --dev                                    # Install Python deps
make lint                                        # Ruff, import-linter, gitleaks, actionlint, pyright
make format                                      # Ruff format
make test-unit                                   # Fast Python unit suite
make test-integration                            # Postgres testcontainers integration suite
uv run --no-sync pytest <path> -q --tb=short -n 0  # Single test / file
cd frontend && npm ci && npm run lint && npm run build && npm test
```

## Key Conventions

- **Python:** `uv`, Python 3.12+, Ruff (line-length 100, rules `E, F, I, UP, B, ASYNC`), Pyright (`basic`), `pytest` + `pytest-asyncio` (`asyncio_mode = "auto"`).
- **PostgreSQL:** `asyncpg` + Alembic. Never use `FOR UPDATE` with unqualified outer joins (`make check-for-update-joins`).
- **Frontend:** React 18, TypeScript (`tsc -b`), Vite, Vitest, ESLint.
- **No owner PII in git:** `scripts/check_owner_emails.py` blocks committing personal addresses.

## Issue Tracking (Beads)

Use `bd` (shared Dolt server via `.beads/metadata.json`). Do not run `bd sync` and never create `.beads/issues.jsonl`.

```bash
bd ready                    # Ready work
bd list --status open       # Open issues
bd update <id> --claim      # Claim work
bd close <id>               # Complete work
```
