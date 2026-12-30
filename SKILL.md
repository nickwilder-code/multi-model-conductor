---
name: multi-model-conductor
description: Use for 多模型协同、跨模型开发、智能探索、精准 Spec 交接、上下文复用、自适应协同策略、按任务难度与预算选模型、双榜动态选型、独立交叉审查或恢复多模型任务. Use when asked to route work across models, coordinate parallel coding agents, resume a multi-model run, or arrange cross-model review. For installation and offline trials, follow INSTALL.md without dispatching workers.
---

# 多模型协同

仅请求安装、识别检查或试用时，先读 [安装指南](INSTALL.md)，跳过下方开发工作流。只读试用运行 python3 install.py demo --json，不联网、不派发、不写运行账本。

主 Agent 负责理解需求、拆解、核实和交付。脚本负责推荐、记账和只读审计，派发与取消由宿主执行。使用本文件所在目录解析脚本路径，以下命令在该目录运行。先遵守宿主与项目规则。T3 Code 环境先读 [适配说明](references/t3code-adapter.md)。

## 1. 规划

从当前会话提取目标、已否决方案、禁改范围、用户指定模型、成本和验收条件。区分开发、排障、续作和只读评审。检查现有分支、工作区与未提交修改，续作先核对已交付成果。只有无法推断且影响结果的业务选择才问用户。小任务可直接完成，尊重用户明确要求的协同规模。

按依赖拆成可独立验收的任务。每项明确角色、输入契约、允许修改的文件、禁改范围、测试命令与输出。按范围、逻辑复杂度、不确定性、风险、验证难度各评 1–5 分，取均值四舍五入到半档。风险或不确定性为 5 时至少 4。审查难度至少为 3，且不低于被审任务难度减 1。简要说明目标、假设、任务依赖与难度。

按规模选 L0（直接完成）、L1（单执行者）、L2（并行模块与独立审查）、L3（高风险设计评审、实现、双审和专项验证）。并行前先锁定共享契约。进入协同后按 [运行账本与恢复](references/lifecycle.md) 建立唯一运行、任务依赖和预算；需严格幂等事件、证据门控验收和失效传播时，可在新运行启用可选严格模式 `init --runtime-v3`（详见 [Runtime V3 协议](references/runtime-v3.md)，默认关闭，不静默升级既有 V2 运行）。续作先 resume 核对宿主和版本，状态未知时严禁重派、合入或释放预留。

### 自适应策略

先判断是否值得交接。≤5 轮短任务处于缓存失效惩罚区，优先沿用当前模型并只调整可用思考档位；6–15 轮且已前置探索、无需并行时优先 `explore_direct` 一穿到底；>15 轮或规划与执行模型存在明显能力/价差时再做精准 Spec 跨模型接力（无明显价差且非并行隔离写任务时不强行交接）。纯评审禁止写入。多阶段或不确定任务先读 [协同指南](references/coordination.md)，用 scripts/strategy.py 根据难度、风险、预计轮次、探索量、上下文重叠、已有 Spec 和宿主隔离条件选策略。strategy 管分工，mode 管选型。只读评审使用 --intent review。先核对用户要求和依赖；不给不能隔离的写入任务声明 --isolated。

- 需要探索时按 [只读探索模板](templates/explorer.md) 用 explorer 角色定位定义、调用链、契约和测试，回传锚点与证据，丢弃检索噪声。已核实的代码地图用 --map-ready 跳过重复搜索。
- 规划者按 [精准 Spec](templates/implementation-spec.md) 固定需求、契约和不变量，明确各任务必读坐标、写入范围、非目标、验收命令和未决项。已核实可用的 Spec 可直接复用；高风险保留方案审核。
- 多人复用时用 scripts/handoff.py build 生成临时包；并行写入加 --parallel。执行前在目标 checkout 用 read --task 提取本人切片，禁止广播整包。以 --revision 记录到 start，恢复时复核；失配先查证和更新，不重复派发。无共享目录时内联切片。review 只输出公共验收依据，另附真实变更让审查者独立判断。

## 2. 选型和派发

获取宿主可派发模型与实际档位。仅传递必要的模型元数据，可从 stdin 读取。不要把凭证、会话内容写入能力文件。先满足宿主限制、用户指定、预算与数据边界。脚本不会核算真实账单，不能证明满足严格金额限制时暂停涉及费用的派发。

```bash
python3 scripts/recommend.py --caps-file "$CAPS" --role implementation \
  --difficulty 4.5 --mode auto --goal-weights '{"backend":0.6,"maintainability":0.4}'
```

