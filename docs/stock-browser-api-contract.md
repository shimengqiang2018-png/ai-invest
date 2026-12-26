> 历史文档 · 2026-12-26 股票数据页、主板行情采集服务与宿主页面已下线，本页接口说明不再适用于线上。现行部署见[模块结构](module-structure.md)。

# 股票浏览接口契约（Stock Browser API）

本文是当前股票浏览后端的维护版接口契约，依据 `modules/overnight/stock_browser.py` 与宿主页 `modules/etf_workspace/intraday_web.py` 的现行实现整理。历史研究草稿保留在本地 `research/20261122-stock-browser/api-contract.md`，不是独立接口来源；如有差异，以本文和源码为准。本轮只做代码核对与文档整理，未连接服务器、未做线上健康检查。

## 定位与边界

- 后端模块为 `modules/overnight/stock_browser.py`（不是旧稿中的 `tools/stock_browser.py`）。三个 Python 入口：`list_stocks(params, root=None)`、`stock_detail(params, root=None)`、`stock_bars(params, root=None)`，均接收扁平字符串字典，只读返回数据，不做任何写操作。
- 宿主 `modules/etf_workspace/intraday_web.py` 暴露三个**需要登录**的 GET 路由，并把查询参数原样传给上述函数；参数校验失败（ValueError 子类）返回 400，行情读取失败返回 503。页面请求不会触发行情抓取。
- 股票池是 `modules.overnight.latest_universe.load(root)` 给出的**当前**沪深主板非 ST 名单；不是历史时点 PIT 池，不含创业板、科创板、北交所及当前 ST/退市股票。返回中带池的 `updated_at`，使用当前池做历史筛选存在幸存者与资格信息偏差。
- 行情根目录只读：不会创建、迁移或写入行情目录，不使用会 `mkdir` 的 `Manifest`。1分钟数据来自独立的近期采集归档，不是长期全市场历史。

## 端点与参数

### `GET /api/stocks`（列表）

支持查询参数：

| 参数 | 取值 / 说明 |
|---|---|
| `q` | 代码或名称子串；代码匹配会忽略空格与点号 |
| `board` | `all`｜`sh`｜`sz`，默认 `all` |
| `frequency` | `all`｜`d`｜`w`｜`m`｜`15`｜`5`｜`1`，默认 `all`；仅用于 `coverage` 过滤 |
| `coverage` | `all`｜`available`｜`missing`｜`partial`，默认 `all` |
| `ipo_from` / `ipo_to` | `YYYY-MM-DD`，按上市日期过滤，区间颠倒会报错 |
| `include_metrics` | `0`｜`1`（或 true/false）；默认关闭 |
| `price_from` / `price_to` | 最新价区间，单位元，范围 0..100000 |
| `market_cap_from` / `market_cap_to` | 流通市值估算区间，单位亿元，范围 0..100000 |
| `volume_from` / `volume_to` | 成交量区间，单位**万股**，范围 0..1e8 |
| `volume_ratio_from` / `volume_ratio_to` | 量比区间，单位倍，范围 0..100000 |
| `turnover_from` / `turnover_to` | 换手率区间，单位 %，范围 0..10000 |
| `page` / `page_size` | 页码从 1 起；每页默认 30，最大 500 |

筛选先于分页。默认列表只查 `manifest.sqlite` 元数据与分区计数，加上近期1分钟索引 `index.json`，不打开成千上万个 gzip 分区。

返回结构：

```
{
  "items": [{
    "code": "sh.600000",
    "name": "...",
    "board": "sh-main" | "sz-main",
    "ipo_date": "YYYY-MM-DD" | null,
    "updated_at": "..." | null,
    "coverage": {"d": {"rows", "from", "to", "status"}, ..., "1": {...}},
    "metrics": {...} | null
  }],
  "total": N, "page": 1, "page_size": 30,
  "metrics_missing": N,
  "metrics_note": {...},
  "universe": {"mode": "latest", "updated_at": ..., "stocks": N, ...}
}
```

`coverage.status` 为 `available`｜`partial`｜`missing`；`metrics` 在 `include_metrics=1` 或启用了任意指标区间筛选时填充。指标字段与口径：

