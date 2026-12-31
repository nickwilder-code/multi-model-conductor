# Multi-Model Conductor

[简体中文](README.zh-CN.md) · [MIT](LICENSE) · [Security](SECURITY.md)

A skill for coding agents that can delegate tasks. Adaptively choose the smallest viable workflow, run read-only exploration, build a precise spec with task-scoped context reuse, pick a model per task, reserve a budget, verify results and request independent reviews. The host controls execution, permissions, billing and cancellation. The Python tools run locally and never launch models themselves.

## Install or try it

**Ask an agent to install it.** Give a local agent with file and terminal access the trusted archive, extracted folder or published repository URL, then send this request.

> Install multi-model-conductor from the source I provided. Read INSTALL.md and SKILL.md first. Identify the current host and check the user-level destination. Install if missing, preserve conflicting versions, then verify offline. Report the path, status and invocation. Do not delegate tasks.

**Try without installing.** From the extracted folder run the following with Python 3.9+ and standard library SQLite. Git is required for workspace audits. The demo uses simulated capabilities and no API key, network, workers or persistent ledger. Expect verified and medium.

```sh
python3 install.py demo --json
```

### Pick one installation method

**User install.** Choose one target. A conflicting installation is preserved. Add --dry-run to preview.

```sh
python3 install.py install --agent codex
python3 install.py install --agent claude-code
```

**Project or custom directory.** Replace the example with an existing project or the parent skills directory.

```sh
python3 install.py install --agent codex --project "/path/to/project"
python3 install.py install --agent claude-code --project "/path/to/project"
python3 install.py install --dest "/path/to/skills"
```

**Windows PowerShell.** Use py -3 in place of python3.

```powershell
py -3 .\install.py install --agent codex
py -3 .\install.py verify --agent codex --json
```

**Skills CLI.** From the target project, list the skills in the extracted directory before installing. Add -g for user scope. This third-party tool may use the network and has its own overwrite behavior.

```sh
npx skills add https://github.com/nickwilder-code/multi-model-conductor --list
npx skills add https://github.com/nickwilder-code/multi-model-conductor --skill multi-model-conductor -a codex -a claude-code
```

**Git or manual copy.** Clone a trusted revision from https://github.com/nickwilder-code/multi-model-conductor and run the installer. Alternatively copy the extracted skill folder directly under ~/.agents/skills/ or ~/.claude/skills/. Keep SKILL.md directly inside multi-model-conductor. Exclude .git, private settings and credentials.

### Verify and invoke

Run `python3 install.py verify --agent codex --json` with the same target and project flags as installation. Open a fresh session if the host has not refreshed. Try `$multi-model-conductor run the offline demo only` in Codex or `/multi-model-conductor run the offline demo only` in Claude Code. The workflow is in Chinese. For [T3 Code](references/t3code-adapter.md), install for the active provider. Discovery alone does not grant worker access.

[Agent installation protocol and status codes](INSTALL.md) · [Examples](examples/README.md)

## Execution flow

The lead agent handles planning, coordination, verification and reporting. Local scripts select workflows and models, validate handoffs, maintain the ledger and perform read-only audits. The host executes workers, isolation, billing and cancellation.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/execution-flow-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="assets/execution-flow-light.png" />
  <img alt="Multi-Model Conductor execution flow and state machine" src="assets/execution-flow-light.png" width="100%" />
</picture>

<details>
<summary>Expand text-based Mermaid flow and state diagrams</summary>

