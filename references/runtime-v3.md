# Runtime V3 Protocol Contract (Phase 1)

This document freezes the Phase 1 Runtime V3 contract for Multi-Model Conductor. Modules B (`scripts/scheduler.py`), C (`scripts/contracts.py`), D (`scripts/events.py`), and E (`scripts/run_state.py`, `scripts/history.py`, `install.py`) MUST conform strictly to every signature, field name, state transition, and error condition defined here.

---

## 1. Opt-In Activation and V2 Backward Compatibility

- Runtime V3 is **opt-in** and **disabled by default**.
- Only `run_state.py init RUN --runtime-v3 --plan ... [--config ...]` creates a V3 run.
- A V3 run initializes `state["schema_version"] = 3` and `state["seq"] = 1`.
- `init` without `--runtime-v3` and any existing ledger record lacking `schema_version == 3` MUST execute on the V2 code path unchanged.
- In-flight V2 runs are **never silently upgraded** to V3.
- V3-only commands (`next`, `invalidate`) MUST reject non-V3 runs with a `ValueError`.
- Existing V2 `config/default.json` defaults are **not modified** by Phase 1. In V3 runs, unintegrated nested sub-delegation is disabled by default at runtime (`state["subdelegation_authorized"] = False`, `state["subdelegation_reason"] = "unintegrated_nested_dispatch_disabled_in_v3_phase1"`), because nested spawns are not yet wired into the shared `run` slots, attempts, and budget ledger.
- Optional state directory isolation: setting the `CONDUCTOR_STATE_DIR` environment variable directs the SQLite ledger to that directory instead of `~/.local/state/multi-model-conductor` (useful for isolating Phase 1 V3 trials from live V2 processes without altering `HOME`). Unset preserves the exact V2 path.

---

## 2. V3 Task Order Schema (`--plan`)

`init --runtime-v3` and V3 `add` continue to accept a non-empty JSON array via `--plan` (or `--plan -` from stdin).

### Required fields (every task in V3)

| Field | Type | Constraints |
| --- | --- | --- |
| `id` | `str` | Opaque ID matching `^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$`; unique across the run |
| `role` | `str` | Opaque ID matching the same pattern |
| `depends_on` | `list[str]` | List of unique opaque task IDs (`[]` allowed); all references must exist in the run; DAG must be acyclic |
| `writes` | `list[str]` | Repository-relative POSIX path declarations (`[]` for read-only tasks). Directory scopes MUST end with `/`. Exact duplicates within one task are rejected |
| `checks` | `list[str]` | **Non-empty** list of **unique** opaque check IDs (`^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$`) |

### Optional V2 fields preserved

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `difficulty` | `int \| float` (not `bool`) | `3` | Finite, `1 <= difficulty <= 5` |
| `round` | `int` (not `bool`) | `1` | `1 <= round <= limits["max_review_rounds"]` |
| `model` | `str` | `"unknown"` | Opaque ID |
| `effort` | `str` | `"default"` | Opaque ID |

Any unknown key on a V3 task order raises `ValueError`.

### Write-Path Validation & Conflict Rules

