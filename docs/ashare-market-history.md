# 主板历史行情库

部署及核查日期：2026-11-22，北京时间。保留起点为 2020-01-01（含），回填与增量更新都显式使用该起点（`DEFAULT_START`）；本次最新已收盘交易日为 2026-11-20，股票池为当前沪深主板非 ST 3052 只。全量回填在服务器后台运行，不能把启动成功视为数据已全部下载。

## 数据口径

来源以 BaoStock 为主，自动故障切换至新浪、东财、腾讯（见 [多来源管线](market-history-sources.md)）；日、周、月、15 分钟和 5 分钟均保存不复权原始数据。供应商原始单位不同（新浪为股，东财/腾讯主板为手），落库统一转换为股；成交额统一为元，腾讯日线及分钟缺失成交额时留空，不用价×量反推。沪市代码范围为 `60[0135]xxx`，深市为 `00[0123]xxx`；不含科创板、创业板和北交所。证券基础信息表保留已有历史记录，不伪造新鲜时间戳；默认下载目标为最新在市主板非 ST 股票池（当前 3052 只），保留期内仅补这些股票的历史行情，上市前不请求行情。不因上市早于 2020 剔除旧股票——保留期是日期边界，不是上市日边界。当前 ST、退市、创业板、科创板、北交所均不作为下载目标。可显式使用 `--universe-mode historical` 保留旧版历史全集采集方式。已有原始文件不会因池外股票被删除。

原始文件保留历史 ST 和停牌记录，研究读取接口 `read_bars(..., non_st=True)` 按每个历史交易日的 `isST`、`tradestatus` 过滤，历史状态未知的行也排除。多来源的历史 ST 状态通常不可得，严格读取同样会排除；最新非 ST 成分名单用户允许使用，因此带当前成员信息偏差，不能当作历史时点成员名单。分钟线使用同日日线状态，周月线核对整个周期内的日线状态，缺少状态不能当成非 ST。未结束的周、月不默认用于研究。

BaoStock 不支持 1 分钟周期；2018-2019 的 5 分钟已按本次保留范围移出。**独立的 HTTP 备份来源仅覆盖近端分钟**（新浪 5m 约 2 个月、15m 约 6 个月，东财仅近端，腾讯 ≤320 根），不能补 2020 长期历史；但 **BaoStock 作为主源在健康时可取 2020 年 d/15m/5m 长历史**（服务器 canary 单股样本 sh.600000：d 243、15m 3888、5m 11664 行，10 个分区 failed=0）。这只是**单股样本**，不能宣称全来源或全股票池已完成。不会拆分 5 分钟数据来补造 1 分钟；仍未确认免费免账号的完整长期 1m 来源。空返回、缺分钟或缺日线参照标为 `coverage_gap`。免费来源调查见 [调查记录](../research/20261118-market-history/free-1minute-sources.md) 与 [来源审计](../research/20261122-multisource-history/workbuddy-source-audit.md)。

### 回填请求削减与派生口径

全量回填默认启用两类本地派生，以减少对 BaoStock 的重复请求：

- 每只股票的日线在所选年份范围内只请求一次，再按年份拆分写入 `d/<code>/<year>.csv.gz`；请求会向前多取约 10 天，仅用于计算跨年首周收益和识别除权，不写入保留年份。
- 周线、月线由已完整落库的日线聚合；15 分钟线由状态为 `complete` 的 5 分钟分区每 3 根聚合。派生行分别标记 `quality=derived_from_daily` / `derived_from_5m`，来源为 `baostock_daily_aggregate` / `baostock_5m_aggregate`。

派生只在参照分区完整且覆盖任务有效区间时使用，否则自动回退原生 w/m/15 请求。日线跨年批量请求失败时也会退回按年请求。按 2020-2026 七年估算，理想情况下每只股票约需 8 次高层行情查询（日线 1 次、5 分钟 7 次）；SDK 每页 2000 行，分页、登录、重试另计，不能将高层查询数当成网络请求数。周线按完整自然周聚合，跨年周归入结束日期所在的年份；缺少相邻年份参照时回退原生来源，旧版派生周线会在续传时重建。

增量 `update` 不启用派生，仍使用原生周期接口合并小窗口，避免用未结束周期生成错误数据。需要完全对照原生接口时可显式关闭优化：

```sh
venv/bin/python -m tools.baostock_transport backfill \
  --root /var/lib/ai-invest-market-history --native-periods --native-daily
```