| 字段 | 含义 |
|---|---|
| `price` | 最新原始收盘价，元 |
| `market_cap` | 流通市值估算，亿元 = 收盘价 × 成交量 ÷ (换手率/100) ÷ 1e8；`market_cap_basis = "free_float_estimated"` |
| `volume` | 最新成交量，股；页面与区间筛选按万股展示 |
| `turnover` | 换手率，% |
| `volume_ratio` | 最新量 ÷ 前5个交易日均量；`volume_ratio_basis = "daily_5d_approximation"`，需连续6根可用日线 |

任何指标缺失时置 `null`，且**永不命中**已激活的区间筛选；`metrics_missing` 统计因指标缺失被排除的候选数。`include_metrics=1` 且无区间筛选时，只为当前页读取最新日线分区；一旦启用区间筛选，则先对全部元数据合格候选做一次带缓存的全量扫描再分页。缓存只在进程内，键含 manifest 的 mtime/size，并带 5 分钟 TTL；不会写回行情目录。缺失的行业等元数据不得虚构。

### `GET /api/stocks/detail?code=sh.600000`

返回 `{security:{code,name,board,ipo_date,updated_at}, coverage:{...}, universe:{...}}`。代码必须是沪深主板格式；不在当前池中的代码报错。

### `GET /api/stocks/bars?code=sh.600000&frequency=d&start=2020-01-01&end=2026-11-22&limit=500`

`frequency` 必填，取值 `d|w|m|15|5|1`。`limit` 默认 500、最大 2000；`start`/`end` 为可选 `YYYY-MM-DD`，颠倒会报错。返回：

```
{
  "code": "...", "name": "...", "frequency": "d",
  "adjustment": "raw",
  "bars": [{"time": "YYYY-MM-DD" | "YYYY-MM-DD HH:MM",
            "source": "...", "quality": "...",
            "open", "high", "low", "close", "volume", "amount"}],
  "coverage": {...}, "warnings": [], "source": "..."
}
```

- `d/w/m/15/5` 读取 `<行情根>/<frequency>/<code>/<year>.csv.gz`；`15/5` 的 `time` 是交易时段结束标签。`1` 读取近期1分钟归档（`index.json` + `bars/`），只覆盖一个较小的近期观察池，不是长期全市场历史。
- 全部为原始行情（`adjustflag=3` / `adjustment=raw`），按时间从旧到新，最多返回所选区间内最新的 `limit` 根。缺失日期和缺失成交额保持缺失，不补造、不拆分、不用当前报价回填历史。
- **2020 保留边界**：行情库仅保留 2020-01-01 起的数据。早于该日的 `start` 会被调整到 2020-01-01 并附加 warning；这是历史数据保留期，不表示“只选 2020 年后上市的股票”，上市日期过滤由 `ipo_from/ipo_to` 独立完成。
- 某周期无覆盖时返回空 `bars` 并写明 warning；无确定日期区间、区间为空或部分成交额缺失时也会在 `warnings` 中明确说明。分钟线来自多个供应商时提示分钟边界可能不同。

## 路径与安全

- 行情根由 `latest_universe.root_path(root)` 解析，SQLite 以 `mode=ro` 打开。近期1分钟根取 `AI_INVEST_COLLECT_ONE_ROOT`，缺省为 `/var/lib/ai-invest-intraday/recent-one`；测试可用可选参数覆盖。这些是标准部署路径，不是凭据。
- 所有路径访问都做目录内约束校验，拒绝越界；代码格式、日期、数值、区间、分页与 `limit` 均校验，非法参数由 `StockBrowserError`（ValueError 子类）映射为 HTTP 400。
- 只提供 GET 查询，不提供财务类 POST，不改变池、行情或账户数据。

## 前端入口

`/stocks` 提供 `stocks.html`，静态资源为 `/stocks.js`、`/stocks.css`，沿用公共 `theme.js` 与既有 `styles.css`。宿主负责已认证路由与导航入口。扩展时保留现有页面行为，不新增交易写操作。
