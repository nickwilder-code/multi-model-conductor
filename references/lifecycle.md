# 运行账本与恢复

脚本只记录主控报告的事件，不会启动、查询或终止宿主任务。Python 3.9+ 标准库 SQLite 在本机串行处理每次记账，内部以 JSON 保存运行快照。使用同一系统用户和同一台主控机器。数据库在 ~/.local/state/multi-model-conductor/ledger.sqlite3，独立于项目和榜单缓存。禁止放入仓库或公开分享。

## 计划

选择唯一 run ID。仅输入不含业务信息的短标识、规范模型名（保留版本，去掉渠道前缀）、档位、角色、难度、审查轮次和依赖。示例见 ../examples/tasks.json。ID 仅用字母数字、点、下划线、短横线，不超过 128 字符。计划可经 --plan - 从 stdin 输入。

```bash
python3 scripts/run_state.py init demo-01 --config examples/offline.json --plan - < examples/tasks.json
python3 scripts/run_state.py start demo-01 design --reserve 0.50
python3 scripts/run_state.py bind demo-01 design --host-id demo-host-id
python3 scripts/run_state.py complete demo-01 design --actual 0.25
python3 scripts/run_state.py verify demo-01 design
python3 scripts/run_state.py resume demo-01 --output compact
```

这是模拟事件，实际调用必须由真实派发、宿主终态、账单和验收证据驱动。完成后 api 和 ui 就绪，余额 1.75 美元。重复 init 不覆盖旧记录。add 使用与 init 相同的计划格式追加新任务。既有运行的预算在 init 固定，不可靠切换配置增加。默认最多并行 3 项、累计派发 10 次（包括重试）、每任务重试 1 次、审查 2 轮。每轮审查各用独立任务 ID 和实际 round，超限仍有问题时明确报告。

## 派发与结算

- ready 仅表示依赖和重试条件满足。每次派发前执行 start，命令失败不得派发。成功才向宿主提交，然后 bind 不含密钥的宿主任务标识。中途崩溃未绑定也视作状态未知，不重派。
- 预算以美元计，最多六位小数。严格限额时只接受宿主可强制执行的单次费用上界作为 --reserve；无可靠上界不派发。0 仅用于确认免费。榜单成本、订阅额度和未知账单不可充当上界。所有计费步骤都要纳入；若主控或其他服务费用不受控，不承诺全流程封顶。
- block 保持占位，unblock 恢复原任务。宿主终态确认后用 complete、fail、cancel 加 --actual 金额；取消本身仍在宿主完成。未知金额省略参数，保留整笔预留。后续凭账单执行 settle RUN TASK --attempt 1 --actual 0.25。超过预留时记录实际金额，严格模式暂停新派发。
- complete 后主控核对产物、测试与版本，verify 才释放依赖；reject 记录验收失败。仅已明确失败且未超限的任务可重新 start。已验收任务不重复派发。变更模型时建新任务并重新核对依赖。

## 断点续作

运行 resume RUN --output verbose，按 reconcile 中的任务 ID 查 tasks[id].attempts 最后一次的 host_id，另向宿主和审计记录核对项目、提交、工作区和实际费用。按宿主允许的事件机制等待；状态未知时不得重派、合入、释放预留或清理。awaiting_verification 只需核验。verbose 的 attempts 内部金额单位为百万分之一美元，汇总字段以 USD 为单位。normal 给最新绑定，compact 仅给状态与统计。

## 历史学习

默认不采集、不参与排序。用户明确启用后，把 {"history":{"enabled":true}} 放进可信私有配置。执行 history.py collect RUN --config FILE，再给 recommend.py 同一 --config。仅采集已验收或重试耗尽的失败任务，未知模型跳过；同一运行任务去重。先核对账单再采集，后续结算不会重写已有样本。report 显示分组通过率、一次通过率、平均重试、用时和已知费用；export 输出去掉运行与任务 ID 的样本，模型名仍可见。reset --dry-run 预览，用户明确要求后才用 reset --apply；重置统计不清除恢复账本。