`--native-periods` 禁用 w/m/15 派生，`--native-daily` 禁用日线跨年批量请求；两者仅影响 backfill。备源仍只用于近端分钟容错，不能替代长期分钟历史，也不会因为启用派生而改变主备源优先级。

## 存储和读取

- 服务器程序：`/opt/ai-invest-market-history`，独立 Python 环境位于其 `venv/`。
- 服务器数据：`/var/lib/ai-invest-market-history`。
- 分区格式：`<root>/<frequency>/<sh.600000>/<year>.csv.gz`。
- `manifest.sqlite` 保存证券列表、交易日历、分区覆盖、任务及错误记录。文件原子替换，下载进程使用文件锁。
- 本地默认数据目录：`data/market-history`；大文件已加入 Git 忽略规则。服务器直接下载，无需每天搬运全量历史。

```sh
cd /opt/ai-invest-market-history
venv/bin/python -m tools.baostock_transport status --root /var/lib/ai-invest-market-history --json
venv/bin/python -m tools.baostock_transport backfill --root /var/lib/ai-invest-market-history --start 2020-01-01
venv/bin/python -m tools.baostock_transport update --root /var/lib/ai-invest-market-history --recent-only
```

`--providers auto`（默认）启用多来源自动切换，`--providers baostock` 仅用原主源；不传 `--start` 时默认从 2020-01-01 开始。

