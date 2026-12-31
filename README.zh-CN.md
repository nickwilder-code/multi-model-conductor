# 多模型协同

[English](README.md) · [MIT 许可证](LICENSE) · [安全说明](SECURITY.md)

把一个需求按复杂度与风险自适应拆成可独立验收的任务，先只读探索并生成精准 Spec 与按任务切片的上下文包，再按难度、价格和速度选择模型、核验结果并安排独立审查。主 Agent 协调流程，宿主负责调用模型、权限、计费和取消。脚本只在本地做策略选择、选型、交接校验、记账及只读审计。

## 安装与试用

**让 Agent 安装。** 将可信 ZIP、解压目录或已发布的仓库链接交给有本地文件和终端权限的 Agent，再发送下面这句话。

> 请从我提供的来源安装 multi-model-conductor。先阅读根目录 INSTALL.md 和 SKILL.md，识别当前宿主，检查用户级安装。如果不存在就安装，已有不同版本请保留并告知我。最后离线验证，返回安装路径、结果和调用方式。不要派发模型任务。

**只想试用。** 解压后进入含 install.py 的目录，执行下方命令。需要 Python 3.9+ 和标准库 SQLite，工作区审计另需 Git。示例使用模拟模型清单，不联网、不写账本、不需要密钥。返回 verified 和 medium 表示预设推荐成功。

```sh
python3 install.py demo --json
```

### 选择一种安装方式

**个人安装**，按实际宿主选择一行。已有同名安装且内容不一致时会停止。

```sh
python3 install.py install --agent codex
python3 install.py install --agent claude-code
```

**项目或自定义目录**，把示例路径换成已有项目根目录或技能父目录。项目安装便于团队共享。可加 --dry-run 预览。

```sh
python3 install.py install --agent codex --project "/path/to/project"
python3 install.py install --agent claude-code --project "/path/to/project"
python3 install.py install --dest "/path/to/skills"
```

**Windows PowerShell**，进入解压目录后运行。其他命令也可将 python3 换成 py -3。

```powershell
py -3 .\install.py install --agent codex
py -3 .\install.py verify --agent codex --json
```

**Skills CLI**，已安装 Node.js 时，可在目标项目中指定解压目录的绝对路径。先列出可识别技能，再选择安装。加 -g 改为个人安装。该方式使用第三方工具，可能访问网络，覆盖行为由 CLI 管理。

```sh
npx skills add https://github.com/nickwilder-code/multi-model-conductor --list
npx skills add https://github.com/nickwilder-code/multi-model-conductor --skill multi-model-conductor -a codex -a claude-code
```

**Git 或手动复制**。可从 https://github.com/nickwilder-code/multi-model-conductor 克隆可信版本后运行安装器，也可将解压后包含 SKILL.md 的整个技能目录复制到 ~/.agents/skills/ 或 ~/.claude/skills/ 下。确保最终路径只有一层 multi-model-conductor，不要复制 .git、密钥和本地配置。

### 验证安装并唤起

运行 `python3 install.py verify --agent codex --json`，按安装时的目标替换参数，项目安装须带相同的 --project。若宿主尚未刷新，重新打开会话再试。

- Codex 输入 `$multi-model-conductor 请离线演示选型，不派发任务`。
- Claude Code 输入 `/multi-model-conductor 请离线演示选型，不派发任务`。
- [T3 Code](references/t3code-adapter.md) 按当前提供方安装。识别 Skill 不会自动开通其他模型或委派权限。

[Agent 安装协议与状态码](INSTALL.md) · [更多试用场景](examples/README.md)

## 执行流程

主 Agent 负责规划、协调、核验与交付；本地脚本负责策略选择、模型选型、交接校验、记账和只读审计；实际调用、隔离、计费与取消由宿主完成。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/execution-flow-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="assets/execution-flow-light.png" />
  <img alt="Multi-Model Conductor 执行流程与状态机" src="assets/execution-flow-light.png" width="100%" />
</picture>

<details>
<summary>展开文本版 Mermaid 流程图与状态机</summary>

