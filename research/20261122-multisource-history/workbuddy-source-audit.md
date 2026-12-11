# WorkBuddy 只读来源审计：A 股 2018 至今历史回填的免费数据源

> 历史文字归档：保留原观察日期和结论，不代表当前数据覆盖、容量或生产策略。原始探针、行情、机器可读结果 JSON、输入散列记录与运行日志保留在本地资料中，未随本文提交。当前维护入口见 [行情说明](../../docs/ashare-market-history.md) 和 [存储运维记录](../../docs/storage-operations-20261211.md)。

- **日期基线**：`date` 实测 `2026-11-22 16:01 CST`；今日周日休市。
- **数据截止**：实测最近交易日 **2026-11-20（周五）**；本文所有“最新/recent”以此为基线，不来自训练数据推测。
- **边界**：只读。仅在本文件夹新建 `workbuddy_probe2.py`、`workbuddy_probe2.log`、`workbuddy_probe2_raw.json` 与本文；未改 tools/tests/config、未部署、未下单、未读凭据。同文件夹已有的 `probe_sources.py` / `local-probes.json` / `sina_*.txt` / `eastmoney_2018_5.txt` / `server-dependency.log` 属其他并行 agent，本次仅读取、未改动。
- **用途**：为“2018 至今 当前主板非 ST 股票池 d/w/m/15m/5m + recent 1m”的主实现提供依据。仅供研究，非投资建议。

## 1. 结论速览

| 需求 | 免费免账号可得？ | 实测跨度 / 来源 | 判定 |
|---|---|---|---|
| 日/周/月（d/w/m） | **可得，长历史** | 新浪日线 sh600000 实测 1999-11-10 → 2026-11-20（6432 根，含真实 `amount`）；周/月由日线本地合成 | 可作主力；须与东财日线交叉核验 |
| 5m / 15m（2018 至今） | **不可得** | 新浪 5m 仅回 2026-09-16 起、15m 仅 2026-05-22 起；东财 2018/2020 窗口返回 0 根；腾讯仅最近 ≤320 根；百度 403 | 不能用“recent 列表”冒充 2018 全历史 |
| recent 1m | **可得，但仅近端** | 新浪 scale=1 约 1.3 日；东财 trends2 近 5 日；腾讯 m1 ≤320 根约 1.3 日 | 仅近期监测，需标注 as-of |
| BaoStock（原主源） | **当前不可用** | 用户给定服务端黑名单错误码 `10001011`；且代码明确不支持 1m | 不作为本轮可用源 |

## 2. 实测方法与边界

- 探针：`workbuddy_probe2.py`，**串行、1.5s 间隔、每请求 8s 超时、无重试、无并发、无轮换 IP/域名规避限流**；原始响应截断存 `workbuddy_probe2_raw.json`（同文件夹）。
- 旁证：同文件夹已有 `probe_sources.py`（2 worker 并发、10s 超时）与 `local-probes.json`、`server-dependency.log`，仅读取，不作为本轮请求。
- 标的 `sh600000` / `sz000001`；请求窗口含 2018/2020 旧窗与 recent；周期 5m/15m，附 1m/日线。
- **判定口径**：以“实际返回首/末时间戳”为准，**不采纳 count-only**；成交额缺失即记 `amount=None`，**绝不 price×volume 反推**。

## 3. 分来源实测

### 3.1 新浪 Sina（免费、免账号；当前最可用）

官方 AKShare 源文件已迁移至 `stock/quote/stock_zh_a_sina.py`（本文件夹 `upstream/akshare/...` 已核）：`stock_zh_a_hist_sina`（日/周/月，line 322-351）与 `stock_zh_a_hist_min_sina`（分钟，line 420-498，`datalen` 硬编码 `"1970"`，line 442）。

**日线（长历史，可作主源）**

- 接口 `https://finance.sina.com.cn/realstock/company/{symbol}/hisdata_klc2/klc_kl.js`，用本地 `py_mini_racer` + `tools/vendor/sina_kline_decode.js` 解码（AKShare 同法，`stock_zh_a_sina.py:188-215`）。
- 实测 sh600000：**6432 根，最早 `1999-11-10`，最新 `2026-11-20`**；字段 `date/open/high/low/close/volume/amount`（`amount` 为真实成交额，**元**；`volume` 为**股**）。
- 交易日历接口 `klc_td_sh.txt` 实测 8796 天，`1990-12-19` → `2026-12-31`（可作回测日历参考）。
- 周/月线由日线本地 resample（`stock_zh_a_sina.py:334,350-351`），不带来额外历史。
- 注意：`postVol/postAmt` 为独立盘后交易字段，AKShare 会删除（主代理核对后修正：并非复权因子）；不复权口径用 `adjust=''`。

