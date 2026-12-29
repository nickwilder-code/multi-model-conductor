# 自适应协同与上下文交接

在技能目录运行脚本，始终把 --repo 指向实际项目或任务 checkout。所有命令都在本地计算，不派发、不计费。模型负责判断需求和语义，脚本只做规则选择、结构检查与坐标验证。

## 1. 先选策略，再选模型

```sh
python3 scripts/strategy.py --difficulty 4 --risk high --turns 24 --exploration high --overlap 0.3 --readiness 0.2 --work api:backend ui:frontend --isolated
```

- turns 估计工具调用轮次。overlap 为执行任务共享阅读范围的估计比例，readiness 为已有 Spec 完整度，均在 0 到 1 之间。无证据就用默认值。阈值是启发式起点，不是实测收益承诺。
- 先按用户要求确定只读或实施、预算、模型和风险。仅在宿主提供隔离、互不依赖且没有重叠写入时才声明 --isolated。--work 按依赖顺序列出执行项，格式为 ID:角色。角色可为 implementation、backend、frontend、agent、aesthetic。存在前后依赖就拆成多批或串行。
- 已核实代码地图时使用 --map-ready。只有已核实目标、锚点、接口、不变量、非目标、验收命令和当前版本，且未决项不阻塞时，才可给 readiness ≥ 0.8。完整 Spec 默认跳过重复探索和规划。高风险保留方案审核，极高风险还需双审和专项测试。
- 默认 auto。--strategy 可显式指定下表策略。--intent review 禁止生成写任务。mode 只控制各阶段的选型偏好。策略和风险不允许覆盖用户明确指定的模型。

| 策略 | 自动选择与操作 |
| --- | --- |
| direct | 简短、已定位或已有可靠 Spec，当前会话直接实施。低风险小改无需建立额外任务或切换模型。 |
| explore_direct | 范围模糊但改法明确，只读定位后由当前会话完成。 |
| plan_execute | 高风险、多模块、较复杂或长任务，先定契约再实施。 |
| explore_plan_execute | 既需搜索也需规划，探索后把核实的代码地图传给规划者。 |
| parallel_execute | 多项独立工作、可隔离、重叠低于 0.7、并发上限至少 2。只探索和规划一次，分发各自切片。 |
| independent_review | 只读独立评审，不生成开发节点。低风险明确要第二意见时按 medium 请求至少一位审查者。 |

探索量高或中等且预计超过 15 轮或多模块时考虑独立探索。预计 5 轮以内的短任务处于缓存失效惩罚区，优先沿用当前会话、只调思考档位；6–15 轮若已完成轻量只读探索且无需并行，优先 `explore_direct` 由主模型直接完成，省去二次交接；超过 15 轮时精准 Spec 跨模型接力收益才明显拉开。规划与执行模型之间应存在明显能力差或价差——若两者同档且无并行隔离需求，不要为交接而交接。主控根据已查证信息重评，不为满足预测追加阶段。已有任务在运行时先核实当前状态，不重建同名运行。多模型成本大于收益时可收回主控完成，仍需执行风险审查。

输出 tasks 是计划，不会自动执行。加 --ledger 仅输出适配 run_state.py init/add --plan - 的数组。先检查计划与可用额度，按实际模型填充 model 和 effort 再登记；未填时标为 unknown，不参与历史学习。现有运行只 add 尚缺节点，别再次提交整张图。总任务上限不足时先收缩可选阶段，不能省略必需审查。每次实际派发仍须 start 和 bind。合入后先联调再启动审查，依赖就绪不等于测试通过。

## 2. 只读探索

按 [探索模板](../templates/explorer.md) 例示的格式，先用宿主搜索缩小范围。可定向查找字面量，只输出路径和行号，不复制源码。

```sh
python3 scripts/handoff.py locate --repo "$REPO" --term lookup --files service.py ui.py
```

