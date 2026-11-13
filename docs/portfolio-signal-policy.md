# 组合信号策略生产接入

策略版本 `portfolio-equal20-weekly-v1`，模型 `A_equal_four_weekly`。

研究工具，不连接券商、不自动下单。激活属于须用户授权的策略变更。

## 规则

- 标的：`sz159941`、`sh513290`、`sh512880`、`sh513310` 各 20%，目标现金约 20%。
- 调仓频率：每周首个共同交易日只卖，数量按前一收盘净值与价格确定；下一共同交易日只买，
  每只 ETF 的预算在当天开盘前独立冻结，总和受已有现金限制，未用预算留现金。
- 新周首与旧待买日重合时，取消旧买入计划，先执行新周卖出；末日取消买入并清仓。
- 数量按 100 份整数手；佣金万 0.5、每单最低 0.2 元，基准每边 0.001 不利滑点。
- 组合与日内 T 状态隔离：计划冻结先收盘目标或独立现金预算；监控只建议委托；
  确认成交作为事实记录进共享账本。未登记的场外事实（off-policy fill）要求先对账再恢复买入。

## 与既有风控的关系

- 账户投影、组合净值底线（76000×80%=60800 元）、风险标签与盘中确认流程
  （`live-risk-confirmation.md`）全部沿用；组合策略不绕过任何入场确认检查。
- `trading_audit` 对持仓实时报价完整性做组合级检查，缺失时拦截新增买入。
- 退出类信号（止损、时间退出）不受新增入场确认拦截。

## 激活与生效

```sh
# 预览生效日（周五 9:10 后自动顺延到下一交易日，如 2026-11-16 周一）
python3 tools/activate_portfolio_strategy.py --runtime <runtime> --config config/intraday_513310.json
```

- 激活写入存储层 `strategy/active.json` 文档（SQLite 门面，非散落文件），并在
  `strategy/revisions/` 留存带 UUID 的修订版本；旧策略保存在 `previous_policy`。
- 生效日前或当日 9:10 前须为交易日；同版本重复激活无操作。
- `daily_plan_generator` 每次运行读取 `strategy/active.json`：`enabled` 且
  `effective_date <= 目标日` 时走 `generate_portfolio` 分支，否则沿用原单标的流程。
- 已完成的当日报告在策略版本变化时重新生成，防止旧缓存遮蔽新策略。

## 研究依据与限制

选择依据见 `etf-strategy-validation-round2-20261113.md`（模型 A）：
2023-04 至 2026-11 区间累计 +83.83%、最大日终回撤 15.98%，同期匹配买持
+88.94%、回撤 23.31%。回撤更低是采用该组合的主要理由，收益本身不高于买持。

已知限制（不因激活而消失）：样本含选择偏差；未覆盖 2022 年科技熊市大部分；
原始价格未完成全量分红拆分核验；规则冻结后的真实前向表现尚无证据。

## 验证

```sh
python3 -m unittest tests.test_portfolio_signal_policy tests.test_daily_trading
python3 -m unittest discover -s tests
```

覆盖：四标的计划生成与旧策略清理、周首卖/次日买预算冻结、部分成交消耗预算、
过期报价与未完成 T 拦截、off-policy 事实对账、损坏版本与配置校验拒绝。
