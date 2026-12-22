# Campusly AI Engine

This is the standalone durable group assistant service for Campusly, consuming room events over frozen **Messaging Schema v6 (F8)** durable subscriptions (`/v1/subscriptions*`) and reading authoritative Campusly business data strictly through Core's allowlisted `/ai-tools/v1/*` contract. Model output and group chat text are untrusted; Core owns users, organizations, activities and permissions; Messaging owns conversations, membership, roles and canonical history; AI Engine owns group settings, deduplication, leased run execution, extracted knowledge and escalations.

Read in order: [constitution](docs/engineering/constitution.md), [founding decisions](docs/decisions/foundation.md), [Core AI-tools contract](docs/contracts/core-ai-tools.md), [Engine API & metadata contract](docs/contracts/engine-api.md), [roadmap](docs/engineering/roadmap.md), the current milestone handoff under [`docs/handoff/`](docs/handoff/), then the selected task's code and tests. Run `git status` and inspect history before editing. The roadmap describes possible work. An owner request selects a task. Keep local verification, live LLM smoke checks, experiments, owner acceptance and submission distinct.

Local instructions in this file take precedence over the global `AGENTS.md` where they differ.

## Repository workflow

- **Base branch, task branches and worktrees:** The base integration branch for this repository is **`grp-ai-engine`**. Start each task from `grp-ai-engine` on a task branch (for example `t3/<task>` or `<milestone>/<task>`) in its own worktree; do not develop directly on `grp-ai-engine`. Run `make down` before switching branches on the default PostgreSQL port (Compose project and PostgreSQL volume are branch-scoped via `Makefile`).
- **Verification and merge gate:** Merge code, schema, or infra work into `grp-ai-engine` only after `make check` (`ruff check`, `ruff format --check`, strict `pyright`) and `make verify` (real-PostgreSQL migrations + full `pytest` suite) pass on a clean tree. Commit code first, verify at that exact SHA, then record the SHA, commands, and raw outcomes in `docs/engineering/evidence/` and update contracts/ADRs (when boundaries change) plus a concise handoff in `docs/handoff/`. Commit the evidence and handoff, then tag that baseline commit.
- **Tags (milestone checkpoints):** Create an immutable annotated local tag on every verified milestone baseline (the commit containing the verified code plus evidence and handoff commit) named `<milestone>-verified` (for example `m1-verified`, `m2-verified`, `m3-verified`, `m4-verified`). Never move or delete an existing tag. Tags are the primary checkpoints for later review and evaluation.
- **Migrations:** New Alembic migrations under `migrations/versions/` take the next ordinal (`0002_<name>.py`, …) and are append-only — never edit a released migration (`0001_initial.py`, etc.). Verify fresh and upgrade paths against real PostgreSQL in `tests/db/`, and document rollback, backup, and data-loss handling (no destructive down migrations on non-disposable databases).
- **Authorization boundaries:** Never push, publish, deploy, open a PR, or touch `CAMS`, `campusly-messaging`, or `cams-h5` branches without explicit owner authorization (normative rules live in [constitution.md](docs/engineering/constitution.md)).

## Commit & tag style

- Follow the global commit and tag style rules. Repo-specific override: fold review fixes into the corresponding logical commit (or squash/reword feature and worktree branches) before merging into `grp-ai-engine` (not `main`), so the commit history reflects coherent software changes rather than iterative review/fix chatter.
