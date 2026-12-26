> 历史文档 · 2026-12-26 已下线 ETF 交易台。本页的盘前计划、盘中监控、复盘、成交登记、模型规则和旧存储说明已停用。现行功能见[模块结构](module-structure.md)。

# 交易数据库与迁移

实现日期：2026-11-11。生产主存储为SQLite，数据库路径`/var/lib/ai-invest-intraday/trading.sqlite3`，WAL日志，外键约束、20秒忙等待、完整事务提交。无需额外常驻数据库服务。服务器安装SQLite命令行用于运维；Python3.11内置驱动用于程序。

## DB层

`modules/etf_workspace/storage/`是唯一数据库实现边界：

- `contracts.py`：业务Repository协议。
- `repository.py`：SQLite连接、事务、迁移、规范化索引及业务读写；SQL留在storage边界内。
- `backup.py`：完整在线备份、恢复、清单轮换、容量预算及维护锁。
- `archive.py`：历史四表的不可变月库、清单切换、证据查询及完整性校验。
- `schema.py`：带中文表/字段说明的逻辑结构与版本。
- `schema.sql`：由结构定义生成的可审阅建表脚本，字段逐项注释。
- `__init__.py`：驱动工厂与业务存储入口。未实现驱动直接报错，不会悄悄改用文件。

未来切换PostgreSQL/MySQL，需要实现相同Repository协议、相应SQL/事务与并发锁机制，再替换工厂。不是仅改连接字符串；业务信号、账户和复盘代码不需要散落SQL或依赖SQLite连接。

## 表与精度

关键表：`plans`、`account_snapshots`、`holdings`、`positions`、`trade_fills`、`market_snapshots`、`evaluations`、`market_quotes`、`signals`、`news_items`、`analysis_runs`、`daily_reviews`、`event_journal`、`documents`。

`schema_comments`保存每张表及每个字段的中文说明，可以直接查询。SQLite不支持原生`COMMENT ON`，因此不能假称表结构自带数据库原生字段注释。DDL注释和可查询说明表同步生成。

金额、价格、佣金及净额保存为十进制文本，避免SQLite二进制浮点改变账本金额；数量为整数。统计评分和胜率允许浮点。

完整原始证据作为JSON字段保留，同时规范化关键索引字段。`documents`是原子业务快照，明细表提供结构化查询与核对；两者在一个数据库事务中写入。

## 一致性

- 已登记成交、当前T仓、完整状态及幂等请求结果同一事务提交。
- 账户快照与底仓版本同一事务提交；当前持仓/现金从确认快照加真实成交投影，不把信号当成交。
- 首次启动在一个事务中导入原JSON/JSONL文件，遇到损坏即整批回滚，保留源文件；重复启动不重复导入。
- 数据库启用后为权威存储，正常业务不再双写JSON。旧文件保留作迁移前备份，不代表最新状态。
- 数据库损坏、持仓索引与账本不一致时拒绝退回空仓或旧JSON。
- 规则版本、原始行情时间、盘口、触发/否决原因和消息来源保留，可用于逐日复盘和追溯。
- 密钥、SSH密码、网页密码不进入数据库；模型密钥只保留于服务器root600环境文件。

## 运维

服务器运维与服务统一使用 `/usr/bin/python3.11`。先进入 `/opt/ai-invest-intraday/current`，以 `ai-invest-monitor` 执行；默认 `python3` 3.6.8 不支持本项目存储模块。

```sh
/usr/bin/python3.11 modules/etf_workspace/trading_db_admin.py status --runtime /var/lib/ai-invest-intraday --config modules/etf_workspace/config/intraday_513310.json
/usr/bin/python3.11 modules/etf_workspace/trading_db_admin.py comments --runtime /var/lib/ai-invest-intraday --config modules/etf_workspace/config/intraday_513310.json
/usr/bin/python3.11 modules/etf_workspace/trading_db_admin.py backup --runtime /var/lib/ai-invest-intraday --config modules/etf_workspace/config/intraday_513310.json --destination /安全目录/交易备份.sqlite3
```

收盘复盘保存后使用SQLite在线备份API写入`runtime/backups/YYYY-MM-DD.sqlite3`；备份不依赖直接复制正在写入的WAL主文件。每日备份与发布备份默认合计只保留最新1份，迁移备份不参与轮换；数据库内历史信号和成交不删除。备份失败单独记录健康状态，不让已完成复盘丢失。

2026-12-11容量治理改造增加全局备份轮换、备份完整性与空间预检、每日容量健康记录。日备和成功发布均自动执行全局策略；`storage_admin rotate --keep-total N`可显式设置合计份数，不传保留参数默认为1份。只有显式使用`--keep-daily`或`--keep-release`才进入兼容的分类模式，未指定的另一类默认保留1份；总量参数不能与分类参数混用。全局模式仅整库校验需保留的最新副本，删除候选验证路径和文件指纹；最新副本损坏则全部不删，不回退旧副本后继续清理。

旧发布文件必须按精确文件名显式登记后才能进入候选，未知文件和迁移备份继续保护。自动轮换只管理`runtime/backups/`，不扫描任意服务器目录。本次用户已确认对交易库历史备份做一次性全范围整理，外部备份目录仍须单独盘点和复核；该说明不表示清理已经完成。

历史`market_snapshots`、`evaluations`、`market_quotes`、`event_journal`可按月迁入`runtime/archives/`，默认保留当前月及上月在线；所有实时业务写入继续使用主库原有事务。月库先持久化，之后主库同一事务登记清单并删除已校验流水；账本、成交、持仓、状态文档及信号留在主库。历史查询和显式导出会合并月库。月度归档和VACUUM尚未执行，物理缩库须单独安排停机窗口及空间预算。

归档后的完整备份由主SQLite文件、其`.manifests`目录和同级`archives/`共同组成。恢复请使用`modules/etf_workspace/storage_admin.py restore`到全新目录，不要仅复制主库。旧版无归档引用的自包含数据库备份仍支持恢复。详细方案、命令、维护窗口和回滚限制见[SQLite容量治理与历史归档方案](sqlite-capacity-archive-plan.md)。

切回旧文件版本前先停止写入进程，使用`export`命令从数据库导出最新兼容JSON/JSONL，再切换程序版本；不能直接把迁移前旧文件当作当前账本。正常启动不会自动导出或丢弃数据库。


## 数据库丢失与恢复（2026-11-12修复）

成功初始化后在运行目录保存 `.trading-db-required`（权限600）。此标记存在时，即使数据库文件丢失，也不允许读取旧JSON、创建空库或重新迁移。常规数据库连接使用SQLite `mode=rw`，文件消失后连接直接失败。生产服务另设 `TRADING_DB_REQUIRE_EXISTING=1`，运行目录整体缺失时同样拒绝初始化。
恢复时先停止Web、监控及分析/复盘任务，再由管理员将经完整性检查的在线备份恢复到 `trading.sqlite3`，保留标记，确认属主 `ai-invest-monitor`、权限600和数据库状态后启动服务。不要删除标记来绕过保护，也不要恢复迁移前JSON冒充最新账本。整体目录恢复时应一起恢复标记；服务环境变量是第二道防线。
成交保存前统一校验拟提交账本的账户投影，适用于页面、CLI和监控状态写入；负现金、负持仓或账户外标的会被拒绝，状态及幂等记录均不入库。若已发生的真实成交与档案不符，应先核对实际现金/持仓，不能通过填写虚构回转来修正。
