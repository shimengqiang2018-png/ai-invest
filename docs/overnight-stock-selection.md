> 历史文档 · 2026-12-26 已下线尾盘选股。本页的选股命令、定时任务和通知配置已停用。现行功能见[模块结构](module-structure.md)。

# 尾盘选股与历史研究

当前生产入口为[当天尾盘5分钟自动信号](overnight-live-tail.md)：自动筛选、落库、飞书通知与工作台展示。历史5分钟手动筛选见[基准版](overnight-five-minute.md)和[增强研究版](overnight-five-enhanced.md)。

原1分钟自动提醒已退役，其 `tick` 命令、service/timer与首次安装脚本已移除。原1分钟的策略计算、数据导入和历史回测继续用于研究；近期1分钟独立观察采集仍保留。以下原策略规则仅解释历史研究口径，不是当前生产提醒。

## 原1分钟历史研究规则

- 14:50 使用已完成行情。市场须达到 55% 上涨占比、跌停占比不超过 0.5%、较 14:30 上涨占比回落不超过 5 个百分点、同时间成交额不低于过去 20 日中位数的 90%。
- 行业至少有 10 只可交易标的、65% 上涨，涨幅中位数领先市场至少 0.8 个百分点，同时间成交额不低于过去 20 日行业中位数的 1.2 倍。
- 个股采用 3%～5% 涨幅、5%～10% 换手率、50 亿～200 亿元流通市值、量比大于 1、前 20 日曾收盘涨停及昨收口径的 MA5 > MA10 > MA20。量比使用过去 5 日同时间累计成交量的均值。
- 14:31～14:50 的 20 根分钟线至少 16 根收在当日累计 VWAP 之上，当前价格仍在 VWAP 之上，距尾盘最高价回落不超过 1%。若任一尾盘分钟较前一根收盘下跌至少 0.3%，且成交量达到此前 10 根中位数的 2 倍，剔除。每行业最多一只，每天最多两只。
- 历史回放在14:51～14:55复核承接与限价，限价为信号价的1.003倍并向下取整至分；历史模拟不发送交易通知。
- 历史回测的次日退出由回测引擎模拟，不能当作实际持仓或自动卖出指令；当前生产信号不假设已经成交。


## 落库与数据格式

通达信官方日包按历史当日名称过滤沪深主板，保存原始日线收盘价、股数和成交额。历史同日股票名称、行业、流通股数、交易状态、价格限制和分钟成交额按时点导入。腾讯分钟线可提供价格和成交量补充，缺失的成交额保持空值。公开行情采样可能只有部分标的，完整时点股票池和分钟历史由数据文件确认。现有 `data/ashare_daily.sqlite` 的股票元数据没有历史有效期，不能作为时点股票池直接使用。

```sh
python3 -m modules.overnight status
python3 -m modules.overnight update --day 2026-11-18
python3 -m modules.overnight update --day 2026-11-18 --archive ./20261118.zip
python3 -m modules.overnight update --day 2026-11-18 --baostock-csv ./baostock_daily_all_20261118.csv
python3 -m modules.overnight import-session ./2026-11-18.json
python3 -m modules.overnight scan --day 2026-11-18
```

导入 JSON 包含 `day` 和 `universe`、`minute` 中的一项或两项。按天原子替换所提交的数据分区。完整快照需将对应的 `universe_complete`、`minute_complete` 标为 `true`。

| 数组 | 字段与口径 |
| --- | --- |
| `universe` | `code` 为六位主板证券代码，`name`、`industry` 为当日名称和行业，`eligible` 为 0 或 1，并提供 `prev_close`、`upper_limit`、`lower_limit` 和 `float_shares`。停牌、ST、退市整理和无常规涨跌幅限制的交易日不能标为 1。 |
| `minute` | `code`、`time`、`open`、`high`、`low`、`close`、`volume`、`amount`。北京时间 `HH:MM` 结束标签，成交量用股，成交额用元。金额和成交量须包含开盘集合竞价，按来源口径统一归入 09:30 或 09:31。无交易的截止分钟可填平盘零成交标记。 |

后台可从 `AI_INVEST_OVERNIGHT_FEED` 指向的目录读取行情。盘中使用 `YYYY-MM-DD.HHMM.json`，每个文件的分钟数组为截止此时间的完整当日分区。盘后使用 `YYYY-MM-DD.json` 接收完整数据。数据生产方先写临时文件，再原子重命名到约定路径。后台任务本身不生产这些导入文件。

## 回测和样本外验证

```sh
python3 -m modules.overnight backtest --start 2023-01-01 --end 2026-10-31 \
  --split 2025-01-01 --capital 100000 --variant all
```

A 为个股基础条件，B 加市场情绪，C 加行业强度和尾盘承接。分割日是样本外首日，训练和样本外使用同一套冻结参数。组合连续估值。成交回放计入滑点、最低佣金、过户费和按日期生效的印花税，输出净收益、平均单笔净收益、胜率、最大回撤、延迟卖出及期末未退出仓位。买入用上一根完成分钟确认委托条件，下一分钟最低价触及限价才模拟成交。卖出自 09:35 完成分钟确认，下一分钟开盘扣滑点模拟成交，数量上限取确认分钟成交量的 10%；未退出部分可在当日后续交易分钟重试，缺少下一分钟行情不得编造成交。参与率是容量假设，分钟线模拟成交仍需用实际盘口校验。回测报告会显示可用交易日和缺失数据，未覆盖的区间不能用来判断盈利。

## 生产任务与研究数据更新

当天自动信号只使用`config/systemd/ai-invest-live-tail-*`三组任务；时间、限流、通知去重与部署依赖见[生产运维说明](overnight-live-tail.md)。原`ai-invest-overnight.service/timer`与旧`publish/stage/activate-overnight-release`首次安装流程已移除，避免误启用退役的1分钟提醒。

`ai-invest-overnight-update`盘后任务仍负责研究数据库更新，历史行情归档任务、5分钟监测及近期1分钟独立采集保留。研究SQLite默认为`/var/lib/ai-invest-intraday/overnight.sqlite3`，可用`AI_INVEST_OVERNIGHT_DB`覆盖；新生产信号独立保存于`/var/lib/ai-invest-intraday/live-tail/`。

## 2026-11-22 当前股票池口径

按用户指定，网页手动筛选、CLI `scan` / `backtest` 默认使用 `market-history/manifest.sqlite` 中最新在市沪深主板、非 ST 股票名单；不要求补全历史时点股票成员名单。2020 年以来的行情回填默认也只针对这个当前股票池。股票名称、ST/退市资格按当前信息，上市日期用于避免股票上市前的行情请求。

当前信息不写入历史 PIT 完整标志：手动研究使用连接级临时股票池，保留所选交易日已有价格、涨跌停价格、行业及流通股本字段；缺失的历史价格等仍为空，不用当前价格冒充历史数据。结果显示基础信息更新时间与当前信息偏差。原1分钟历史研究仍要求完整分钟输入；它不再拥有自动提醒入口。

需要严格旧口径时，可使用 `python3 -m modules.overnight scan --universe-mode pit` 或 `backtest --universe-mode pit`；历史行情下载器旧全集口径是 `--universe-mode historical`。这些选项不改变已有原始文件。
