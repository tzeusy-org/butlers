# AGENTS.md

Operational notes and technical gotchas for agents working on Butlers. See `CLAUDE.md` for architecture direction and daily commands.

## Worktrees & Environment

- Create worktrees from `origin/main` and run `./scripts/setup_worktree.sh` (copies `.beads/metadata.json` and links `frontend/node_modules` when cached).
- Keep `.beads/hooks/post-checkout` and `post-merge` exporting `BD_IMPORT_AUTO=false` so checkouts do not trigger a multi-minute JSONL re-import against the shared Dolt server.
- `.venv` in every worktree must be a real venv (`uv sync --dev`), never a symlink: its editable `.pth` binds `import butlers` to one tree. Root `conftest.py` fails fast if `butlers` imports outside `<checkout>/src`.
- Always verify tests actually test what they claim (no vacuous passes or mock-only illusions).

## Testing Notes

- `tests/` does not collect `roster/` unless you pass both paths (`pytest tests/ roster/`).
- `pyproject.toml` sets `-n 3 --dist loadfile` in `addopts`; pass `-n 0` when running a single test or debugging serial behavior.
- Clean up orphaned Postgres testcontainers with `scripts/reap_orphaned_testcontainers.py` if an interrupted integration run leaves containers behind.

## Technical Gotchas

- **PostgreSQL `FOR UPDATE` + outer joins:** Postgres rejects `FOR UPDATE` on the nullable side of an outer join at runtime (`FOR UPDATE OF <table>` is required). Enforced by `make check-for-update-joins`.
- **Roster import identity:** Load roster modules through `butlers.roster_imports.roster_module()`, not ad-hoc file loaders, so SQLAlchemy/Pydantic classes keep a single module identity.
- **Live dev stack (`butlers-dev`):** Runs on k3s from `deploy/helm/butlers` against `butlers-db-dev` (with real personal data and daily `butlers-backup` cronjobs). Always verify a fresh DB backup exists before running destructive schema overhauls.
- **GitHub merge queue:** `main-merge-queue` gates merges on the single `alls-green` job in `.github/workflows/ci.yml`. Remove a local worktree before `gh pr merge ... --delete-branch`.