分钟分区按年查询（5m 单年约 1.1 万行、15m 约 3.9 千行），不再按月拆成 12 次查询，socket 截止时间 45 秒。[BaoStock 官方规则](https://www.baostock.com/blacklist)要求不得并发连接、每日接口调用不超过 5 万次。生产使用 `tools.baostock_transport` 单连接入口，`--workers` 大于 1 会收敛为 1。采集锁覆盖发现股票池、登录、采集及退出；同一数据根目录的第二个采集任务直接跳过。所有 BaoStock 底层发送（包括分页、登录、重试）间隔至少 2 秒，配额持久化到根目录的 `baostock-request-budget.json`。上线首日最多新增 2000 次，之后每日最多 35000 次；耗尽后暂停至北京时间次日，不轮询探测。命中 `10001011` 不做普通重试。此前未记录的请求及其他程序在同一公网 IP 的请求不在本计数内，因此这些保护不能保证绝不封禁。主源不可用时，历史分钟线不会被只覆盖近端数据的备用源写成 `coverage_gap`，而是记为 `failed`，留待下次重试。

```python
from tools.ashare_history import read_bars

bars = read_bars("/var/lib/ai-invest-market-history", "5", "sh.600000",
                 start="2020-01-01", end="2020-12-31")
```

`complete` 表示该分区在任务请求区间内通过覆盖校验，不代表整个市场和全部年份都已完成。研究前应同时查看任务请求范围、分区状态及实际起止日期。分钟完整性检查要求每个有交易日具备全部规定的结束时间标签，只有一根分钟线不能算整日完整。

## 定时任务

`ai-invest-market-history.timer` 在工作日北京时间 18:30、20:30 触发增量任务。增量任务先暂停 `ai-invest-market-history-backfill.service`，按最近窗口合并数据，保留已有历史，结束后恢复回填。早期缺口留给回填处理，不在每次收盘更新时从 2020 年重新下载。

回填服务随开机启动，异常退出后间隔 15 分钟续跑，已完成的分区跳过；单次最长运行 48 小时，重启后可恢复。网络请求有截止时间及断线保护，连续错误会停止当前运行。下载器保留至少 5 GiB 可用空间，空间不足时退出并记录错误。

已请求核查的往年覆盖缺口保持可见，默认续跑时不重复请求，避免反复查询同一批空数据而无法推进后续股票。`failed` 分区仍会重试；当前年份及缺少日线参照的分区不适用这一跳过规则。需要重新核查旧缺口时，为回填命令加上 `--retry-gaps`。

```sh
systemctl list-timers --all 'ai-invest-market-history*'
systemctl status ai-invest-market-history-backfill.service
journalctl -u ai-invest-market-history-backfill.service -n 50 --no-pager
journalctl -u ai-invest-market-history.service -n 50 --no-pager
```

## 保留期与容量

保留改为 2020-01-01 起（含），回填与增量更新都显式使用该起点；只影响 d/w/m/15/5 的业务 bar 文件与 `partitions`/`source_attempts` 元数据，上市日期、交易日历、报告、交易账户等保留不动。已有 IPO 早于 2020 的股票仍留在当前股票池（保留期是日期边界，不是上市日边界）。先只读盘点；用户已授权在校验后执行 apply，实际由主代理校验并运行；本文件不宣称清理或部署已完成。

```sh
python -m tools.market_history_retention --root /var/lib/ai-invest-market-history --before 2020-01-01
python -m tools.market_history_retention --root /var/lib/ai-invest-market-history --before 2020-01-01 --apply
```

本地日历只读计数（2020-01-01..2026-11-20）：1668 交易日、353 个有交易日的 ISO 周、83 个月份。按 3052 只股票、实测字节/行与 p90 + 25% 余量估算，长历史上限约 7.22 GiB，加三来源近期 1m 约 **7.43 GiB**；可用空间 19.95 GiB 已包含 backups（约 6.2 GiB）与已有历史，**不再重复扣减**，扣除方案上限后余 **12.519 GiB**，满足至少 5 GiB 保留线；假设的全股票池长期 1m 装不下。详见 [disk-estimate-2020.md](../research/20261122-multisource-history/disk-estimate-2020.md)。来源切换、冷却、单位与来源标注见 [多来源管线](market-history-sources.md)。

## 与隔夜选股的关系

隔夜选股工作台已独立部署在 `/opt/ai-invest-intraday/current`，使用自己的 `overnight.sqlite3`。本行情库尚未自动生成完整历史行业、流通股本及价格限制等时点股票池，也没有补齐 1 分钟历史。手动选股及默认 CLI 回测现在按最新股票名单和 ST 状态筛选，不再要求历史时点成员名单；仍保留当期行情、价格等数据要求，并标注当前信息偏差。仅凭五周期行情库已下载，仍不能宣称原隔夜策略已完成真实历史或样本外验证。

### 停牌与源端异常的覆盖检查（2026-11-29）

完整日线参照确认整周或整月无交易时，不再要求生成该周期的成交 K 线；全年无交易的分钟分区标为 `expected_empty / fully_suspended`，避免反复查询。供应商返回的停牌日零成交占位记录仍保留原件，但只有日线明确标记停牌且量额均为零时，才从交易覆盖统计中排除。停牌日出现非零成交、日线状态未知、有效交易日缺少分钟标签，仍保留缺口。周线增量按 ISO 周选择最新完整快照，避免同周逐日重复；跨年周的完整缓存重建仍使用相邻年份的日线参照。

原始 OHLC 矛盾不能通过改价修复。专项修复可以在备份原始响应后隔离坏记录，保留其他通过校验的原始行，并将缺少的时间点继续标为缺口；不会插值或从 15 分钟反推 5 分钟。既有网络发送预算和单连接策略保持有效。

旧分钟分区若缺的是末尾交易日，会从最后缓存日期（包含尚未完整的一天）续传，并合并保存已有数据；这类未下载完的尾段不再按已确认的内部源端缺口跳过。`--force` 仍执行完整范围重取。

### 盘后增量请求优化（2026-12-02）

默认 `update --recent-only` 按 d → 5 → 15 → w → m 执行。完整的日线生成周/月线，完整且每桶三根齐全的5分钟线生成15分钟线；参照未覆盖目标日期或桶不完整时回退原生接口。周/月线使用整年完整日线参照，不把45天窗口中的半个月当作完整月份聚合。跨年周会重新检查上一年临时周线的归属。

五个周期已覆盖目标交易日时均跳过；完整日线/分钟分区从最后缓存日期的次日继续，超过原固定回看窗口也不丢中间日期。原有缺口分区保持保守的近期回看与覆盖校验，未知数据不标完整。`--native-periods` 和非 recent-only 的维护更新保留原路径。该优化没有改变单连接、底层至少2秒间隔、持久化每日预算。

update汇总新增 `history_queries_by_frequency` 和 `derived_partitions_by_frequency`，前者是高层行情查询次数，不能当作包含分页/登录/重试的底层发送数。服务器3股隔离副本的新增日实测：高层行情查询15→6，用时约32→16秒，优化结果的五个周期完整且抽查值一致；正式3054股已更新数据的重复检查约32秒、K线查询0次。新交易日全池耗时须以实际盘后日志为准，不能用重复运行耗时代替。
