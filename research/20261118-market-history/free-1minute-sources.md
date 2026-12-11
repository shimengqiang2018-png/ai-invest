# 免费1分钟历史数据调查

> 历史文字归档：保留原观察日期和结论，不代表当前数据覆盖、容量或生产策略。原始探针、行情、机器可读结果 JSON、输入散列记录与运行日志保留在本地资料中，未随本文提交。当前维护入口见 [行情说明](../../docs/ashare-market-history.md) 和 [存储运维记录](../../docs/storage-operations-20261211.md)。

核查截止：2026-11-18（北京时间）。目标：2018-01-01至今，沪深主板历史当日非ST，包含退市前有效样本。

当前未核实到可以无账号、免费、稳定批量下载目标全区间全部股票1分钟OHLCV+成交额的数据源。此为本轮检索结果，不代表所有来源都不存在。

| 来源 | 核查结果 | 对当前任务的缺口 |
|---|---|---|
| BaoStock官方接口/安装版0.9.4 | 文档周期d/w/m/5/15/30/60；正进行2018真实样本与frequency=1错误探针 | 不支持1分钟，5分钟不能拆成1分钟 |
| 东方财富公开分钟行情 | 作为近端采集候选，具体返回起止日期需实测并逐日记覆盖 | 没有2018至今全量覆盖证明 |
| 通达信终端/协议 | 官方说明可下载分钟线；量化后台TdxAiData需要付费订阅 | 未发现官方免费全历史1分钟批量归档承诺；分时price/avg/vol不是OHLCV，不能冒充1分钟K线 |
| aitech17/A_history | 作者称网盘含2005-2021分钟和tick；仓库本身只有说明，无可核对数据清单 | 尚未下载验证，2022至今缺口、授权和股票覆盖未知；不能作为已可用数据 |

来源：
- https://www.baostock.com/baostock/index.php/Python_API文档
- https://help.tdx.com.cn/quant/docs/markdown/mindoc-1cfsjkbf8f3is/mindoc-1d00kk3jsibbc.html
- https://akshare.akfamily.xyz/data/stock/stock.html
- https://github.com/aitech17/A_history

处理：优先下载BaoStock支持的五周期；1分钟单独记录缺口，预留标准OHLCV+amount导入方式，未来有来源后再补齐。隔夜策略的14:31至14:50逐分钟VWAP和09:35后出场路径依赖1分钟，不能拿5/15分钟代替而声称已完成原策略回测。历史行业与价格限制还需独立PIT来源，行情库不等同完整时点股票池。
