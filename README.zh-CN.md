# 多模型协同

[English](README.md) · [MIT 许可证](LICENSE) · [安全说明](SECURITY.md)

把一个需求拆成可独立验收的任务，按难度、价格和速度选择模型，再核验结果并安排独立审查。主 Agent 协调流程，宿主负责调用模型、权限、计费和取消。脚本只在本地推荐、记账及审计。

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

主 Agent 负责规划、协调、核验与交付；本地脚本仅负责选型、记账和只读审计；实际调用、隔离、计费与取消由宿主完成。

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

    Branch -- "开发 / 排障 / 续作 / 评审" --> P1["阶段 1 · 规划与五维难度评分<br/>定级 L0 / L1 / L2 / L3，锁定共享契约"]
    P1 --> Mode{"新运行还是续作?"}
    Mode -- "新运行" --> Init["run_state.py init / add<br/>写入私有 SQLite（锁预算、依赖、并发≤3、重试≤1、审查≤2 轮）"]
    Mode -- "续作" --> Resume["run_state.py resume<br/>核对 host_id 与工作区（状态未知严禁重派/合入/释放预留）"]

    Init --> P2
    Resume --> P2

    subgraph P2 ["阶段 2 · 选型、预算预留与宿主派发"]
        Caps["读取宿主可用模型与档位<br/>（不含凭证与会话内容）"] --> Rec["scripts/recommend.py 选型<br/>双榜 6h 缓存 / --offline / --preset / --model"]
        Rec --> Jev["可选 · Jev 外部裁决<br/>默认关闭；仅显式授权后发脱敏标签"]
        Jev --> Gate{"推荐非空且<br/>有可执行费用上界?"}
        Gate -- "否" --> Stop["停止派发并说明缺口<br/>不静默降级、不用榜单估价担保"]
        Gate -- "是" --> Start["run_state.py start --reserve<br/>原子预留预算，失败不得派发"]
        Start --> Dispatch["宿主派发（只读共享 / 并行写必隔离 worktree）<br/>run_state.py bind --host-id + 记录 resources.json"]
    end

    P2 --> P3

    subgraph P3 ["阶段 3 · 事件驱动等待与独立验收"]
        Wait["等待宿主 next / 完成通知<br/>（禁止定时巡检、sleep 或轮询）"] --> Term["终态记账：complete / fail / cancel<br/>有账单传 --actual；未知费用保留预留待 settle"]
        Term --> Verify{"主控核验产物与测试<br/>completed ≠ 验收通过"}
        Verify -- "verify" --> Unblock["标记 verified<br/>释放下游依赖"]
        Verify -- "reject" --> Rej["标记 failed<br/>未超重试上限才可重 start"]
    end

    P3 --> P4

    subgraph P4 ["阶段 4 · 整合、交叉审查与只读审计"]
        Int["核实改动与工作区归属<br/>按授权整合，跑构建与测试"] --> Rev["recommend.py --role review --author ...<br/>low 主控 / medium 1 人 / high 2 人跨家族 / critical 2 人+专项"]
        Rev --> RevGate{"发现 Blocker / Major?"}
        RevGate -- "是（未超 2 轮）" --> Rework["回阶段 2 / 3 修复复测<br/>（独立审查 round）"]
        RevGate -- "否或已达轮次上限" --> Hist["可选 · history.py collect<br/>默认关闭；同类 ≥5 条才微调排序"]
        Hist --> Audit["worktree_audit.py audit<br/>全程只读，不自动删树或清分支"]
        Audit --> Summary["交付汇总<br/>验收结果、子任务入口、风险、实核算费用与未知项"]
    end

    Rework -.-> P2
    Rej -.-> P2
```

### 单任务账本状态机（`run_state.py`）

账本存于仓库外私有路径 `~/.local/state/multi-model-conductor/ledger.sqlite3`，通过 SQLite 事务防止并发撞车、超支和重复派发。

```mermaid
stateDiagram-v2
    [*] --> pending: init / add
    pending --> running: start（依赖已 verified 且预留成功）
    running --> blocked: block（仍占并发槽位）
    blocked --> running: unblock
    running --> completed: complete（不释放下游依赖）
    blocked --> completed: complete
    completed --> verified: verify（释放下游依赖）
    completed --> failed: reject
    running --> failed: fail
    blocked --> failed: fail
    failed --> running: start（未超重试上限）
    pending --> cancelled: cancel
    running --> cancelled: cancel
    blocked --> cancelled: cancel
    failed --> cancelled: cancel
    verified --> [*]
    cancelled --> [*]
```

- 终态记录若缺少真实账单（省略 `--actual`），整笔预留保持冻结，账单到达后通过 `settle RUN TASK --attempt N --actual AMOUNT` 补结。
- 实付超过预留且配置了总预算上限时，账本会标记 `overrun` 并阻断后续新派发。

</details>

## 配置和使用

- [默认配置](config/default.json) 提供 auto 均衡、economy 省钱、quality 质量、fast 速度、custom 自定义五种模式。用 --config 加载用户指定的可信 JSON。原有模型组合见 [独立预设](presets/neon-astra.json)。
- [选型说明](references/routing.md) 介绍双榜百分位、能力门槛、档位和离线行为。首次动态查榜默认联网，--offline 只读缓存。缺少证据时可能不推荐任何模型。
- [任务示例](examples/README.md) 演示前后端拆分、恢复和审查。低风险由主控验收，常规任务单审，高风险双审，极高风险增加专项验证。缺员不能宣称完成对应审查。
- [运行账本](references/lifecycle.md) 在派发前按上界预留，失败、取消和重试都要记账。宿主无法保证单次上限时，不要承诺金额封顶。恢复时先核实宿主，禁止重复派发。
- 历史学习默认关闭。启用后只统计用户选择采集的运行，同版本、角色、难度和档位至少五条样本才会影响综合得分。可统计、导出或预览重置。恢复账本与历史样本分开管理。
- [工作区审计](references/audit.md) 始终只读。Jev 默认关闭。详见 [隐私说明](SECURITY.md)。

项目代码采用 MIT。外部数据来自 [Arena](https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset) 和 [ModelDial](https://modeldial.com/leaderboard/coding)，使用条件由数据提供方规定。发行包不包含榜单快照、密钥、模型权重或用户数据。