```mermaid
flowchart TD
    Entry["用户触发 Skill<br/>Codex $multi-model-conductor / Claude /multi-model-conductor"] --> Branch{"请求类型"}

    Branch -- "安装 / 检查 / 试用" --> Install["INSTALL.md<br/>python3 install.py check | install | verify | demo --json"]
    Install --> InstallDone["直接返回路径与状态<br/>不联网、不派发、不写账本"]

    Branch -- "开发 / 排障 / 续作 / 评审" --> P1["阶段 1 · 自适应策略、只读探索与精准 Spec<br/>strategy.py 选 6 种策略；explorer 定位坐标；implementation-spec 固化契约、writes 与 checks"]
    P1 --> Mode{"新运行还是续作?"}
    Mode -- "新运行" --> Init["run_state.py init / add（可选 --runtime-v3）<br/>写入私有 SQLite 或 $CONDUCTOR_STATE_DIR（锁预算、依赖、并发≤3、重试≤1、审查≤2 轮）；V3 设 schema_version=3、seq=1 并由 contracts.py 校验 writes/checks"]
    Mode -- "续作" --> Resume["run_state.py resume / next（V3）<br/>核对 host_id、--revision 与工作区；V3 只读 next 调 scheduler.py（状态未知严禁重派/合入/释放预留）"]

    Init --> P2
    Resume --> P2

    subgraph P2 ["阶段 2 · 动作调度、选型、上下文切片、预留与派发"]
        Next["可选 V3 · scheduler.py next 与 events.py / contracts.py<br/>按风险优先排序动作（reconcile_unknown → reverify → verify → resolve_block → propose_start → wait → report_failure/done）；单事务校验 --event-id 去重、--expected-seq 乐观锁与 writes 写路径冲突"] --> Caps["读取宿主可用模型与档位<br/>（不含凭证与会话内容）"]
        Caps --> Rec["scripts/recommend.py 选型<br/>双榜 6h 缓存 / --offline / --preset / --model"]
        Rec --> Jev["可选 · Jev 外部裁决<br/>默认关闭；仅显式授权后发脱敏标签"]
        Jev --> Gate{"推荐非空、无未知宿主/写冲突且<br/>有可执行费用上界?"}
        Gate -- "否" --> Stop["停止派发并说明缺口<br/>不静默降级、不忽略 seq 过期或写路径冲突、不用榜单估价担保"]
        Gate -- "是" --> Start["handoff.py build/read --task 提取切片（>5 文件软警告）<br/>run_state.py start --reserve --revision 原子预留（V3 必带 --event-id / --expected-seq 与冲突检查）"]
        Start --> Dispatch["宿主派发（禁广播整包；并行写必隔离 worktree）<br/>V2 授权后子模型可开内部子代理（depth≤1、≤3）；V3 首期禁用未接入账本的嵌套派发（不改 default.json）；bind --attempt --host-id + resources.json"]
    end

    P2 --> P3

    subgraph P3 ["阶段 3 · 事件驱动等待、幂等记账、证据验收与失效传播"]
        Wait["等待宿主 next / 完成通知<br/>（禁止定时巡检、sleep 或轮询）"] --> Term["终态记账：complete / fail / cancel<br/>V3 须带 --attempt / --event-id / --expected-seq 及 complete --artifact；run_events 幂等去重；未知费用保留预留待 settle --attempt"]
        Term --> Verify{"主控核验产物与测试<br/>completed ≠ 验收通过"}
        Verify -- "verify" --> Unblock["标记 verified（V3 校验重算 --artifact 与结构化 --evidence）<br/>释放下游依赖"]
        Verify -- "reject" --> Rej["标记 failed<br/>未超重试上限才可重 start"]
        Unblock -. "V3 invalidate RUN TASK" .-> Inv["contracts.affected 标下游 completed/verified → stale<br/>在途任务标 stale_input=true（完成转 stale，禁直接 verify）并同事务撤回已采样本"]
    end

    P3 --> P4

    subgraph P4 ["阶段 4 · 整合、交叉审查、防污染历史与只读审计"]
        Int["核实改动与工作区归属<br/>按授权整合，跑构建与测试"] --> Rev["handoff.py review（仅原始需求与契约）+ recommend.py --role review<br/>low 主控 / medium 1 人 / high 2 人跨家族 / critical 2 人+专项"]
        Rev --> RevGate{"发现 Blocker / Major?"}
        RevGate -- "是（未超 2 轮）" --> Rework["回阶段 2 / 3 修复复测<br/>（独立审查 round；V3 上游变更同步 invalidate 下游）"]
        RevGate -- "否或已达轮次上限" --> Hist["可选 · history.py collect<br/>默认关闭；V3 校验存储验收摘要、拒 stale 且失效时撤回；同类 ≥5 条才微调排序"]
        Hist --> Audit["worktree_audit.py audit<br/>全程只读，不自动删树或清分支"]
        Audit --> Summary["交付汇总<br/>验收结果、子任务入口、风险、实核算费用与未知项"]
    end

    Inv -. "reverify / start（未超重试上限）" .-> P2
    Rework -.-> P2
    Rej -.-> P2
```