```mermaid
flowchart TD
    Entry["User invokes skill<br/>Codex $multi-model-conductor / Claude /multi-model-conductor"] --> Branch{"Request type"}

    Branch -- "Install / check / demo" --> Install["INSTALL.md<br/>python3 install.py check | install | verify | demo --json"]
    Install --> InstallDone["Return path and status<br/>No network, workers or ledger writes"]

    Branch -- "Build / debug / resume / review" --> P1["Phase 1 · Adaptive strategy, exploration & precise spec<br/>strategy.py picks 1 of 6 workflows; explorer locates anchors; implementation-spec locks contracts, writes & checks"]
    P1 --> Mode{"New run or resume?"}
    Mode -- "New run" --> Init["run_state.py init / add (optional --runtime-v3)<br/>Write private SQLite or $CONDUCTOR_STATE_DIR (budget, deps, <=3 parallel, <=1 retry, <=2 review rounds); V3 locks schema_version=3, seq=1 & validates writes/checks via contracts.py"]
    Mode -- "Resume" --> Resume["run_state.py resume / next (V3)<br/>Reconcile host_id, --revision & worktrees; V3 read-only next runs scheduler.py (never redispatch/merge/release unknown attempts)"]

    Init --> P2
    Resume --> P2

    subgraph P2 ["Phase 2 · Action scheduling, routing, scoped handoff, reserve & dispatch"]
        Next["Optional V3 · scheduler.py next & events.py / contracts.py<br/>Risk-prioritized actions (reconcile_unknown → reverify → verify → resolve_block → propose_start → wait → report_failure / done); single-tx --event-id dedup, --expected-seq lock & writes conflict guard"] --> Caps["Read host model & effort catalog<br/>(no credentials or transcripts)"]
        Caps --> Rec["scripts/recommend.py<br/>Dual benchmarks (6h cache) / --offline / --preset / --model"]
        Rec --> Jev["Optional · Jev decision API<br/>Off by default; redacted labels only when authorized"]
        Jev --> Gate{"Recommendation present,<br/>no unknown host/write conflict &<br/>enforceable cost bound?"}
        Gate -- "No" --> Stop["Stop and explain the gap<br/>No silent downgrade, stale seq, write conflict or ranking-price guarantees"]
        Gate -- "Yes" --> Start["handoff.py build/read --task scoped brief (>5-file warning)<br/>run_state.py start --reserve --revision atomic hold (V3 adds --event-id, --expected-seq & conflict guard)"]
        Start --> Dispatch["Host dispatch (no full-pack broadcast; isolated worktree for parallel writes)<br/>V2 authorized workers may spawn bounded subagents (depth<=1, <=3); V3 Phase 1 disables unintegrated nested dispatch (default.json unchanged); bind --attempt --host-id + resources.json"]
    end

    P2 --> P3

    subgraph P3 ["Phase 3 · Event-driven wait, idempotent ledger, evidence verification & invalidation"]
        Wait["Wait on host next / notifications<br/>(no polling, timers or sleeps)"] --> Term["Terminal event: complete / fail / cancel<br/>V3 requires --attempt, --event-id, --expected-seq & complete --artifact; run_events deduplicates replays; unknown keeps reserve for settle --attempt"]
        Term --> Verify{"Lead verifies output & tests<br/>completed != verified"}
        Verify -- "verify" --> Unblock["Mark verified (V3 checks recomputed --artifact & structured --evidence)<br/>Unlock downstream tasks"]
        Verify -- "reject" --> Rej["Mark failed<br/>Retry via start only if under limit"]
        Unblock -. "V3 invalidate RUN TASK" .-> Inv["contracts.affected marks downstream completed/verified → stale<br/>In-flight tasks get stale_input=true (complete → stale, no direct verify) & retract collected samples"]
    end

    P3 --> P4

    subgraph P4 ["Phase 4 · Integrate, cross-review, guarded history & read-only audit"]
        Int["Verify ownership & real diffs<br/>Integrate as authorized, run build & tests"] --> Rev["handoff.py review (public reqs only) + recommend.py --role review<br/>low: lead / medium: 1 / high: 2 cross-family / critical: 2 + targeted checks"]
        Rev --> RevGate{"Confirmed Blocker / Major?"}
        RevGate -- "Yes (under 2 rounds)" --> Rework["Loop to Phase 2 / 3 to fix & re-test<br/>(new review round; V3 invalidates affected downstream on upstream change)"]
        RevGate -- "No or round cap hit" --> Hist["Optional · history.py collect<br/>Off by default; V3 validates stored verification digests, skips stale & retracts invalidated samples; >=5 matching samples to adjust scores"]
        Hist --> Audit["worktree_audit.py audit<br/>Read-only; never auto-removes worktrees or branches"]
        Audit --> Summary["Final summary<br/>Verification, links, risks, billed costs & unknowns"]
    end

    Inv -. "reverify / start (under retry limit)" .-> P2
    Rework -.-> P2
    Rej -.-> P2
```

### Task ledger state machine (`run_state.py`)

