> 历史文档 · 2026-12-26 已下线 ETF 交易台。本页的盘前计划、盘中监控、复盘、成交登记、模型规则和旧存储说明已停用。现行功能见[模块结构](module-structure.md)。

# 计划执行说明修复

版本：`execution-explanation-v1`。不改变原资金、风险、佣金、收益风险比、底仓比例。模型置信度后续改为提示，见[盘中确认策略](live-risk-confirmation.md)。

## 候选计算与解释

`daily_plan_generator.cap_quantity`仍按原顺序从不超过底仓25%、最多1000份的100倍数份额递减。
每次计算保留现金需求、压力损失、扣费和滑点后的目标净收益、收益风险比，以及四项是否通过。
`risk.diagnostics`字段：

| 字段 | 含义 |
| --- | --- |
| version | 计算说明版本 |
| status | approved或rejected |
| limits | 原现金、压力损失预算与1.2最低收益风险比 |
| evaluated_lots | 实际测试的份额、指标、逐项checks和拒绝代码 |
| rejection_codes | 全部拒绝时最小可测份额的失败条件；更大份额结果分别留档 |

拒绝代码：`base_lot`、`cash`、`risk`、`net_reward`、`reward_risk`。
未获批准候选原汇总预留仍为0，但不再用这些0解释真实风险或归因；原计算值在逐份额记录中可查。
模型输入包含程序证据，明确不能从cap=0推断缺少现金。
选中cap=0的候选，其对外执行理由由程序生成，原模型理由保存为`original_model_rationale`，原始模型回复也继续独立保存。

## 最终摘要

公开`summary`由最终计划config生成，逐标的列出是否允许新增入场、份额或明确拦截原因。
模型原摘要保存为`model_summary`，不再冒充最终执行许可。
每个计划的`analysis.execution_status`同步记录最终许可、份额、允许方向和拦截证据。
已有旧T仓导致禁止新入场时，也以发布完成后的最终配置生成说明。
页面优先展示“最终执行状态·程序核验”，模型技术场景只能作为条件研究。

## 已发布计划的说明修正

```sh
runuser -u ai-invest-monitor -- /usr/bin/python3.11 \
  /opt/ai-invest-intraday/current/modules/etf_workspace/daily_plan_generator.py \
  --runtime /var/lib/ai-invest-intraday \
  --config /opt/ai-invest-intraday/current/modules/etf_workspace/config/intraday_513310.json \
  --date 2026-11-13 --refresh-explanations
```

此命令不请求模型、不获取新行情、不重新发布计划。使用原分析ID对应的冻结研究输入，
复算候选约束并要求新cap与原cap完全一致；不一致则拒绝修改。
仅补充分析说明和公开报告，保持交易配置、计划修订号、行情、信号和真实成交不变。
重复运行同版本返回unchanged。
原报告与原分析保存在数据库`research/explanation-corrections/<日期>-execution-explanation-v1.json`。
通过DB层`save_workspace(...,documents=...)`同一事务提交计划说明、公开报告和审计，任一步失败全部回滚。
未回写原始`runs/<analysis_id>-research.json`或模型原回复。

## 验证

`test_plan_explanations`覆盖独立的现金/风险/净收益/收益风险比/底仓不足原因、
原仓位上限及费用、明确观望、模型理由留档、最终摘要、冻结输入修正、幂等、
配置一致性检查和事务回滚；页面检查覆盖最终许可和逐项原因。
