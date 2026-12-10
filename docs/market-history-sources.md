# 多来源行情管线与来源口径

更新时间：2026-11-22（北京时间，最近已收盘交易日 2026-11-20）。本文说明 `tools/market_history_sources.py` 的实际行为与来源边界；仅供学习与研究，非投资建议。来源探测的原始证据见 [来源审计](../research/20261122-multisource-history/workbuddy-source-audit.md)。

## 故障切换与冷却

`MultiSourceAPI`（`tools/market_history_sources.py:58`）按顺序 **BaoStock → Sina → Eastmoney → Tencent** 切换；腾讯当前**固定使用单一 host `ifzq.gtimg.cn`**（`tools/market_history_sources.py:244,272`），**未实现 host 别名轮换来规避风险**；即便多个 host 也属同一后端，**不算独立来源**（`PROVIDERS` 在 `tools/market_history_sources.py:29`，来源权重在 `:30`）。

- 冷却状态持久化到数据根目录下 `source-health.json`，原子替换写入（`:75-79`）。
- BaoStock 黑名单错误 `10001011`：冷却 **6 小时（21600s）**；其他 HTTP **403/429**：**15 分钟（900s）**；其他网络错误：**120 秒**（`:91-98`）。`ValueError`/404 在失败计数 `<3` 时不退避（即**前两次失败不冷却**），**第三次失败起按 120s**（`:93-94`）。
- auto 模式仍串行切换来源。BaoStock 必须从 `tools.baostock_transport` 入口采集，单连接、每次底层发送至少间隔 2 秒，并计入持久化每日配额（正常日 35000 次、上线首日新增 2000 次）；登录、分页与重试均计数。HTTP 备用来源保留各自节流和有界超时，不并发、不轮换域名或 IP 规避限流。详见[采集控制](ashare-market-history.md)。
- 元数据缓存不伪造新鲜度：若 `securities` 缓存已有记录且时间戳为当日，则沿用**原始时间戳**（`:152-162`）；缓存过期则先试新浪，仍失败时保留缓存并在日志中说明，不改写 `updated_at`（`:187-189`）。

### Canary 证据（2026-11-22）

- `server-canary.log`：BaoStock 已恢复，单股 sh.600000 真实取到 2020 d=243、15m=3888、5m=11664 行，2026 15m=3408、5m=10224 行；10 个分区 failed=0。这只是**单股样本**，只证明样本可用，不代表全股票池完成。
- `server-failover-canary.log`：注入主源失败后按 120s 冷却，真实切换到 **Sina + sina_daily_aggregate**；2020 分钟为空（15m/5m rows=0），2026 近端保留（15m observed=124/213、5m observed=42/213），failed=0，coverage_gap=5。

## 各周期实际可得性

| 周期 | BaoStock | 新浪 | 东财 | 腾讯 | 结论 |
|---|---|---|---|---|---|
| d 日线 | 原主源（健康时可用，canary 实测 2020=243 行） | **长历史实测可用**，有真实 `amount` | 长历史可做交叉核验 | 按年分页取不复权，成交额缺失 | 保留一份 gzip 长历史 |
| w/m 周月 | 原主源 | 由日线本地合成 | 同 | 同 | 标注为派生，不带来额外历史 |
| 5m/15m 长历史 | 不支持 1m；但 2020 d/15m/5m 长历史健康时可用（canary 单股样本） | 仅近端 rolling（5m 约 2 月、15m 约 6 月，datalen 上限 1970） | 旧窗 0 根，仅近端（实测 1488/496 根） | 仅最近 ≤320 根 | **尚未确认免费免账号的完整长期 1m 来源；BaoStock 可补 2020 5m/15m，独立 HTTP 备份仅近端；全股票池覆盖未经证实** |
| 近期 1m | 不支持（10004012） | 实测 scale=1 约 320 根/1.3 日 | 实测 `trends2` 近 5 日 | `m1` ≤320 根且无 `amount` | 管线不抓 1m；近期归档由独立 recent-one 链路负责，必须标 as-of |

新浪日线解码由 vendored 的 `tools/vendor/sina_kline_decode.js` 本地完成，不执行网络 JS。周/月由日线合成（`_aggregate`，`tools/market_history_sources.py:288`），未结束周期不输出；输出来源标签为 `<源>_daily_aggregate`、`quality=derived_from_daily`（`:309`）。分钟来源仅有近端，`_minute` 中新浪 `datalen=1970`（`:261`）、腾讯 320 根（`:272`）。