State lives outside the repository at `~/.local/state/multi-model-conductor/ledger.sqlite3` (or `$CONDUCTOR_STATE_DIR` when isolated) and uses SQLite transactions (`runs` + V3 `run_events`) to prevent duplicate dispatch, replay double-charging, race conditions and budget overruns.

```mermaid
stateDiagram-v2
    [*] --> pending: init / add
    pending --> running: start (deps verified, reserve held & no write conflict)
    running --> blocked: block (holds concurrency slot)
    blocked --> running: unblock
    running --> completed: complete (V3 requires --artifact; deps still locked)
    blocked --> completed: complete
    running --> stale: complete when stale_input (V3)
    blocked --> stale: complete when stale_input (V3)
    completed --> verified: verify (V3 requires recomputed --artifact & --evidence; unlocks dependents)
    completed --> failed: reject
    completed --> stale: invalidate (V3)
    verified --> stale: invalidate (V3)
    running --> failed: fail
    blocked --> failed: fail
    failed --> running: start (under retry limit)
    stale --> running: start / reverify (deps verified & under retry limit, V3)
    pending --> cancelled: cancel
    running --> cancelled: cancel
    blocked --> cancelled: cancel
    failed --> cancelled: cancel
    stale --> cancelled: cancel (V3)
    verified --> [*]
    cancelled --> [*]
```

- When a terminal event has no confirmed invoice (omitting `--actual`), its full reserve stays held until `settle RUN TASK --attempt N --actual AMOUNT` runs (including superseded past attempts).
- If an actual charge exceeds its reserve and a hard budget cap is set, the ledger marks `overrun` and blocks new dispatches; in Runtime V3, exhausted retries/budget or deadlocks emit explicit `report_failure` from `next RUN`, and `stale` tasks can never be verified directly without re-execution.

</details>

## Four core coordination capabilities

- **Smart exploration**: Read-only `explorer` role ([template](templates/explorer.md)) and `handoff.py locate` pinpoint symbols, call paths and tests, defaulting to `economy` under `auto` mode. Pass `--map-ready` to reuse verified code maps without redundant search.
- **Precise spec**: [Implementation spec](templates/implementation-spec.md) captures original requirements, shared contracts, verified anchors (path/symbol/lines/SHA-256), write scopes, decisions, non-goals and verification commands. Aim for 3–5 core read files per task (`handoff.py read` emits a soft warning above 5 files).
- **Context reuse**: `handoff.py build` writes a versioned context pack outside the checkout (blocking parallel write/parent collisions with `--parallel`), `read --task` extracts each worker's minimal brief and checks file digests, `run_state.py start --revision` records the revision for resume checks, and `review` returns only public requirements and contracts without private planner conclusions.
- **Adaptive workflow strategy**: `scripts/strategy.py` picks the smallest viable workflow from difficulty, risk, estimated turns, exploration scope, overlap, spec readiness and host isolation (≤5 turns stay in-session and adjust `effort` only; 6–15 turns prefer `explore_direct` after light exploration; >15 turns or clear planner/executor price gaps justify cross-model Spec handoff)—decoupled from model routing (`mode`).
- **Bounded worker sub-delegation**: Enabled by default (`subdelegation.enabled: true`, `max_depth: 1`, up to 3 subagents per task). When explicitly authorized by the lead, workers may spawn internal subagents with autonomous model selection inside their assigned write scope and budget, verifying and summarizing results on return.

| Strategy | When to use | Flow |
| --- | --- | --- |
| `direct` | Short, localized edit or validated spec ready | Lead completes directly |
| `explore_direct` | Unclear location, straightforward change | Explore → Lead implements |
| `plan_execute` | High-risk, multi-module or long task | Precise Spec → Implement |
| `explore_plan_execute` | Unfamiliar codebase needing contracts first | Explore → Precise Spec → Implement |
| `parallel_execute` | Independent, isolated tasks (overlap < 0.7) | Shared explore/plan → Parallel slices → Integrate |
| `independent_review` | Read-only review (`--intent review`) | Public requirements + real diff → Review |

### Choose a workflow and build handoffs

All commands below run locally without network access, worker dispatch or ledger writes. Only pass `--isolated` when the host provides isolated checkouts for independent tasks.

