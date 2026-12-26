# DBP 模块与部署

线上只保留 DBP 策略台、登录入口及其运维入口。业务代码在 `modules/etf_workspace/dbp/`；`modules/etf_workspace/etf_session_notices.py` 是 DBP 复用的基金公告核对代码；`modules/etf_workspace/research/` 是历史研究证据。底层动量计算方式保留在 `tools/momentum_calcs.py`，不参与线上服务。

| 服务 | 内容 |
| --- | --- |
| `ai-invest-web.service` | 登录入口与策略总览（127.0.0.1:8766） |
| `ai-invest-dbp-web.service` | DBP 策略台页面与 API（127.0.0.1:8767） |
| `ai-invest-dbp-alerts.service` | DBP 纸面事件提醒 |
| `ai-invest-dbp-prefetch/plan/open/followup/close.timer` | DBP 盘前、开盘、跟进与收盘任务 |
| `ai-invest-production-guard.timer`、nginx、`ai-invest-web-tls.timer` | DBP 巡检、反向代理与 HTTPS 证书 |

原 ETF 交易台、股票数据页、主板行情采集服务和 ETF 动量轮动模块已于 2026-12-26 下线；登录入口与只含 DBP 的策略总览保留。旧的已安装 unit 在发布时停止并禁用。

`tools/` 保留跨模块行情、交易日历、通知、财务校验、日志和通用研究工具。新的业务逻辑应进入所属模块，不再集中堆放于 `tools/`。跨模块调用使用完整Python包名；不提供旧 `tools.*` 业务导入别名。脚本路径迁移清单为 `modules/path-migrations.json`。

## 数据归属

- ETF 交易台、股票数据采集、ETF 动量轮动模块及网格交易已于 2026-12-26 下线；历史研究、报告、旧运行库和旧缓存保留不删，不再由新代码写入。
- DBP 与登录入口共用工作台会话，数据库独立；生产库为 `/var/lib/ai-invest-dbp/dbp.sqlite3`，不新建或迁移账户数据。
- 公共原始行情 `data/market-history/`、生产 `/var/lib/ai-invest-market-history/`，以及既有 `research/` 与日期化研究输入作为历史证据保留，不重算、不删除。
- 缓存、运行库、凭据和本机日志不提交Git。所有生产环境文件仍在 `/etc/ai-invest-*.env`。

## 测试与清理

完整回归命令保持 `python3 -m unittest discover -s tests`；公共测试通过 `tests/test_business_modules.py` 汇总模块测试。DBP 测试在 `modules/etf_workspace/dbp/tests/`；历史研究测试随 `research/` 代码保留。

## 生产发布

在服务器以root运行 `python3 scripts/deploy-production.py --commit <完整提交哈希>`，脚本从GitHub拉取指定提交到独立发布目录，先运行隔离回归，再备份 DBP 账本、更新实际安装 unit 中的路径、原子切换 `current` 并验证服务。生产路径、环境配置与 timer 时刻保持不变。仅在工作日08:15前或16:10后的维护窗口执行，并在切换前再次检查窗口与定时任务状态。

发布测试使用独立systemd挂载命名空间，对生产运行库、行情档案和凭据不可见。发布证据和私有账本备份保存在 `/var/backups/ai-invest/modules-<提交>-<时刻>/`。切换失败恢复代码、unit和原活动服务；不自动覆盖数据库，避免抹除新成交。