| 需求 | 参数 |
| --- | --- |
| 默认均衡 | `--mode auto` |
| 低费用、质量优先、速度优先 | `--mode economy`、`quality`、`fast` |
| 主动选择预设 | `--mode custom --preset neon-astra` 或可信 JSON 路径 |
| 指定模型 | `--model`，必要时附 `--provider` 和 `--effort`，均用宿主标识 |
| 禁止远程查榜 | `--offline`，全流程禁用外部裁决 |

详见 [选型说明](references/routing.md)。按子任务执行。读取 recommended、alternatives、excluded、warnings 和 sources。无推荐时说明具体缺口，不自动放宽门槛、猜测档位或更换用户指定的模型。只有预设明确允许且宿主和用户都允许时可使用 auto 回退。若宿主不支持替换，忽略回退结果。effort 为 null 时省略档位；benchmark_effort 只作评测说明。派发前再次核对供应商、模型和档位。

Jev 默认关闭。存在密钥不表示授权。仅当用户明确启用可信配置中的 allow_external_decision_api 且允许本次外发时，才可向 TypeSafe 发送已脱敏的抽象任务标签和候选别名。禁止发送源码、diff、原始问题、路径、凭据和业务数据。不能脱敏就跳过。失败、低置信度或候选越界均由主 Agent 接管，Jev 无权覆盖选型约束。

选型后把本次任务的规范模型名、角色、难度和档位登记到 init 或 add。按 [执行模板](templates/worker.md) 交代任务。每个子任务含审查与返工都先 start 原子预留，通过才派发，随后 bind。严格限额无宿主可执行上界时停下。不得按榜单估价担保。两项并发也必须分别预留。收到终态才结算，未知费用保留预留。complete 之后独立验收，再 verify 或 reject。

只读任务可共享工作区。并行写入必须由宿主隔离，无法隔离时串行。明确传递上下文、接口、边界、验收条件，要求不确定时提问或标记待确认。创建时记录本次资源归属，参见 [审计说明](references/audit.md)。不接管原有工作区。

若配置允许内部子代理（`subdelegation.enabled`，默认开启，深度 `max_depth=1`，单任务上限 `max_subagents_per_task=3`）且宿主支持，主控应在派发说明中显式授权：子模型可在**已分配的写入边界与预算内**开启内部子代理，并按子任务角色与难度调用 `scripts/recommend.py` 或宿主可用模型自主选型（继承 `--mode`、`--offline`、隐私及用户指定模型约束）。孙级代理禁止继续嵌套；子模型须自行核验整合内部子代理结果并在回传中列明所用模型与结果。**Runtime V3 首期例外**：使用 `--runtime-v3` 的运行默认禁用未接入账本的嵌套派发（不修改 `config/default.json` 默认值），主控不得发授权并须报告无法落实共享额度。

## 3. 进度与问答

按 [看板模板](templates/dashboard.md) 及配置 output 汇报，默认 normal 只更新变化项。展示任务、角色、供应商与模型可读名、档位、选择理由、隔离方式、状态及宿主入口。遵循宿主返回的下一步与事件通知，禁止定时巡检和轮询。技术问题先查契约和代码证据，主 Agent 能解答就同步给受影响任务。业务歧义列明选项和影响，等待用户决定后再推进相关任务。

## 4. 整合、交叉审查与复盘

核实各子任务的真实改动，只整合本次任务成果。先确认工作区归属与目标分支，按项目授权采用合并、摘取提交或补丁，运行构建和相关测试。审计异常立即停止相关整合，保留现场。

按 [审查模板](templates/reviewer.md) 审查。recommend.py --role review 配合 --risk low（文案等低风险由主控验收）、medium（常规功能一人）、high（权限、跨模块等两人）、critical（资金、数据迁移两人加专项验证），用 --author 标明作者模型。可配置 single 或 dual。读取 review.required、missing 和 panel。两人审查时只读并行盲审同一版本。高风险缺员、专项验证未完成或重大缺陷未解决时，不宣称验收通过。优先使用 review 阶段的 panel，否则从推荐和备选中按模型去重，优先跨家族并避开作者。供应商别名、不同档位不能算两个模型。资源不足时披露缺口，主 Agent 补充核验，不宣称双审完成。审查者独立检查需求、并发、数据一致性、权限、复杂度和测试，每项附路径行号、触发条件、等级与建议。主 Agent 逐项实证核对共识和分歧。确认的 Blocker 与 Major 必须修复复测或明确报告未解决，记录误报依据。重大业务分歧交用户决定。

审查轮次达到上限时停止重复派发并报告未解决项。按 [交付模板](templates/summary.md) 汇总。仅用户主动启用 history 时采集去标识统计，少于五条同类记录不得改变路由。

最后执行只读审计。禁止自动删除、强制移除、清理分支或绕过预览。交付时列明验收结果、子任务入口、审查与仲裁、遗留工作区、风险、实际可核算费用和未知项。榜单参考费用不能作为本次账单或节省金额。