模型版本、角色、难度和档位完全匹配才参与动态排序。0–4 条不影响推荐，5–19 条占 10%，20–49 条占 25%，50 条起占 40%。本地得分为通过率 × 70 + 一次通过率 × 30。仅调整过门槛候选的综合分。指定模型与预设不受影响，经济和快速模式保留第一排序指标。样本由主控验收产生，不能替代真实基准。

审查任务在 verify 或 reject 时可以附 --findings 4 --confirmed 3 --major 1，依次是已裁决发现总数、证实数量和其中重大问题数。report 汇总确认比例，未裁决项不要填入。该指标不等于漏报率。critical 始终要求两名不同审查者和专项验证，不能通过 single 或人数上限降低最低要求。

## 可选严格模式（Runtime V3，默认关闭）

新建运行附带 `--runtime-v3` 时开启 V3 严格账本（写入 `schema_version=3`、`seq=1`），完整协议见 [runtime-v3.md](runtime-v3.md)。未带该标志及所有既有 V2 运行均沿用 V2 路径，禁止静默升级在途任务。

- **计划扩展**：每项任务必填 `id`、`role`、`depends_on`、`writes`（仓库相对 POSIX 路径，目录以 `/` 结尾，只读任务为 `[]`）与 `checks`（非空唯一验收标识）；保留 `difficulty`、`round`、`model`、`effort`。`start` 在事务内禁止并发写路径冲突，串行依赖允许复用同一路径。
- **幂等与顺序保护**：除 `init` 外所有写命令必带 `--event-id` 和 `--expected-seq`，作用于现有尝试的写命令另带 `--attempt`（1-based）；`settle` 允许对早期尝试补录未知费用。账本在单个 `BEGIN IMMEDIATE` 事务内先查重（`run_events`）再核对 `seq` 与 `attempt`，同 ID 同负载返回 `duplicate: true` 且不重复扣费或派发，同 ID 异负载或过期 `seq` 一律回滚拒绝。
- **证据门控验收**：`complete` 必带 `--artifact`（交付清单或只读报告的 64 位小写 SHA-256，与 `start --revision` 输入切片摘要区分）；`verify` 必带验收前在成果 checkout 重算的 `--artifact` 和 `--evidence`（支持 JSON、文件路径或 `-`），校验任务 ID、尝试号、已登记与重算摘要一致及全部 `checks` 均为 `pass` 且含非空 `ref`。只保存摘要与引用，不执行证据内命令。
- **只读决策与失效传播**：`next RUN` 只读调用 `scheduler.propose` 按风险优先输出 `reconcile_unknown`、`reverify`、`verify`、`resolve_block`、`propose_start`、`wait`、`report_failure`、`done`；`invalidate RUN TASK` 将受影响链中 `completed`/`verified` 标为 `stale`（禁止直接 `verify`）、将在途 `running`/`blocked` 标 `stale_input=true` 并保留 `host_id` 与预留（`complete` 到达后直接转 `stale`，`fail`/`cancel` 保持终态且均禁止直接验收），并在同一事务中撤回受影响任务已采集的历史样本。`stale` 受限重跑仍受依赖与原重试次数约束，`history.py collect` 不会把失效成果计为成功。
- **嵌套派发、状态隔离与回退**：首期 V3 默认禁用未接入账本的嵌套派发（持久化 `subdelegation_authorized=false` 与 `subdelegation_reason`，不修改 `config/default.json`）。试运行可通过设置环境变量 `CONDUCTOR_STATE_DIR` 或独立 `HOME` 隔离 V3 账本文件，避免旧版进程并发改写。新运行去掉 `--runtime-v3` 即回退 V2；已开启 V3 的运行须继续用 V3 CLI 核对与收尾，勿用旧版 CLI 改写 V3 账本。