## 单位、缺失值与来源标注

- 新浪 d/w/m：`volume` 为**股**、`amount` 为**元**；东财分钟：`volume` 为**手**、`amount` 为**元**；腾讯分钟：`volume` 为**手**，**无成交额**。
- 成交额缺失写空值，**禁止用价格×成交量反推**；`number(..., optional=True)` 保留空串，`validate_bar` 校验但不补造（`tools/market_history_sources.py:37-55`）。
- 每行保留 `source` 与 `quality`；浏览器 `/stocks` 展示来源标签（多来源用 `+` 连接，`modules/overnight/stock_browser.py:905,918`），并对 5m/15m/1m 非 BaoStock 来源给出提示。起始日期按 2020 保留范围收敛（`modules/overnight/stock_browser.py:859`）。

## 合并、严格读取与股票池

月线合并（2026-11-29 修复）：同一年度月份只保留一根完整记录，优先选择截至日期更晚的月线快照；截至日期相同时再比较成交额完整性及来源优先级，同等级的新记录覆盖旧记录。不会累加多个未收盘月线快照的量额，也不会把旧快照字段填入新快照；较旧日期的响应不能覆盖较新快照。合并同时清理已有的同月多日期记录，保留其他月份和年份；日线、周线及分钟线合并行为不变。分区仍须通过日线参照覆盖检查才能标为完整。

- `merge_rows`（`tools/market_history_sources.py:342`）保留更丰富/更高优先级的行；**5m/15m 按整天整来源选择**，不在同一分钟内拼接不同来源，也不丢弃已有的好行。
- 原始分区保留历史 ST 与停牌记录；研究读取 `read_bars(..., non_st=True)` 默认丢弃当日 ST、状态未知及停牌行（`tools/ashare_history.py:1785,1800-1805`）。免费来源的历史 ST 状态通常不可得，这类行在严格读取下被排除；最新在市非 ST 成分名单用户允许使用，因此存在**当前成员信息偏差**，不能当作历史时点成员名单。
- 默认股票池为最新主板非 ST（当前 **3052** 只）；不因上市早于 2020 剔除旧股票。可选 `--universe-mode historical` 保留旧版历史全集采集方式，不删除已有原始文件。

## 运行时与 CLI

现有服务默认使用 `--providers auto`（`tools/ashare_history.py:2086`）；回填与增量更新都显式使用保留起点 **2020-01-01**（`DEFAULT_START`，`tools/ashare_history.py:79`，由 `start=args.start` 同时传给 backfill 与 update，`tools/ashare_history.py:2163`）。文档中命令示例统一写作 `python -m tools.baostock_transport`（`-m` 与模块名之间有空格）：

```sh
python -m tools.baostock_transport status --root /var/lib/ai-invest-market-history --json
python -m tools.baostock_transport backfill --root /var/lib/ai-invest-market-history --start 2020-01-01
python -m tools.baostock_transport update --root /var/lib/ai-invest-market-history --recent-only
```

## 保留期与容量

保留起点 2020-01-01 对回填与增量更新均显式生效；保留只影响 d/w/m/15/5 的业务 bar 文件与相应 `partitions`/`source_attempts` 元数据，以及 `default_start`；**上市日期、交易日历、报告、交易账户等保留不动**（`tools/market_history_retention.py:1-5,33-37`）；已有 IPO 早于 2020 的股票仍留在当前股票池。操作前先只读盘点，校验后执行 apply；2026-11-22 的实际清理和发布结果见 [验收记录](../research/20261122-multisource-history/report.md)：

```sh
python -m tools.market_history_retention --root /var/lib/ai-invest-market-history --before 2020-01-01
python -m tools.market_history_retention --root /var/lib/ai-invest-market-history --before 2020-01-01 --apply
```

2018-2019 的 5m 已按本次保留范围移出；2020 至今的 **1m** 长期缺口仍无免费来源，独立 HTTP 备份也只有近端；但 BaoStock 健康时可取 2020 年 d/15m/5m 长历史（单股 canary 样本），不能声称连 BaoStock 也无法补。容量测算见 [disk-estimate-2020.md](../research/20261122-multisource-history/disk-estimate-2020.md)：当前方案装得下且保留 ≥5 GiB，假设的全股票池长期 1m 装不下。
