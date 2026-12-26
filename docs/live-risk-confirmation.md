> 历史文档 · 2026-12-26 已下线 ETF 交易台。本页的盘前计划、盘中监控、复盘、成交登记、模型规则和旧存储说明已停用。现行功能见[模块结构](module-structure.md)。

# 模型风险提示与盘中确认

策略 `model-risk-confirmation-v1`，规则标识 `wm-v7-risk-confirmation`。

## 许可层次

模型 confidence 为未校准风险提示，不视为胜率，不单独决定全天观望。
模型明确选择 observe 或零份额、行情/周线证据不足、缺少新闻证据、无候选额度、
触及组合损失上限仍禁止新增入场。原佣金、底仓比例、现金预算、压力损失预算、1.2收益风险比、
周线方向、每日一轮、入场时间和跳空失效规则全部保留；新量价结构仍为shadow。

程序从已计算背景构建 `entry_risk_policy.tags`，并保留原模型risks文本：

| 标签 | 执行方式 |
| --- | --- |
| model_uncertainty | 置信度仅作提示，不独立拦截 |
| timeframe_divergence | 周线/日线分歧须等待周线许可方向、标的量价、闭合形态及主参照否决检查 |
| reference_linkage | 使用该标的独立参照的共同闭合窗口、联动评分和主参照检查 |
| execution_edge | 实时报价新鲜、观察价位及买卖盘口扣佣金滑点后的收益风险比 |
| premium_uncertainty | 缺乏独立IOPV时保持未解决提示，不因上涨认为风险消失，不虚构验证 |
| sample_and_proxy_limits | 小样本与代理相关性仍未验证，不从行情或标签推导额外仓位 |

## 盘中记录与通知

`modules/etf_workspace/entry_risk_policy.py`在原信号引擎完成计算后逐方向核验：
ETF报价、参照共同闭合窗口、生效时间、计划许可、入场时段、未完成T仓、每日轮次、
联动、价位、闭合形态、主参照否决、标的量价、周线、方向、实际费用门槛。
只有技术条件全部通过才保留入场候选；在多标的runner完成实时持仓、现金、净值及方向核验后，
才将 `entry_ready` 标为true。通知入口再次检查最终确认，直接运行单标的CLI不能绕过组合确认。
止损、结构失效及时间退出不受新增入场确认拦截。

每轮 `report.risk_confirmation` 随原evaluation保存SQLite，经存储层操作，不新增散落SQL。
含版本、判断时刻、逐方向checks、failed_checks、technical_ready、portfolio_status、entry_ready和风险标签状态。
已接受通知同时保存风险版本及实际通过的检查；未发送候选不记为成交。
页面展示计划风险标签和实时等待项；历史摘要接口保留此字段。
收盘每标的 `risk_confirmation_summary` 按检查项统计轮询样本，不将其当交易次数或胜率。

## 当日计划向前升级

```sh
runuser -u ai-invest-monitor -- /usr/bin/python3.11 \
  /opt/ai-invest-intraday/current/modules/etf_workspace/daily_plan_generator.py \
  --runtime /var/lib/ai-invest-intraday \
  --config /opt/ai-invest-intraday/current/modules/etf_workspace/config/intraday_513310.json \
  --date 2026-11-13 --upgrade-confidence-policy --preview
# 验证后去掉 --preview 提交版本升级
```

这是已授权的策略变更，不是09:10以后重新请求模型生成计划。使用原始冻结研究与模型回复，
要求账户指纹不变、没有未完成T仓、每个候选cap复算一致，组合预算继续通过。
只允许变化入场许可、恢复原模型在候选上限内选择的份额、允许方向、风险策略版本及生效时间。
价位、止损、目标、佣金、硬门槛及周线背景必须与旧配置完全一致，否则拒绝。
每项计划revision递增，previous_versions保存旧配置/分析，policy_effective_at明确生效时刻；
原始confidence保持low，不伪造为medium；旧行情和判断不改写，不补发升级前的信号。
账户变化、存在T仓、过了当日14:20、缺原始输入或部分计划失配均拒绝升级。
同版本重复提交无操作。

数据库审计：`research/policy-upgrades/<日期>-model-risk-confirmation-v1.json`，
计划索引、当日报告与审计通过存储层同一事务写入。
新一日08:55自动生成的计划直接使用本策略。

## 检查

`test_entry_risk_policy`验证低置信度下真实W/M仍可满足条件、缺失/过期行情/不合格费用/
量价/周线/生效时间仍拦截、没有组合确认不能通知、退出不受影响、冻结输入升级与审计、
账户变化及未完成仓位拒绝升级。原完整回归和页面检查仍需通过。