### 单任务账本状态机（`run_state.py`）

账本存于仓库外私有路径 `~/.local/state/multi-model-conductor/ledger.sqlite3`（或通过 `$CONDUCTOR_STATE_DIR` 隔离），通过 SQLite 事务（`runs` + V3 `run_events`）防止并发撞车、重复通知重扣、超支和重复派发。

```mermaid
stateDiagram-v2
    [*] --> pending: init / add
    pending --> running: start（依赖已 verified、预留成功且无写冲突）
    running --> blocked: block（仍占并发槽位）
    blocked --> running: unblock
    running --> completed: complete（V3 须附 --artifact；不释放下游依赖）
    blocked --> completed: complete
    running --> stale: complete 且 stale_input=true（V3）
    blocked --> stale: complete 且 stale_input=true（V3）
    completed --> verified: verify（V3 须附重算 --artifact 与 --evidence；释放下游依赖）
    completed --> failed: reject
    completed --> stale: invalidate（V3）
    verified --> stale: invalidate（V3）
    running --> failed: fail
    blocked --> failed: fail
    failed --> running: start（未超重试上限）
    stale --> running: start / reverify（依赖已 verified 且未超重试上限，V3）
    pending --> cancelled: cancel
    running --> cancelled: cancel
    blocked --> cancelled: cancel
    failed --> cancelled: cancel
    stale --> cancelled: cancel（V3）
    verified --> [*]
    cancelled --> [*]
```

- 终态记录若缺少真实账单（省略 `--actual`），整笔预留保持冻结，账单到达后通过 `settle RUN TASK --attempt N --actual AMOUNT` 补结（支持历史被替代尝试）。
- 实付超过预留且配置了总预算上限时，账本会标记 `overrun` 并阻断后续新派发；Runtime V3 下重试/预算耗尽或死锁由 `next RUN` 显式返回 `report_failure`，且 `stale` 任务禁止跳过重跑直接 `verify`。

</details>

## 四项核心协同能力

- **智能探索**：新增只读 `explorer` 角色（[探索模板](templates/explorer.md)）与 `handoff.py locate`，定向定位符号、调用链与测试，`auto` 模式下默认优先经济型模型；已核实的代码地图可通过 `--map-ready` 复用，避免重复搜索。
- **精准 Spec**：按 [精准 Spec 模板](templates/implementation-spec.md) 固化原始需求、公共契约、锚点（路径/符号/行号/SHA-256）、读写范围、决策理由、非目标与验收命令；单任务必读文件建议锁定在 3–5 个核心文件内，超过 5 个时 `handoff.py read` 会输出软警告。
- **上下文复用**：通过 `handoff.py build` 在仓库外私有目录一次生成交接包，`read --task` 按任务提取最小切片并校验文件摘要与并行写入冲突；以 `--revision` 绑定到 `run_state.py start` 供中断恢复核对；`review` 仅输出原始需求与公共契约，不向审查者泄露规划私有结论。
- **自适应协同策略**：`scripts/strategy.py` 根据难度、风险、预计轮次、探索量、上下文重叠度、Spec 完整度与宿主隔离条件选择最小可行策略（≤5 轮沿用当前模型只调 `effort`，6–15 轮前置探索后优先 `explore_direct`，>15 轮或规划/执行存在明显价差时再做精准 Spec 跨模型接力），**策略（`strategy`）与模型选型（`mode`）完全解耦**。
- **子任务内部自主子代理**：默认开启（`subdelegation.enabled: true`，`max_depth: 1`，单任务最多 3 个）；主控显式授权后，子模型可在自身写入边界与预算内开启内部子代理并自主选型，自行核验整合后回传清单。

| 策略 | 适用场景 | 执行链路 |
| --- | --- | --- |
| `direct` | 已定位的简短修改或已有完整 Spec | 当前会话直接实施 |
| `explore_direct` | 范围模糊但改法明确 | 只读探索 → 当前会话实施 |
| `plan_execute` | 高风险、多模块或长任务 | 精准 Spec → 实施 |
| `explore_plan_execute` | 陌生项目且需先定契约 | 只读探索 → 精准 Spec → 实施 |
| `parallel_execute` | 多项独立可隔离任务（重叠 < 0.7） | 共享探索/规划 → 分片并行实施 → 整合 |
| `independent_review` | 只读代码审查或方案复核（`--intent review`） | 原始需求 + 实际变更 → 独立审查 |

