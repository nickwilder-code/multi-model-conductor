# Changelog

## Unreleased

- Added opt-in Runtime V3 strict ledger mode (`init --runtime-v3`, disabled by default; full V2 backward compatibility preserved):
  - Pure risk-prioritized next-action proposer (`scripts/scheduler.py`, `run_state.py next RUN`).
  - Task order schema (`writes`, `checks`), POSIX write-path conflict checks, cross-checkout canonical artifact/report digests, evidence-gated verification, and transitive invalidation scope (`scripts/contracts.py`).
  - Transactional event deduplication and optimistic sequence protection (`scripts/events.py`, `run_events` table, `--event-id`, `--expected-seq`, attempt-scoped `--attempt`).
  - Downstream invalidation (`run_state.py invalidate RUN TASK`), `stale` / in-flight `stale_input` handling, restricted re-execution, transactional history sample retraction and V3 verification-record guard, `CONDUCTOR_STATE_DIR` state isolation, strict JSON duplicate-key & per-command flag guards, Phase 1 unintegrated nested-dispatch guard (`subdelegation_authorized`/`subdelegation_reason`), installer whitelist updates, and automated regression tests (`R1`–`R12`).
- Added six workflow strategies, scoped read-only exploration, verified implementation briefs, task-specific context slices and revision tracking for resumed work.

## 2.1.0-rc.2

- Added a local installer with machine-readable discovery, preview, conflict checks, project scope and offline verification.
- Added Codex UI metadata, bilingual setup instructions and an agent-ready runtime package.

## 2.1.0-rc.1

- Added transactional reservations, dependency checks, interrupted-run reconciliation, late cost settlement and risk-based review panels.
- Added optional local outcome statistics and bounded ranking adjustments, templates and offline examples.
- Integrated dual-source routing, explicit presets, effort checks and read-only worktree audits. Single-source `match` outputs use the unified routing schema, and cleanup commands stay read-only.
