# Multi-Model Conductor V2

[简体中文](README.zh-CN.md) · [MIT](LICENSE) · [Security](SECURITY.md)

A skill for coding agents that can delegate tasks. Choose a model for each task, reserve a budget, verify results and request independent reviews. The host controls execution, permissions, billing and cancellation. The Python tools run locally and never launch models themselves.

## Install or try it

**Ask an agent to install it.** Give a local agent with file and terminal access the trusted archive, extracted folder or published repository URL, then send this request.

> Install multi-model-conductor-v2 from the source I provided. Read INSTALL.md and SKILL.md first. Identify the current host and check the user-level destination. Install if missing, preserve conflicting versions, then verify offline. Report the path, status and invocation. Do not delegate tasks.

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
npx skills add "/path/to/multi-model-conductor-v2" --list
npx skills add "/path/to/multi-model-conductor-v2" --skill multi-model-conductor-v2 -a codex -a claude-code
```

**Git or manual copy.** Once published, substitute the actual repository URL for the local CLI source or clone a trusted revision and run the installer. Alternatively copy the extracted skill folder directly under ~/.agents/skills/ or ~/.claude/skills/. Keep SKILL.md directly inside multi-model-conductor-v2. Exclude .git, private settings and credentials.

### Verify and invoke

Run `python3 install.py verify --agent codex --json` with the same target and project flags as installation. Open a fresh session if the host has not refreshed. Try `$multi-model-conductor-v2 run the offline demo only` in Codex or `/multi-model-conductor-v2 run the offline demo only` in Claude Code. The workflow is in Chinese. For [T3 Code](references/t3code-adapter.md), install for the active provider. Discovery alone does not grant worker access.

[Agent installation protocol and status codes](INSTALL.md) · [Examples](examples/README.md)

## Execution flow

The lead agent handles planning, coordination, verification and reporting. Local scripts only handle routing, ledger bookkeeping and read-only auditing. The host executes workers, isolation, billing and cancellation.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/execution-flow-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="assets/execution-flow-light.png" />
  <img alt="Multi-Model Conductor V2 execution flow and state machine" src="assets/execution-flow-light.png" width="100%" />
</picture>

<details>
<summary>Expand text-based Mermaid flow and state diagrams</summary>

```mermaid
flowchart TD
    Entry["User invokes skill<br/>Codex $multi-model-conductor-v2 / Claude /multi-model-conductor-v2"] --> Branch{"Request type"}

    Branch -- "Install / check / demo" --> Install["INSTALL.md<br/>python3 install.py check | install | verify | demo --json"]
    Install --> InstallDone["Return path and status<br/>No network, workers or ledger writes"]

    Branch -- "Build / debug / resume / review" --> P1["Phase 1 · Plan & 5-axis difficulty<br/>Tier L0 / L1 / L2 / L3, lock shared contracts"]
    P1 --> Mode{"New run or resume?"}
    Mode -- "New run" --> Init["run_state.py init / add<br/>Write private SQLite (budget, deps, max 3 parallel, 1 retry, 2 review rounds)"]
    Mode -- "Resume" --> Resume["run_state.py resume<br/>Reconcile host_id & worktrees (never redispatch/merge/release unknown attempts)"]

    Init --> P2
    Resume --> P2

    subgraph P2 ["Phase 2 · Route, reserve & dispatch"]
        Caps["Read host model & effort catalog<br/>(no credentials or transcripts)"] --> Rec["scripts/recommend.py<br/>Dual benchmarks (6h cache) / --offline / --preset / --model"]
        Rec --> Jev["Optional · Jev decision API<br/>Off by default; redacted labels only when authorized"]
        Jev --> Gate{"Recommendation present &<br/>enforceable cost bound?"}
        Gate -- "No" --> Stop["Stop and explain the gap<br/>No silent downgrade or ranking-price guarantees"]
        Gate -- "Yes" --> Start["run_state.py start --reserve<br/>Atomic budget hold; fail stops dispatch"]
        Start --> Dispatch["Host dispatch (shared for read-only / isolated worktree for parallel writes)<br/>run_state.py bind --host-id + record resources.json"]
    end

    P2 --> P3

    subgraph P3 ["Phase 3 · Event-driven wait & independent verification"]
        Wait["Wait on host next / notifications<br/>(no polling, timers or sleeps)"] --> Term["Terminal event: complete / fail / cancel<br/>Pass --actual if billed; unknown keeps reserve for settle"]
        Term --> Verify{"Lead verifies output & tests<br/>completed != verified"}
        Verify -- "verify" --> Unblock["Mark verified<br/>Unlock downstream tasks"]
        Verify -- "reject" --> Rej["Mark failed<br/>Retry via start only if under limit"]
    end

    P3 --> P4

    subgraph P4 ["Phase 4 · Integrate, cross-review & read-only audit"]
        Int["Verify ownership & real diffs<br/>Integrate as authorized, run build & tests"] --> Rev["recommend.py --role review --author ...<br/>low: lead / medium: 1 / high: 2 cross-family / critical: 2 + targeted checks"]
        Rev --> RevGate{"Confirmed Blocker / Major?"}
        RevGate -- "Yes (under 2 rounds)" --> Rework["Loop to Phase 2 / 3 to fix & re-test<br/>(new review round)"]
        RevGate -- "No or round cap hit" --> Hist["Optional · history.py collect<br/>Off by default; >=5 matching samples to adjust scores"]
        Hist --> Audit["worktree_audit.py audit<br/>Read-only; never auto-removes worktrees or branches"]
        Audit --> Summary["Final summary<br/>Verification, links, risks, billed costs & unknowns"]
    end

    Rework -.-> P2
    Rej -.-> P2
```

### Task ledger state machine (`run_state.py`)

State lives outside the repository at `~/.local/state/multi-model-conductor-v2/ledger.sqlite3` and uses SQLite transactions to prevent duplicate dispatch, race conditions and budget overruns.

```mermaid
stateDiagram-v2
    [*] --> pending: init / add
    pending --> running: start (deps verified & reserve held)
    running --> blocked: block (holds concurrency slot)
    blocked --> running: unblock
    running --> completed: complete (deps still locked)
    blocked --> completed: complete
    completed --> verified: verify (unlocks dependents)
    completed --> failed: reject
    running --> failed: fail
    blocked --> failed: fail
    failed --> running: start (under retry limit)
    pending --> cancelled: cancel
    running --> cancelled: cancel
    blocked --> cancelled: cancel
    failed --> cancelled: cancel
    verified --> [*]
    cancelled --> [*]
```

- When a terminal event has no confirmed invoice (omitting `--actual`), its full reserve stays held until `settle RUN TASK --attempt N --actual AMOUNT` runs.
- If an actual charge exceeds its reserve and a hard budget cap is set, the ledger marks `overrun` and blocks new dispatches.

</details>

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

History is opt-in. Use a trusted configuration containing {"history":{"enabled":true}} with both history.py collect RUN --config FILE and recommend.py --config FILE. Only matching model version, effort, role and difficulty groups with at least five samples influence dynamic scores. See [recovery and retention](references/lifecycle.md), [examples](examples/README.md) and [contributing](CONTRIBUTING.md).

## Data and license

The [MIT license](LICENSE) covers this software. [Arena leaderboard dataset](https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset) and [ModelDial](https://modeldial.com/leaderboard/coding) are external data sources. Their terms apply separately. No fetched snapshots, model weights, credentials or user records are distributed.