### 先选策略，再做交接

下面的示例均在本地执行，不联网、不派发、不记账。仅在宿主支持独立工作区且任务互不依赖时指定 `--isolated`。

```sh
# 1. 自适应选择协同策略并输出依赖计划（加 --ledger 可直接喂给 run_state.py）
python3 scripts/strategy.py --difficulty 4 --risk high --turns 24 --exploration high \
  --work api:backend ui:frontend --isolated

# 2. 一次生成交接包，按任务提取切片，以及提取审查者公共视图
python3 scripts/handoff.py build --repo "$REPO" --input "$PRIVATE/spec.json" --output "$PRIVATE/pack.json" --parallel
python3 scripts/handoff.py read --repo "$CHECKOUT" --input "$PRIVATE/pack.json" --task api
python3 scripts/handoff.py review --input "$PRIVATE/pack.json"
```

详见 [六种策略与上下文复用](references/coordination.md) 和 [精准 Spec 示例](templates/implementation-spec.md)。

## 配置和使用

- [默认配置](config/default.json) 提供 auto 均衡、economy 省钱、quality 质量、fast 速度、custom 自定义五种模式。用 --config 加载用户指定的可信 JSON。原有模型组合见 [独立预设](presets/neon-astra.json)。
- [选型说明](references/routing.md) 介绍双榜百分位、能力门槛、档位和离线行为。首次动态查榜默认联网，--offline 只读缓存。缺少证据时可能不推荐任何模型。
- [任务示例](examples/README.md) 演示前后端拆分、恢复和审查。低风险由主控验收，常规任务单审，高风险双审，极高风险增加专项验证。缺员不能宣称完成对应审查。
- [运行账本](references/lifecycle.md) 在派发前按上界预留，失败、取消和重试都要记账。宿主无法保证单次上限时，不要承诺金额封顶。恢复时先核实宿主，禁止重复派发。
- 历史学习默认关闭。启用后只统计用户选择采集的运行，同版本、角色、难度和档位至少五条样本才会影响综合得分。可统计、导出或预览重置。恢复账本与历史样本分开管理。
- [工作区审计](references/audit.md) 始终只读。Jev 默认关闭。详见 [隐私说明](SECURITY.md)。

### 可选 Runtime V3 严格模式（默认关闭）

需要幂等事件去重、乐观锁、写路径冲突预检、产物与证据门控验收以及下游失效传播时，可在新建运行时传入 `--runtime-v3`（详见 [references/runtime-v3.md](references/runtime-v3.md)）：

- `run_state.py init RUN --runtime-v3 --plan ...` 将运行初始化为 `schema_version=3`、`seq=1`，并支持通过 `CONDUCTOR_STATE_DIR` 隔离独立状态目录；未传该参数的既有 V2 运行保持原路径，绝不静默升级。
- `run_state.py next RUN`（只读）调用 `scripts/scheduler.py` 按风险优先级建议下一步动作（`reconcile_unknown` → `reverify` → `verify` → `resolve_block` → `propose_start` → `wait` → `report_failure` / `done`）。
- 写命令须携带 `--event-id` 与 `--expected-seq`（由 `scripts/events.py` 与 `run_events` 保障单事务去重与乐观锁），尝试级命令须携带 `--attempt`，`complete` 须附跨 checkout `--artifact` 摘要，`verify` 须校验重算 `--artifact` 与结构化 `--evidence`（`scripts/contracts.py`），`invalidate RUN TASK` 会将受影响下游标为 `stale`（在途任务标 `stale_input` 并同事务撤回已采样本）。
- 首期在 V3 运行默认禁用未接入账本的嵌套派发（不修改 `config/default.json`）。新运行去掉 `--runtime-v3` 即可回退 V2（已在途的 V3 运行须使用配套 V3 CLI 收尾）。

项目代码采用 MIT。外部数据来自 [Arena](https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset) 和 [ModelDial](https://modeldial.com/leaderboard/coding)，使用条件由数据提供方规定。发行包不包含榜单快照、密钥、模型权重或用户数据。
