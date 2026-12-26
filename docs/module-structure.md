# 业务模块与部署

三个业务模块统一位于 `modules/`。模块拥有自己的代码、配置、静态资源、测试和本地数据；公共基础设施保留在 `tools/`。DBP 与股票数据的网页 URL、策略规则和生产数据路径保持兼容。

| 模块 | 内容 | 入口 |
| --- | --- | --- |
| `modules/overnight/` | 股票浏览、主板行情采集与归档 | `python3 -m modules.overnight --help` |
| `modules/etf_workspace/` | DBP 策略台、策略工作台登录与股票数据宿主；原 ETF 交易台已下线 | `python3 -m modules.etf_workspace.dbp.server --help` |
| `modules/etf_momentum/` | ETF动量轮动、选品、枚举回测、策略监测及其dashboard；保留在用网格功能 | `python3 -m modules.etf_momentum.momentum_signal --help` |

DBP 策略在 `modules/etf_workspace/dbp/`；策略工作台的登录、策略总览与股票数据宿主在 `modules/etf_workspace/intraday_web.py`。原 ETF 交易台的 `modules/etf_workspace/research/` 历史研究代码作为证据保留。动量Web服务在 `modules/etf_momentum/dashboard/`。各业务systemd模板在所属模块的 `config/systemd/`。

`tools/` 保留跨模块行情、交易日历、通知、财务校验、日志和通用研究工具。新的业务逻辑应进入所属模块，不再集中堆放于 `tools/`。跨模块调用使用完整Python包名；不提供旧 `tools.*` 业务导入别名。脚本路径迁移清单为 `modules/path-migrations.json`。

## 数据归属

- 动量模块原有4份已入库ETF元数据/回测资料移到 `modules/etf_momentum/data/`。新缓存默认写入该模块的 `data/cache/`；生产以 `AI_INVEST_MOMENTUM_CACHE_DIR` 指向 `/var/lib/ai-invest-intraday/etf-momentum/cache/`，缺失时可只读使用原 `data/cache/`；不删除旧缓存。动量数据库继续使用原配置，不新建或迁移MySQL账户数据。
- 策略工作台的本地运行目录为 `modules/etf_workspace/data/runtime/`；生产登录吊销记录仍在 `/var/lib/ai-invest-intraday/auth/`。DBP 生产库为 `/var/lib/ai-invest-dbp/dbp.sqlite3`，不新建或迁移账户数据。
- 2026-12-26 已下线 ETF 交易台及其盘前计划、盘中监控、复盘、账户成交、模型规则与 SQLite 业务存储；历史运行库和证据保留在 `/var/lib/ai-invest-intraday/` 供审计，不再由新代码写入。已安装的旧交易台 unit 在发布时停止并禁用。
- 主板行情本地数据库位于 `modules/overnight/data/`；已有 `data/overnight.sqlite3` 兼容读取。2026-12-26 已下线尾盘选股与结果通知，历史记录只保留在 `/var/lib/ai-invest-intraday/live-tail/`，观察采集目录及历史归档保持原位置。
- 公共原始行情 `data/market-history/`、生产 `/var/lib/ai-invest-market-history/`，以及既有 `research/` 与日期化研究输入均保留。它们是历史证据，不随代码迁移重算、删除或重写。
- 缓存、运行库、凭据和本机日志不提交Git。所有生产环境文件仍在 `/etc/ai-invest-*.env`。

## 测试与清理

完整回归命令保持 `python3 -m unittest discover -s tests`；公共测试通过 `tests/test_business_modules.py` 汇总各模块自己的测试。单模块可运行：

```sh
python3 -m unittest discover -s modules/overnight/tests -t .
python3 -m unittest discover -s modules/etf_workspace/tests -t .
python3 -m unittest discover -s modules/etf_momentum/tests -t .
```

测试 fixture 随所属模块迁移。DBP 测试在 `modules/etf_workspace/dbp/tests/`；历史研究测试随 `research/` 代码保留。

## 生产发布

在服务器以root运行 `python3 scripts/deploy-production.py --commit <完整提交哈希>`，脚本从GitHub拉取指定提交到独立发布目录，先运行隔离回归，再备份 DBP 账本、更新实际安装 unit 中的路径、原子切换 `current` 并验证服务。除已下线交易台外，生产路径、环境配置与 timer 时刻保持不变。仅在工作日08:15前或16:10后的维护窗口执行，并在切换前再次检查窗口与定时任务状态。

发布测试使用独立systemd挂载命名空间，对生产运行库、行情档案和凭据不可见。发布证据和私有账本备份保存在 `/var/backups/ai-invest/modules-<提交>-<时刻>/`。切换失败恢复代码、unit和原活动服务；不自动覆盖数据库，避免抹除新成交。

股票数据页使用独立行情归档，保留实时快照、1 分钟采集、5 分钟观察及盘后更新。