**分钟线（rolling 窗口，不可达 2018/2020）**

- 接口 `https://quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService.getKLineData?symbol=&scale=&ma=no&datalen=`。
- 实测（两标的对称）：

| scale | 请求 datalen | 实际返回 | 实际首 → 末 | amount |
|---|---|---|---|---|
| 5 | 1970 | 1970 根 | **2026-09-16 14:55 → 2026-11-20 15:00**（约 2 个月） | 有 |
| 15 | 1970 | 1970 根 | **2026-05-22 14:45 → 2026-11-20 15:00**（约 6 个月） | 有 |
| 5/15 | 8000 | 0 根，响应 `=(null);` | — | — |
| 1 | 320 | 320 根 | **2026-11-19 13:37 → 2026-11-20 15:00**（约 1.3 日） | 有 |

- **单位实测**：`volume` 已是**股**（末根 `12965110`），`amount` 为**元**（`140608448.5120`）；`amount/volume ≈ 10.845 ≈ 收盘价 10.87`，交叉自洽。1m 末根 `3367900 股 / 36609072.8699 元` 亦自洽。
- **不确定性**：仅按根数截断（`datalen` 最大 1970，超过返回 null），**无 start/end 参数**；最新交易日分钟量可能在下一交易日回填；响应无名称/代码字段，需外部快照核验身份与 ST。

### 3.2 东方财富 Eastmoney（免费、免账号；分钟仅近端）

源文件 `upstream/akshare/stock/quote/stock_hist_em.py`：`stock_zh_a_hist_em`（line 952，日 klt=101/周 102/月 103，**beg/end 透传，可做长历史**）与 `stock_zh_a_hist_min_em`（line 1039；5/15m 时 `beg="0", end="20500000"` 由**本地切片** `temp_df[start_date:end_date]`，line 1114-1136；1m 用 `trends2/get?ndays=5`，line 1068-1095）。

- **2018/2020 不可达**：`klt=5` 与 `klt=15`、`beg=20180102&end=20201231&lmt=1000000` 实测返回 **0 根 klines**（响应 `dktotal=6432` 仅指日线总数）。这与 AKShare “先取近端再本地切片”的实现一致——函数参数里的 start_date 不会让供应商回溯。
- **近端实测**（`beg=20260101&end=20500101`）：

| klt | 标的 | 实际返回 | 实际首 → 末 |
|---|---|---|---|
| 5 | sh600000 | 1488 根 | **2026-10-09 09:35 → 2026-11-20 15:00** |
| 15 | sz000001 | 496 根 | **2026-10-09 09:45 → 2026-11-20 15:00** |

- **单位实测**：`fields2=f51..f57` → f51 时间 / f52 开 / f53 收 / f54 高 / f55 低 / **f56 成交量（手）** / **f57 成交额（元）**。例：`130803 手`、`141856962.00 元`，`amount/(vol×100)=10.845≈收盘 10.87`。
- **不确定性**：8 次请求中 4 次为本地代理 `ProxyError: RemoteDisconnected`（非东财封禁特征），本轮**不重试**；因此 sz000001 的 5m 两窗、sh600000 15m recent、sz000001 15m 旧窗记为**未验证**，不做“可/不可”推断。
- **限流铁律**（本地 skill 与既往实测）：东财 `push2his` 5 分钟 ≥300 次触发封禁；2026-06-30 曾因 45000+ 请求遭 IP 级封禁 20+ 小时。必须串行 ≥1s、带 UA/Referer、不并发。不同子域 WAF 不同（`datacenter-web` 被封时可用），但 K 线在 `push2his`，无此豁免。

### 3.3 腾讯 Tencent（免费、免账号；分钟仅近端；`amount` 真缺失）

- `https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={sym},{m5|m15},,320`，分钟线**仅不复权、仅最近 ≤320 根、无 start/end**（a-stock-data skill §1.2）。
- 实测：

| 周期 | 标的 | 实际返回 | 实际首 → 末 | 末根样例 |
|---|---|---|---|---|
| m5 | sh600000 / sz000001 | 320 根 | **2026-11-12 10:55 → 2026-11-20 15:00**（约 6 交易日） | `['202611201500','10.80','10.87','10.87','10.78','130181.00',{},'3.91']` |
| m15 | sh600000 / sz000001 | 320 根 | **2026-10-26 09:45 → 2026-11-20 15:00**（约 19 交易日） | — |