Every string `p` in `writes` MUST satisfy all of:
1. Non-empty `str`, no leading/trailing whitespace, no NUL (`\0`) or control characters.
2. Not absolute (does not start with `/`), no Windows drive letter (`PureWindowsPath(p).drive == ""`).
3. No backslashes (`\` forbidden).
4. No empty path segments (`//` forbidden, except a single trailing `/` marking a directory).
5. No `.` or `..` path segments.
6. Not targeting `.git` (no segment equal to `.git` case-insensitively).

Path declarations are a **preflight guard**; execution isolation remains the host's responsibility.

Two write paths `a` and `b` conflict (`writes_conflict`) iff (comparing normalized POSIX strings without trailing `/` using `.casefold()`):
- `pa == pb` (same file, same dir, or `src/a` vs `src/a/`), OR
- `pb.startswith(pa + "/")` OR `pa.startswith(pb + "/")` (directory/ancestor vs nested file or subdirectory).

Examples:
- `src/a/` vs `src/a/x.py` → **conflict**
- `src/a/` vs `src/a/sub/` → **conflict**
- `src/a` vs `src/a/` → **conflict**
- `src/a/` vs `src/ab/` → **no conflict** (allowed in parallel)
- `[]` vs anything → **no conflict** (read-only tasks)

Serial dependencies (e.g., `ui` depends on `api` and both declare `src/shared/`) are allowed in the plan; conflict checks forbid **concurrent** execution of conflicting tasks (against active `running`/`blocked` tasks at `start` time, and pairwise among proposed concurrent starts in `scheduler.propose`).

---

## 3. Artifact Digest Specification

`artifact` is a 64-character lowercase hexadecimal SHA-256 digest (`^[0-9a-f]{64}$`) identifying the delivered output of a completed attempt. It is distinct from `start --revision` (which fingerprints the input context pack slice).

### A. File Deliverables (`writes` non-empty)

Given `repo_root` (existing directory) and `writes` (validated list of repo-relative paths), plus optional `deleted` (list of repo-relative file paths within `writes` known to be absent):
1. Resolve `root = Path(repo_root).resolve(strict=True)`.
2. For every declared path in `writes`:
   - Walk path components from `root`; if any traversed symlink or discovered entry symlink resolves outside `root`, raise `ValueError("Symlink escapes repository")`.
   - For a directory declaration (ending with `/`):
     - If the directory exists on disk, recursively traverse all files and symlinks inside it (skipping `.git` if encountered, checking every directory and entry for escaping symlinks). This covers newly added files, modified tracked files, and untracked deliverable files inside the declared `writes` scope.
     - For regular files: record `{"path": "<posix-rel>", "sha256": "<sha256(bytes)>", "type": "file"}`.
     - For in-repo symlinks: record `{"path": "<posix-rel>", "sha256": "<sha256(readlink_utf8)>", "type": "symlink"}`.
     - If the declared directory does not exist on disk: record `{"path": "<spec>", "sha256": null, "type": "deleted"}`.
   - For a file declaration (not ending with `/`):
     - If it exists as a regular file: record `{"path": "<spec>", "sha256": "<sha256(bytes)>", "type": "file"}`.
     - If it exists as an in-repo symlink: record `{"path": "<spec>", "sha256": "<sha256(readlink_utf8)>", "type": "symlink"}`.
     - If it exists as a directory: raise `ValueError("Directory path must end with '/'")`.
     - If it does not exist on disk: record `{"path": "<spec>", "sha256": null, "type": "deleted"}`.
3. For any explicit path in `deleted`:
   - Validate it is a valid non-directory repo-relative path **directionally contained** within `writes` (a file spec covers only itself; a directory spec ending with `/` covers strictly nested paths beneath that directory — parent paths and fictional children beneath file specs are rejected) and does not currently exist on disk (raise `ValueError` otherwise).
   - Record `{"path": "<rel>", "sha256": null, "type": "deleted"}`.
4. Deduplicate entries by `path` and sort lexicographically by `path`.
5. Serialize `{"entries": sorted_entries, "kind": "files"}` via canonical JSON (`sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False`) and return `hashlib.sha256(encoded_utf8).hexdigest()`.

### B. Read-Only Report Deliverables (`writes == []`)

Computed directly as `hashlib.sha256(report_bytes).hexdigest()` over the exact delivered report bytes.

### C. Verification Rule

The lead MUST recompute the artifact digest in the deliverable checkout immediately before `verify`. If the checkout or deliverable cannot be read, the task MUST remain in `awaiting_verification` (never call `verify`).

---

## 4. Verification Evidence Schema

`verify` requires `--artifact <64-hex>` (recomputed) and `--evidence <json-or-file-or-stdin>`.

```json
{
  "task": "api",
  "attempt": 1,
  "artifact": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "checks": [
    {"id": "unit", "result": "pass", "ref": "test-run-17"}
  ],
  "verifier": "reviewer-1"
}
```

Validation rules (`validate_evidence`):
- `evidence` MUST be a dict with exact keys `{"task", "attempt", "artifact", "checks", "verifier"}` (no extra keys).
- `evidence["task"]` MUST equal the task ID.
- `evidence["attempt"]` MUST be an `int` (not `bool`) equal to `attempt_no`, and `1 <= attempt_no <= len(task["attempts"])`.
- `recorded_artifact = task["attempts"][attempt_no - 1].get("artifact")` MUST be a valid 64-hex SHA-256.
- Both `artifact` (recomputed before verify) AND `evidence["artifact"]` MUST be valid 64-hex SHA-256 strings equal to `recorded_artifact`.
- `evidence["verifier"]` MUST be a valid opaque ID (`^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$`).
- `evidence["checks"]` MUST be a non-empty list of dicts, each with exact keys `{"id", "result", "ref"}`:
  - `id` MUST match `task["checks"]` exactly (no duplicates, no missing checks, no unknown checks).
  - `result` MUST equal `"pass"`. Any `"fail"`, `"inconclusive"`, or other value is rejected.
  - `ref` MUST be a non-empty single-line printable string (1..256 chars, stripped non-empty, no `\r`/`\n`/`\0`). Prefer opaque run/check identifiers (e.g. `test-run-17`) rather than local filesystem paths or token-like strings.
- V3 JSON parsing for `--plan` and `--evidence` MUST reject duplicate object keys at every nesting level, reject non-regular files (e.g. FIFOs/devices/directories) and inputs larger than 2 MiB (including bounded stdin for `init`, `add`, and `verify`), and surface excessive nesting as `ValueError` (including canonical digest encoding).
- Stored V3 verification records are validated consistently across `scheduler.py`, `run_state.py`, and `history.py` via a single shared `contracts.is_valid_stored_verification(task_id, task)` helper that re-validates the full evidence schema and recomputes the canonical `evidence_digest`.
- Only identifiers, check refs, verifier, artifact, and `evidence_digest` (SHA-256 of canonical normalized evidence JSON) are persisted. Commands or raw evidence logs are NEVER executed or stored.

---

## 5. V3 CLI Specification (`scripts/run_state.py`)

### Read-Only Commands (do not increment `seq`)
- `resume RUN [--output compact|normal|verbose]` — works on V2 and V3.
- `next RUN` — requires V3 (`schema_version == 3`); passes un-trimmed `summary(state)` to `scheduler.propose` and returns the action proposal JSON augmented with `subdelegation_authorized` and `subdelegation_reason`. Does not accept `--output` or write flags.

### Write Commands

All V3 commands enforce a strict per-command flag whitelist, disable ambiguous option abbreviations (`allow_abbrev=False`), and reject duplicate singleton CLI options (such as repeated `--evidence` or `--task-id`). Leading-dash opaque task IDs (such as `--`) may be passed unambiguously via `--task-id=<ID>` instead of positional `TASK`.

| Command | V3 Required Flags | Attempt Scoped? | Notes |
| --- | --- | --- | --- |
| `init RUN` | `--runtime-v3 --plan ... [--config ...]` | No | Initializes `schema_version=3, seq=1`, `subdelegation_authorized=false`, `subdelegation_reason`; fails if `RUN` exists |
| `add RUN` | `--plan ... --event-id ID --expected-seq N` | No | Appends new V3 tasks only; never alters in-flight tasks |
| `start RUN TASK` | `--event-id ID --expected-seq N [--reserve X] [--revision H]` | No | Starts attempt `len(attempts)+1` from `pending`, `failed`, or `stale` only when no active task has unknown host state, no `verified` task lacks valid V3 evidence, all deps are validly verified, retries & dispatches remain, slots free, no active write conflict, and strict budget is not overrun/exhausted; clears any stale task-level `host_state` marker |
| `bind RUN TASK` | `--attempt A --host-id H --event-id ID --expected-seq N` | Yes (`A == len(attempts)`) | Only when `status in ("running","blocked")`; allows binding when `host_id` is missing/empty/null, or re-confirming the exact same `host_id` when `host_state == "unknown"`, clearing explicit `host_state` markers while forbidding replacement of an existing valid binding |
| `block RUN TASK` | `--attempt A --event-id ID --expected-seq N` | Yes (`A == len(attempts)`) | Only from `running`; keeps slot |
| `unblock RUN TASK` | `--attempt A --event-id ID --expected-seq N` | Yes (`A == len(attempts)`) | Only from `blocked` |
| `complete RUN TASK` | `--attempt A --artifact SHA256 --event-id ID --expected-seq N [--actual X]` | Yes (`A == len(attempts)`) | Records `artifact`; clears `host_state`; if `attempt.stale_input` is true, transitions to `stale` (never `completed`), else `completed` |
| `fail RUN TASK` | `--attempt A --event-id ID --expected-seq N [--actual X]` | Yes (`A == len(attempts)`) | Transitions `running`/`blocked` → `failed`; clears `host_state` |
| `cancel RUN TASK` | `--event-id ID --expected-seq N [--attempt A] [--actual X]` | When active (`running`/`blocked`) | Active requires `A == len(attempts)` and clears `host_state`; non-active (`pending`/`failed`/`stale`) forbids active-attempt mismatch |
| `verify RUN TASK` | `--attempt A --artifact SHA256 --evidence SPEC --event-id ID --expected-seq N [--findings ...]` | Yes (`A == len(attempts)`) | Only from `completed` (forbids `stale`); validates evidence and persists normalized verification summary on attempt |
| `reject RUN TASK` | `--attempt A --event-id ID --expected-seq N [--findings ...]` | Yes (`A == len(attempts)`) | Only from `completed`; transitions to `failed` |
| `settle RUN TASK` | `--attempt A --actual X --event-id ID --expected-seq N` | Any past attempt `1 <= A <= len(attempts)` | Settles previously unknown (`actual is None`) charge even on superseded attempts |
| `invalidate RUN TASK` | `--event-id ID --expected-seq N` | No | Marks `completed`/`verified` tasks in `affected(tasks, TASK)` as `stale`, marks `running`/`blocked` tasks with `attempts[-1]["stale_input"] = True` (preserving `host_id` and reserve), retracts any previously collected `samples` for transitioned (`changed`) tasks in the same transaction, and returns both `invalidated` (affected chain) and `changed` (actually transitioned IDs) |

### Event Deduplication & Atomic Transaction Protocol

Table DDL (created via `events.ensure_events(db)` inside the caller's transaction):

```sql
CREATE TABLE IF NOT EXISTS run_events (
  run TEXT NOT NULL,
  event_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  payload_digest TEXT NOT NULL,
  PRIMARY KEY(run, event_id),
  UNIQUE(run, seq)
);
```

Inside a single `BEGIN IMMEDIATE` SQLite transaction for every V3 write command (except `init`):
1. `ensure_events(db)`
2. Load `state` from `runs` (verify `schema_version == 3`).
3. Construct canonical business `payload` from parsed arguments (`command`, `task`, `attempt`, `reserve`, `actual`, `host_id`, `revision`, `artifact`, `plan`, `evidence`, `findings`, `confirmed`, `major` — strictly excluding `--output`, file paths, `--expected-seq`, source code, prompts, credentials, and raw evidence bodies).
4. Call `events.check_event(db, run, event_id, payload, expected_seq, state["seq"])`:
   - Checks duplicate `(run, event_id)` **first**, before checking `expected_seq == current_seq`.
   - Same `(run, event_id)` + same `payload_digest` → returns `{"duplicate": True, "seq": original_seq, "payload_digest": digest}`. Caller performs **zero state mutation**, zero double-charging, zero re-dispatch, and outputs current summary with `duplicate: true` and `event_seq: original_seq`.
   - Same `(run, event_id)` + different `payload_digest` → raises `ValueError`.
   - New `event_id` with `expected_seq != state["seq"]` → raises `ValueError`.
5. Validate attempt, order, evidence, conflicts, limits, and apply state transition.
6. Increment `state["seq"] += 1`.
7. `UPDATE runs SET data=? WHERE id=?`.
8. `events.record_event(db, run, event_id, payload, state["seq"])`.
9. Commit (or roll back everything on any exception).

---

## 6. Frozen Module Interfaces

### Module B: `scripts/scheduler.py`

```python
def propose(summary: dict) -> dict:
    ...
```

- Pure function: no DB access, no network, no subprocesses, no model launch, no mutation of `summary`.
- Input: un-trimmed `summary(state)` dict.
- Output dict fields:
  - `seq`: `int`
  - `ready`: `list[str]` (sorted eligible ready task IDs)
  - `reconcile`: `list[str]` (sorted active task IDs)
  - `awaiting_verification`: `list[str]` (sorted completed task IDs)
  - `slots`: `int` (`max(0, max_parallel_agents - len(reconcile))`)
  - `unknown_charges`: `int` (preserved from `summary`, never zeroed to hide unknown actual costs)
  - `unsettled_reserves_usd`: `float` (preserved from `summary`)
  - `remaining_usd`: `float | None` (preserved from `summary`)
  - `actions`: `list[dict]`, each `{"kind": str, "task": str | None, "reason": str}` (optional `"details": list[str]` on `report_failure`, and on `wait` when strict budget is exhausted or overrun).
  - Note: `run_state.py next RUN` appends `subdelegation_authorized` and `subdelegation_reason` at top level from the V3 run state.
- Action priority order:
  1. `reconcile_unknown`: active tasks whose host state is unknown (missing from `tasks`, empty `attempts`, missing/empty `host_id`, or host-adapter-supplied `host_state == "unknown"`; cleared via `bind` or a terminal event), plus (when `schema_version == 3`) any `verified` task whose latest attempt lacks a valid V3 `verification` record (`reason="verified_without_valid_evidence"`). Suppresses new `reverify` and `propose_start` until reconciled.
  2. `reverify`: `stale` tasks whose dependencies are all validly `verified`, retry & dispatch & strict-budget & slot & write-conflict checks pass (sorted by ID; each claims 1 slot, 1 dispatch, and its `writes` scope).
  3. `verify`: tasks in `awaiting_verification` (sorted by ID; allowed even when strict budget is exhausted or overrun).
  4. `resolve_block`: bound tasks with `status == "blocked"` (sorted by ID; still occupy concurrency slots).
  5. `propose_start`: eligible `ready` tasks (sorted by ID; filters out `stale`, unverified/blocked/failed/cancelled upstream, active & pairwise write conflicts; blocked when strict `max_cost_usd` is overrun or `remaining_usd <= 0`; capped at `min(remaining_slots, remaining_dispatches, eligible_count)`).
  6. `wait`: emitted only when no action from (1)–(5) applies AND at least one bound `running` task is in flight. If strict budget is exhausted or overrun, includes `details: ["strict_budget_exhausted" | "strict_budget_overrun"]`.
  7. `report_failure`: emitted when no action from (1)–(5) applies, no in-flight `running` task exists, and not all tasks are validly `verified` (e.g., retries exhausted on `failed` or `stale` tasks, cancelled tasks, strict budget exhausted/overrun, dispatch limit reached, or deadlock). Never waits infinitely.
  8. `done`: emitted ONLY when `tasks` is non-empty, every task is validly `verified`, and no active/pending/unverified tasks exist.

### Module C: `scripts/contracts.py`

```python
def validate_order(order: dict) -> dict: ...
def writes_conflict(writes_a: list[str], writes_b: list[str]) -> bool: ...
def find_write_conflicts(task_writes: dict[str, list[str]]) -> list[tuple[str, str]]: ...
def compute_artifact_digest(
    repo_root: str | Path,
    writes: list[str],
    *,
    deleted: list[str] | None = None,
) -> str: ...
def compute_report_digest(content: bytes) -> str: ...
def validate_evidence(
    task: dict,
    attempt_no: int,
    artifact: str,
    evidence: dict,
    *,
    task_id: str | None = None,
) -> dict: ...
def affected(tasks: dict, task_id: str) -> list[str]: ...
```

All functions raise `ValueError` on invalid input.

### Module D: `scripts/events.py`

```python
def ensure_events(db: sqlite3.Connection) -> None: ...
def canonical_digest(payload: Any) -> str: ...
def check_event(
    db: sqlite3.Connection,
    run: str,
    event_id: str,
    payload: dict,
    expected_seq: int,
    current_seq: int,
) -> dict: ...
def record_event(
    db: sqlite3.Connection,
    run: str,
    event_id: str,
    payload: dict,
    seq: int,
) -> str: ...
```

All functions operate strictly within the caller's SQLite connection and transaction (never open a second connection, never call `commit()` or `rollback()`).

---

## 7. Invalidation, Stale Re-Execution & History Rules

- `invalidate RUN TASK`:
  - Uses `contracts.affected(tasks, TASK)` to find `TASK` and all transitive dependents (leaving independent tasks untouched).
  - `completed` or `verified` targets → `status = "stale"`, preserving all attempts, artifacts, verifications, and cost records. Direct `verify` on `stale` is forbidden.
  - `running` or `blocked` targets → retain status, `host_id`, and reserve; set `attempts[-1]["stale_input"] = True`. When `complete` arrives for that attempt, it transitions to `stale` instead of `completed` so stale output can never be verified.
- Restricted re-execution from `stale`:
  - `start RUN TASK` accepts `status == "stale"` ONLY when all `depends_on` are `verified` and `len(attempts) <= limits["max_retries_per_task"]` (plus normal concurrency, dispatch, write-conflict, and budget checks).
  - When retry or dispatch budget is exhausted, report the limit failure; never reset retry counters or invent synthetic task IDs to bypass limits.
- History collection (`scripts/history.py`):
  - Never counts `stale` or invalidated tasks as verified successes.
  - `invalidate` retracts previously collected `samples` for all transitioned (`changed`) affected tasks within the same SQLite transaction (preserving independent tasks' samples and unchanged exhausted-failure samples).
  - For V3 runs, `history.py collect` validates verified tasks via `contracts.is_valid_stored_verification(task_id, task)`, retracting any stale or invalid sample if present.
- Pre-release development compatibility note: V3 ledgers created with earlier unreleased draft revisions before Phase 1 canonical payload finalization are not guaranteed replay-compatible with the finalized V3 payload schema; always test Phase 1 V3 runs in a fresh isolated `HOME` or `CONDUCTOR_STATE_DIR`. V2 ledgers remain 100% compatible.
