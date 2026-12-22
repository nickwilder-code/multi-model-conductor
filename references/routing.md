# 推荐入口与配置

Python 3.9+，运行只需标准库。以 Skill 目录为工作目录。以下示例只读本地缓存，不派发任务。

```bash
python3 scripts/recommend.py --offline --role backend --difficulty 4 \
  --caps-json '[{"provider":"demo","model":"sample","efforts":["low","high"]}]'
python3 scripts/recommend.py --offline --preset neon-astra --role implementation \
  --caps-json '[{"model":"gpt-6.2-sol","efforts":["medium"]}]'
python3 -B -m unittest discover -s tests
```

输入可用 --caps-file、--caps-json、--models 或 stdin。接受 providers 数组的宿主对象、models 对象、简写数组。--models 是逗号分隔的 provider:model 列表，不含档位。默认 JSON，可选 --format md。单榜脚本保留 top、match 命令；V2 的 match 改用统一输出结构，不兼容旧版 JSON 字段。

配置顺序为 config/default.json、用户主动提供的可信 --config 文件、命令行选项。禁止自动加载仓库里的配置。禁止远程查榜的配置不能由 --refresh 绕过。缓存独立存放在 ~/.cache/multi-model-conductor-v2，默认六小时，离线模式只读。远程查榜仅访问固定公开榜单，不携带任务或模型列表。Jev 的开关独立，默认关闭，显式启用时使用相同 --config；用户禁止联网时不得调用。

自定义配置示例：

```json
{"mode":"custom","preset":"neon-astra","privacy":{"allow_remote_benchmarks":false}}
```

预设示例见 ../presets/neon-astra.json。阶段可填单个对象或数组，按 difficulty_min（含）与 difficulty_max_exclusive（不含）过滤。所有命中项须同时可用。只有 fallback 明确为 auto 才请求动态回退。--model 精确指定时从不回退。指定和预设按宿主校验，跳过查榜，得分为空。建议模型存在多个渠道时指定 provider。

| 参数 | 规则 |
| --- | --- |
| --role | analysis、architecture、plan_review、plan_finalization、implementation、backend、frontend、aesthetic、review、agent |
| --difficulty | 1–5，默认 3，非整数线性插值 |
| --goal-weights | 正能力权重归一化。backend、knowledge（别名 reasoning）、frontend、aesthetic、maintainability、agent。cost、speed 为 auto 模式总占比 |
| --cost-weight | 0–0.8，覆盖 cost。成本与速度合计不得超过 1 |
| --mode auto | 难度 1 至 5 成本占比 50/35/20/8/0%，速度 15/15/10/5/0%，余额为能力 |
| quality | 只看能力 |
| economy | 优先 ModelDial 已知最低参考费用，再考虑 Arena 单任务费用。两种口径不可直接相加 |
| fast | 优先 ModelDial 已知最短耗时 |
| custom | 使用 --preset 名称或 JSON 路径 |

动态选型按模型和档位匹配。宿主声明档位时只接受有直接数据的交集，未声明时不传档位，以默认档或最保守可验证档作参考。各有数据来源须通过本榜门槛，ModelDial 为 30/40/50/58/65，Arena 为 40/50/60/70/80。各能力分转换为榜内百分位后按配置 arena_share 融合。部分维度由 Arena 分榜代理估计，单榜或缺失维度仅使用可用数据重新归一化。coverage 是有数据的能力权重比例。confidence 是启发式证据指标，双榜 1，单榜 0.85，未指定档位且借用档位评测乘 0.6，过期缓存再按年龄衰减。不是统计概率。未知费用、时间保留 null，缺失指标不参与加权；高风险任务检查覆盖率与数据新鲜度。无可用候选时 recommended 为 null，禁止静默降级。