- **单位**：主板 `volume` 为**手**（科创板 688/689 为股）；**无成交额**——第 7 字段是 `{}`（不是 amount），第 8 字段是换手率基点。故 `amount=None`，不得用价×量推算。
- **同一后端≠独立供应商**：`web.ifzq.gtimg.cn` 重定向到 `web3.ifzq.gtimg.cn` 时 SSL EOF（既往与本轮均失败）；`proxy.finance.qq.com/ifzqgtimg` 返回与 `ifzq.gtimg.cn` **逐字节相同的 320 根**。三入口是**同一腾讯后端、限流桶各自独立**（skill §1.2 / #52），切换入口只为限流恢复，**不是第二家数据源**。
- 日线长历史可翻页：`fqkline/get?param=sh600000,day,2018-01-02,2020-12-31,640,qfq` 实测 640 根 **2018-05-21 → 2020-12-31**（每段 ≤640 根，需分段才能到 2018-01-02）。腾讯前复权是**等差口径**，老高分红股可能减成负数；长区间回测应取 `adjust=''` 再用新浪比例因子复权。
- 最新交易日分钟量按整手、下一交易日回填；深市分钟边界与 BaoStock 不同（整分成交归下一根）。

### 3.4 百度 Baidu（本 IP 被拒，无数据）

- `https://finance.pae.baidu.com/selfselect/getstockquotation`，`ktype=1/5/15` × sh600000/sz000001 共 6 次请求均 **HTTP 403**：`{"Result":{"code":403,"isCaptchaEnabled":true,"msg":"hit risk"}}`。
- 按“不重试被阻断 IP”原则停止；百度在本环境**不可作为数据源**，其 5m/15m 能力未验证。项目现有 `tools/ashare_data.py:_kline_baidu` 仅用其**日线**（无分钟周期参数），亦无法回答本问题。

### 3.5 本地工具 / skills 核查

- `tools/ashare_history.py`：BaoStock 主链，频率 `d/w/m/15/5`，`DEFAULT_START=2018-01-01`；明确**不支持 1m**（`10004012`，line 82-87）；raw `adjustflag=3`，ST 过滤只信当日日线 `isST/tradestatus`。当前服务端 `10001011` 黑名单下不可用。
- `tools/ashare_data.py`：腾讯实时报价/日 K + 东财搜索/财务/资金流 + 百度日 K 备用；无 5m/15m 长历史入口。
- `a-stock-data` skill（~/.claude|codex|workbuddy/skills）：腾讯 K 线 §1.2、东财防封 §、百度 K 线 §1.5；为上述单位/限流/同后端结论的文档来源。
- `akshare` / `tdxquant` / `miniqmt` / `tushare` skills：能力与账号约束见 §5。

## 4. 服务端只读核查（未写生产、未改服务）

- 经给定的本地 SSH 连接只读执行（不记录临时 ControlPath）：服务端 `Linux / Python 3.11.13`；`/opt/ai-invest-market-history/venv` 内有 `py_mini_racer`、`baostock`，**无 akshare**；服务端时间 `2026-11-22 16:06 CST`。
- 同文件夹已有 `server-dependency.log` 显示 `py_mini-racer==0.6.0` 曾在服务端安装（其他 agent 行为，本轮未安装/未改服务）。这解释了为何可用本地 JS 解码新浪日线作为 BaoStock 替代。
- BaoStock 黑名单 `10001011` 为用户给定前提；本轮未重试登录、未绕封。

## 5. 长历史分钟的“可信替代”与账号/Windows 约束

| 来源 | 分钟能力 | 关键约束 | 是否免费免账号 |
|---|---|---|---|
| **TdxQuant / 通达信** | `1m/5m/15m/.../tick`；单次 ≤24000 根，需分批 | **须 Windows + 通达信 TQ 策略版客户端**并启动，`tqcenter.py` 存在；部分数据需先在客户端下载数据包；后复权与取数根数相关 | 否（客户端/授权） |
| **MiniQMT / xtquant** | `1m/5m`，`download_history_data2` 后 `get_market_data` | **须 Windows + MiniQMT 客户端**并启动；需账号连接；单股订阅建议 ≤50；Level2 需权限 | 否（客户端/账户） |
| **Tushare `stk_mins`** | 1/5/15m 历史 | **注册账号 + Token + 积分门槛**；免费额度约 120 次/分钟 | 否（账号+积分） |
| **jqdatasdk（聚宽）** | `1min/5min` | **账号 + Token**，有频率限制 | 否（账号） |
| mootdx 公开服务器 | 曾可 5m/15m/1m | a-stock-data skill 记录 **2026-09 起 K 线/盘口/逐笔返回 0 行** | 事实不可用 |
| 东财/新浪/腾讯/百度（本轮实测） | 仅近端分钟 | 见 §3，无 2018/2020 分钟 | 是，但历史不够 |