```sh
# 1. Pick an adaptive strategy and dependency plan (add --ledger for run_state.py)
python3 scripts/strategy.py --difficulty 4 --risk high --turns 24 --exploration high \
  --work api:backend ui:frontend --isolated

# 2. Build a context pack once, extract per-task briefs, and generate a clean review view
python3 scripts/handoff.py build --repo "$REPO" --input "$PRIVATE/spec.json" --output "$PRIVATE/pack.json" --parallel
python3 scripts/handoff.py read --repo "$CHECKOUT" --input "$PRIVATE/pack.json" --task api
python3 scripts/handoff.py review --input "$PRIVATE/pack.json"
```

See the [workflow and handoff guide](references/coordination.md) and [implementation spec](templates/implementation-spec.md).

## Choose a route

Use --caps-file, --caps-json or stdin with an array of model objects. For example, pass a provider, model and efforts as shown below. Replace the example with the actual host catalog.

```sh
python3 scripts/recommend.py --mode auto --role backend --difficulty 4 \
  --caps-json '[{"provider":"demo","model":"example","efforts":["medium","high"]}]'
```

This requests public benchmark data unless cached. An unknown model returns a null recommendation. The engine matches available efforts, applies quality floors and blends per-axis percentiles. Auto balances capability, cost and speed. Economy prefers lower known cost within a comparable source, fast prefers shorter known runtime, quality ranks capability, and custom uses an explicit preset. Results are heuristic. Inspect warnings and exclusions. Ranking prices are not invoices. See the [routing guide](references/routing.md) and [default settings](config/default.json).

## Track a run

Run the following once with an unused ID. These commands simulate the first task in a five-task plan. In production only record confirmed host events.

```sh
python3 scripts/run_state.py init demo-01 --config examples/offline.json --plan - < examples/tasks.json
python3 scripts/run_state.py start demo-01 design --reserve 0.50
python3 scripts/run_state.py complete demo-01 design --actual 0.25
python3 scripts/run_state.py verify demo-01 design
python3 scripts/run_state.py resume demo-01 --output compact
```

The API and UI tasks are now ready. The remaining budget is USD 1.75. Reserve an enforceable upper bound **before** dispatch, bind the host ID and keep unknown charges reserved. Never rerun an unresolved attempt. A strict limit requires host support. The local ledger cannot cap an external bill or coordinate independent machines. Use --role review with --risk low, medium, high or critical and --author to select an independent panel. Inspect review.missing before claiming coverage.

### Opt-in Runtime V3 strict mode (disabled by default)

For runs that require idempotent event handling, optimistic sequence checks, write-scope conflict preflight, artifact/evidence-gated verification, and downstream invalidation, initialize a new run with `--runtime-v3` (see [references/runtime-v3.md](references/runtime-v3.md)):

- `run_state.py init RUN --runtime-v3 --plan ...` sets `schema_version=3` and `seq=1`; V2 runs without the flag remain unchanged and are never silently upgraded.
- `run_state.py next RUN` (read-only) calls `scripts/scheduler.py` to propose risk-prioritized actions (`reconcile_unknown`, `reverify`, `verify`, `resolve_block`, `propose_start`, `wait`, `report_failure`, `done`).
- Write commands require `--event-id` and `--expected-seq` (backed by `scripts/events.py` and `run_events`), attempt-scoped commands require `--attempt`, `complete` requires `--artifact`, `verify` requires recomputed `--artifact` and structured `--evidence` (`scripts/contracts.py`), and `invalidate RUN TASK` marks affected downstream work `stale` (or `stale_input` while in flight).
- Phase 1 disables unintegrated nested sub-delegation on V3 runs without changing `config/default.json`. To roll back to V2 on new runs, omit `--runtime-v3` (finish any already-started V3 run with the matching V3 CLI).

History is opt-in. Use a trusted configuration containing {"history":{"enabled":true}} with both history.py collect RUN --config FILE and recommend.py --config FILE. Only matching model version, effort, role and difficulty groups with at least five samples influence dynamic scores. See [recovery and retention](references/lifecycle.md), [examples](examples/README.md) and [contributing](CONTRIBUTING.md).

## Data and license

The [MIT license](LICENSE) covers this software. [Arena leaderboard dataset](https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset) and [ModelDial](https://modeldial.com/leaderboard/coding) are external data sources. Their terms apply separately. No fetched snapshots, model weights, credentials or user records are distributed.