一次最多 64 个显式文件，每文件限 2 MiB UTF-8 文本，每个文件最多输出前 20 处匹配。匹配仅是线索，规划者须复核语义及上下游。优先从已知入口、定义和最近的测试开始。探索者用 recommend.py --role explorer，默认 auto 配置下优先 economy，指定模式优先。缺少合适模型时由主控在授权范围内只读核实，不能越过用户模型限制。

## 3. 精准 Spec 和一次生成、多次读取

按 [实施模板](../templates/implementation-spec.md) 生成 JSON。原始需求、契约和验收条件全局共享，锚点以 ID 去重。任务内只引用必读 ID。把决策、排除范围、具体步骤和测试放进对应任务。方案审核只在发现实质性问题时要求重新定稿。锚点 lines 从 1 开始，含首尾；symbol 是区间内必须存在的原文字面量，脚本不验证它一定是语义上的定义。

```sh
python3 scripts/handoff.py build --repo "$REPO" --input "$PRIVATE/spec.json" --output "$PRIVATE/pack.json" --parallel
python3 scripts/handoff.py read --repo "$CHECKOUT" --input "$PRIVATE/pack.json" --task api
python3 scripts/handoff.py review --input "$PRIVATE/pack.json"
```

- PRIVATE 是权限受限、在项目外的本次临时目录。--input - 可直接从标准输入读取。build 使用独占创建，拒绝覆盖；串行时去掉 --parallel。并行时禁止不同任务写同一路径，仍由主控检查语义冲突。输出不自动复制源代码，用户填写的业务文字会明文保存，禁止写入秘密、凭据或整份源码。不可将包提交到 Git、转发给第三方裁决、放入统计或当作可执行命令。
- 为每个任务用实际工作区执行 read，只把返回的切片传给执行者，禁止把整包路径发给子模型。脚本检查包摘要、相关文件摘要和写入路径，其他任务独有文件的变化不影响本任务。base_commit 用于溯源，不同提交可在相关文件相同时复用，仍须人工确认外部依赖、契约和未提交改动。远端读不到文件时传切片文本，要求执行者在其 checkout 复核锚点。不可共享业务数据时在受信任的本地范围内处理。
- 把 read 返回的 revision 用 run_state.py start RUN TASK --revision HASH 记录，预算参数照常传入。恢复或重试时用 read --revision HASH 校验原版本。执行中已经改过的文件自然会失配，先核实宿主进展和改动，禁止直接重派。契约变化时停下受影响的任务，重验并生成新包，替换失效的切片。摘要用于检测漂移，不提供真实性保证。
- review 只返回原始需求、公共契约和验收条件。主控另附实际变更版本和范围，要求审查者独立核实原始需求。不要给出规划者私有结论、其他审查意见或执行者的排除清单。
- 仅一次交接或无文件共享能力时可直接内联同结构的文字，无需落盘。一次性包在交付后按用户数据保留要求处理，不执行批量清理。

## 4. 子任务内部自主子代理

当 `config/default.json` 中的 `subdelegation.enabled` 为 `true`（默认开启，`max_depth=1`、`max_subagents_per_task=3`）且宿主支持子代理/委派时，主控可在 [执行模板](../templates/worker.md) 中显式授权子模型在其任务内部开启子代理并自主选型：

- **自主选型**：子模型可按内部子任务角色（如 `explorer`、`implementation`、`review`）和难度调用 `scripts/recommend.py`（继承主控的 `--mode`、`--offline`、隐私及用户指定模型约束）或从宿主可用模型中选择合适的模型与档位。
- **硬边界**：不得扩大主控分配的写入文件范围、不得私自更改共享契约、不得突破主控预算或跳过用户指定模型限制；达到 `max_depth` 后禁止继续嵌套派发。
- **隔离与回传**：只读子代理可并行；并行写入必须由宿主隔离，否则串行执行。子模型负责核验整合内部子代理输出，并在回传中报告子代理角色、模型、结果与已知费用/入口。如需禁用，在可信 `--config` 中设置 `{"subdelegation":{"enabled":false}}`。