**结论**：本轮检查范围内，**没有“免费免账号 + 2018 至今完整 5m/15m”来源**。要满足该跨度只能引入 Windows 客户端（TdxQuant/MiniQMT）或账号积分（Tushare/聚宽）来源，并接受其授权、部署与频率成本；须先做许可/成本评估，不应默认为可用。

## 6. 对主实现的建议（不含代码改动）

1. **d/w/m**：新浪日线解码为第一源（有真实 `amount`、长历史），东财 `klt=101/102/103` 作第二源交叉核验（符合项目“至少两源”要求）；周/月用日线合成并标注。
2. **5m/15m 2018 至今**：**不要从 recent 列表外推**。二选一——(a) 把需求降为“近端滚动窗口”，每条记录带 `source` 与 `as_of`，明确非 2018 全历史；(b) 引入 §5 的客户端/账号源，并单列其成本与 Windows 部署约束。
3. **recent 1m**：新浪 `scale=1`（有 amount，股/元）或东财 `trends2 ndays=5`（有 amount，手/元）择一；腾讯 m1 无 amount 时该字段写 `NULL`。必须标注 as-of 与“仅近端”。
4. **单位与缺失**：存储层显式记录 `volume_unit`、`amount_unit`；新浪 volume=股/amount=元，东财 volume=手/amount=元，腾讯 volume=手/amount=缺失。**缺失即 NULL，禁止 price×volume 生成 amount**。
5. **限流**：所有逐只请求串行 ≥1s，禁止并发与轮换域名/IP 规避；腾讯三入口同后端，只用于限流恢复，不当作多源。

## 7. 未验证 / 拿不到（如实标注）

1. 东财 4 次 `ProxyError` 对应的单元格（sz000001 5m 两窗、sh600000 15m recent、sz000001 15m 旧窗）——未验证，未重试。
2. 百度 5m/15m 实际能力——本 IP 403 `hit risk`，未验证。
3. sz000001 新浪日线解码的实际起止——本轮未解码该标的（仅 sh600000），不按 1999 推断。
4. TdxQuant / MiniQMT / Tushare / jqdatasdk 的许可条款、真实延迟与账户额度——未安装客户端、未配置账号，不计入可用证据。
5. 盘中秒级延迟——今日周日休市，未抓包；所有 recent 结论以 2026-11-20 收盘数据为基线。
6. BaoStock `10001011` 的具体触发原因——用户给定，未复现、未绕封。

## 8. 主要来源/doc 链接

- AKShare 官方文档：<https://akshare.akfamily.xyz/data/stock/stock_quote.html>（文档版本 1.20.65，本轮上游文件同版本）
- 新浪日线页面：<https://finance.sina.com.cn/realstock/company/sh600000/nc.shtml>；分钟接口 `quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService.getKLineData`
- 东财行情页：<https://quote.eastmoney.com/concept/sh600000.html>；K 线端点 `https://push2his.eastmoney.com/api/qt/stock/kline/get`
- 腾讯 K 线入口：`https://ifzq.gtimg.cn/appstock/app/kline/mkline`；项目主页 <https://github.com/simonlin1212/a-stock-data>
- BaoStock：<http://www.baostock.com/baostock/index.php/Python_API文档>（本轮未取正文，以本地 skill / 代码为准）
- Tushare：<https://tushare.pro/>；聚宽：<https://www.joinquant.com/>
- 本地证据：`research/20261122-multisource-history/workbuddy_probe2_raw.json`、`workbuddy_probe2.log`、`local-probes.json`、`upstream/akshare/{stock/quote/stock_zh_a_sina.py,stock/quote/stock_hist_em.py,stock/cons.py}`

## 本轮使用

- **Skills**：本轮未通过 Skill 工具调用任何 skill；仅按请求读取 `a-stock-data`（§1.2/§1.5/防封）、`akshare`、`tdxquant`、`miniqmt`、`tushare` 的 SKILL.md 作为资料。
- **MCP**：无。
- **其他工具**：`date`、`Bash`（文件查找/源码 grep/SSH 只读 ControlPath 探测）、`Read`、`Write`、`python3`（`workbuddy_probe2.py` 共 30 次串行 HTTP GET（新浪 9、东财 8、腾讯 7、百度 6），8s 超时、1.5s 间隔、无重试；py_mini_racer 解码复用已有证据）、`TaskCreate/TaskUpdate`。
