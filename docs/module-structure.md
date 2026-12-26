# 业务模块与部署

三个业务模块统一位于 `modules/`。模块拥有自己的代码、配置、静态资源、测试和本地数据；公共基础设施保留在 `tools/`。既有网页 URL、策略规则和生产数据路径保持兼容。

| 模块 | 内容 | 入口 |
| --- | --- | --- |
| `modules/overnight/` | 股票浏览、主板行情采集与归档 | `python3 -m modules.overnight --help` |
| `modules/etf_workspace/` | ETF交易工作台、盘前计划、盘中监控、复盘、账户成交、SQLite存储、模型规则 | `python3 -m modules.etf_workspace.intraday_web --help` |
| `modules/etf_momentum/` | ETF动量轮动、选品、枚举回测、策略监测及其dashboard；保留在用网格功能 | `python3 -m modules.etf_momentum.momentum_signal --help` |

工作台的研究验证代码在 `modules/etf_workspace/research/`；数据库访问层在 `storage/`；模型规则快照在 `model-skills/`。动量Web服务在 `modules/etf_momentum/dashboard/`。各业务systemd模板在所属模块的 `config/systemd/`。

`tools/` 保留跨模块行情、交易日历、通知、财务校验、日志和通用研究工具。新的业务逻辑应进入所属模块，不再集中堆放于 `tools/`。跨模块调用使用完整Python包名；不提供旧 `tools.*` 业务导入别名。脚本路径迁移清单为 `modules/path-migrations.json`。

## 数据归属

- 动量模块原有4份已入库ETF元数据/回测资料移到 `modules/etf_momentum/data/`。新缓存默认写入该模块的 `data/cache/`；生产以 `AI_INVEST_MOMENTUM_CACHE_DIR` 指向 `/var/lib/ai-invest-intraday/etf-momentum/cache/`，缺失时可只读使用原 `data/cache/`；不删除旧缓存。动量数据库继续使用原配置，不新建或迁移MySQL账户数据。
- 工作台本地新运行目录为 `modules/etf_workspace/data/runtime/`；生产仍由参数指定 `/var/lib/ai-invest-intraday/`，权威库为 `trading.sqlite3`，不因目录重构新建空账户或切换策略。
- 主板行情本地数据库位于 `modules/overnight/data/`；已有 `data/overnight.sqlite3` 兼容读取。2026-12-26 已下线尾盘选股与结果通知，历史记录只保留在 `/var/lib/ai-invest-intraday/live-tail/`，观察采集目录及历史归档保持原位置。
- 公共原始行情 `data/market-history/`、生产 `/var/lib/ai-invest-market-history/`，以及既有 `research/` 与日期化研究输入均保留。它们是历史证据，不随代码迁移重算、删除或重写。
- 缓存、运行库、凭据和本机日志不提交Git。所有生产环境文件仍在 `/etc/ai-invest-*.env`。

## 测试与清理

完整回归命令保持 `python3 -m unittest discover -s tests`；公共测试通过 `tests/test_business_modules.py` 汇总各模块自己的测试。单模块可运行：

```sh
python3 -m unittest discover -s modules/overnight/tests -t .
python3 -m unittest discover -s modules/etf_workspace/tests -t .
python3 -m unittest discover -s modules/etf_momentum/tests -t .
python3 scripts/package-model-skills.py --check
node modules/etf_workspace/tests/check_intraday_chart.cjs
node modules/etf_workspace/tests/check_intraday_research.cjs
node modules/etf_workspace/tests/check_market_context.cjs
node modules/etf_workspace/tests/check_signal_review.cjs
```

测试fixture随所属模块迁移。只移除目录迁移后失效的裸模块fallback用例；缺失依赖、异常回执、覆盖率、风险和真实业务判断测试继续保留。无用的重复导入兜底已清理，仍在用的历史研究与升级管理入口保留。

## 生产发布

在服务器以root运行 `python3 scripts/deploy-production.py --commit <完整提交哈希>`，脚本从GitHub拉取指定提交到独立发布目录，先运行隔离回归，再备份业务库、更新实际安装unit中的路径、原子切换 `current` 并验证服务。生产路径、环境配置、timer时刻及既有策略不变。仅在工作日08:15前或16:10后的维护窗口执行，并在切换前再次检查窗口与定时任务状态。

发布测试使用独立systemd挂载命名空间，对生产运行库、行情档案和凭据不可见。发布证据和私有数据库备份保存在 `/var/backups/ai-invest/modules-<提交>-<时刻>/`。切换失败恢复代码、unit和原活动服务；不自动覆盖数据库，避免抹除新成交。

股票数据页使用独立行情归档，保留实时快照、1 分钟采集、5 分钟观察及盘后更新。
