# 三个可重复的示例

在技能根目录运行。以下仅演示本地行为，不调用模型。

## 后端选型

```sh
python3 scripts/recommend.py --offline --role backend --difficulty 4 --models demo:example
```

未收录的模型出现在 excluded 中。若无缓存，warnings 说明缺失的数据源。只有用户明确指定时才用 --model example 选择宿主已声明的模型。

## 全栈开发和断点续作

使用 [计划](tasks.json) 和 [离线预算](offline.json)。将 demo-01 替换为未使用的 ID。以下金额为模拟值。

```sh
python3 scripts/run_state.py init demo-01 --config examples/offline.json --plan - < examples/tasks.json
python3 scripts/run_state.py start demo-01 design --reserve 0.50
python3 scripts/run_state.py resume demo-01
python3 scripts/run_state.py complete demo-01 design --actual 0.25
python3 scripts/run_state.py verify demo-01 design
python3 scripts/run_state.py resume demo-01 --output compact
```

第一次恢复时 design 在 reconcile 中，不能重派。第二次恢复时 api、ui 均可开始，余额为 1.75 美元。两项都验收后才允许审查。

## 独立交叉审查

```sh
python3 scripts/recommend.py --offline --role review --risk high --preset neon-astra \
  --caps-json '[{"model":"gemini-4-neon","efforts":["high"]},{"model":"gpt-6.3-astra","efforts":["xhigh"]}]'
```

检查 panel 中两个不同模型及 review.missing 为 0。这里只验证推荐；真正审查还需宿主派发、独立返回和主控核验。
