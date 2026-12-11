# SQLite 容量治理与历史归档方案

日期：2026-12-11。范围：ETF 工作台交易存储；保留 SQLite WAL，不改变策略、账户确认和成交语义。服务器容量采用本次对话提供的只读采集，开发验收不操作生产数据。

## 存储边界

- 所有业务写入仍在 trading.sqlite3 的单个事务内完成。账户、持仓、成交、计划、信号、状态文档、幂等状态永不由容量任务删除。
- 仅 market_snapshots、evaluations、market_quotes、event_journal 进入月度历史库；报价必须跟所属 evaluation 一起迁移。signals 保留 evaluation_id，可通过历史查询定位证据。
- 默认保留当前月和上一个月在线；更早月份可显式执行归档。无合法日期的流水保留在线并报告，不猜测归属。
- 不在本版修改 JSON 证据格式、采样频率、行情归档和策略规则。

## 第一阶段：备份与容量

- 在线备份 API 生成独占临时文件，quick_check/外键检查后原子发布，失败不覆盖旧备份，不提前删除保留副本。
- 每日备份保留 3 个有效日期副本；发布前备份保留 3 份。迁移备份、未知命名、目录和符号链接不自动删除。
- 旧发布快照仅按精确文件名显式登记。成功应用后登记在运行目录私有 `.backup-release-allowlist.json`；后续日备及发布自动沿用，与新发布快照共用三份额度。预览不登记，配置损坏拒绝静默跳过。
- 清理先预览精确文件清单，再显式 apply；应用时重新验证候选身份和保留副本完整性。日备与发布备份独立轮换；某类不足目标份数就保留其全部副本，不阻断另一类正常轮换。拒绝非法 keep、路径越界、源库作为目标和并发维护。
- 备份和归档在写入前检查可用空间，默认至少预留 1 GiB；备份另计主库以及所需归档副本大小。低空间失败须明确报告，不能破坏已有有效备份。
- 主库备份必须携带其目录中引用的不可变月库及校验清单，提供离线恢复到全新目录的方法；不能把有归档引用的主库单文件称作完整备份。

## 第二阶段：月度归档

- 使用不可变版本文件 archives/YYYY-MM-<唯一标识>.sqlite3，主库 db_metadata 的 history_archive:YYYY-MM 键记录 JSON 清单，至少包含 month、path（运行目录相对路径）、sha256、counts。旧代文件暂不自动删除，避免影响读者和旧备份。
- 月份按既有业务日期字段划分；候选评估使用 trade_date，报价通过 evaluation_id 关联。事件与快照取合法 ISO 日期前缀。非法日期留在线。
- 维护锁排除并发归档/备份清理。归档在主库 BEGIN IMMEDIATE 下取得固定集合，以有界批量流式复制，保留所有字段和原始 ID，完成行数/内容校验、完整性和外键检查。
- 月库先提交、fsync 并原子发布，fsync 目录，再在主库同一事务写清单、删报价/评估/快照/事件。主库不依赖跨库 WAL 原子性。任何失败回滚主库，已发布未引用文件仅为可核查的孤立文件。
- 再次归档相同月份时合并已归档数据和迟到的在线流水，主键去重，生成新版本后切换清单；相同 ID 不同内容应拒绝，不能静默覆盖证据。
- journal 和 export_legacy 读取同一主库事务快照中的在线记录与归档清单，合并主键去重并按稳定时间/ID排序，limit 是合并后的最新 N 条。归档缺失、损坏、路径越界应报错，不退回不完整历史。
- 普通日常状态查询不扫描全部月库。容量状态单独提供文件大小、空闲页、WAL、备份和归档占用及可回收空间估计。

## 验收与发布

- 备份失败、空间不足、无效保留参数、未知文件和链接保护、轮换边界、归档引用副本、离线恢复。
- 月界/保留期边界、报价外键、信号关联、账本与状态文档完全不变、重复归档、迟到记录、跨月 limit、导出完整性。
- 发布归档前/主库提交前故障注入、丢失月库、校验不符、并发读取、维护互斥、数值字符串精度保留。
- 使用临时库开展测试；不访问生产 runtime 和本地 data。审查通过后提供生产预览命令、维护窗口、恢复步骤。首次归档必须停止业务写入并先有完整可恢复备份。
- 删除流水只释放库内页面。物理压缩是独立维护操作，先预算额外空间，关闭所有连接后执行；本版不自动 VACUUM，不承诺主库立即缩到固定大小。
- 旧版代码不理解月库；启用归档后不可只切回旧代码。回滚须恢复完整备份或先完整导出，并核对后续真实成交，禁止覆盖新账本。

## 运维入口与首轮顺序

以下命令先在服务器切到 `/opt/ai-invest-intraday/current`，再以运行库属主 `ai-invest-monitor` 执行，例如 `runuser -u ai-invest-monitor -- /usr/bin/python3.11 -m modules.etf_workspace.storage_admin ...`。运维统一使用 `/usr/bin/python3.11`，与 systemd 服务一致；生产默认 `python3` 为 3.6.8，不能用于本项目存储模块，也不修改系统默认解释器。开发阶段只在临时库验证。`storage_admin` 不经过 PlanStore 初始化流程，不会把缺失数据库建成空库。

每日复盘备份和成功发布都会自动调用轮换。下面的 `rotate` 命令用于人工检查、存量清理及首次登记旧发布快照；预览不会持久登记，只有应用清单后才会让后续自动轮换沿用旧发布名单。

1. `/usr/bin/python3.11 -m modules.etf_workspace.storage_admin capacity --runtime /var/lib/ai-invest-intraday` 查看主库、WAL、备份、月库和剩余空间。
2. `/usr/bin/python3.11 -m modules.etf_workspace.storage_admin rotate --runtime /var/lib/ai-invest-intraday --plan /var/tmp/ai-invest-rotation-review.json` 生成私有清理清单；现存清单不会被覆盖。默认日备和新命名发布备份各保留 3 份。预览会检查纳入文件的完整性，大库可能耗时较长；只生成清单，不登记旧发布名单，也不删除备份。
3. 旧发布快照的实际命名为 `pre-...sqlite3` 等，默认属于保护项。检查用途后，可在**重新生成**的清单命令中用重复的 `--legacy-release 精确文件名` 纳入发布组。不使用通配符，不把迁移备份纳入；所有发布组候选（包括应保留的文件）都应列入，不能只列想删的文件。
4. 检查清单的 retain/delete/protected/errors、有效副本数和可回收字节。执行同样的 rotate 命令并加 `--apply`，使用同一清单、保留参数与旧文件白名单。任何身份或计划变化均重新预览。清理不访问账本表，也不删除月库。
5. 进入维护窗口，停止 Web、监控及可能写交易库的任务/定时器，并记录原活动状态；以业务用户创建 `/usr/bin/python3.11 -m modules.etf_workspace.storage_admin backup --runtime ... --destination /安全备份目录/首次归档前.sqlite3`。备份目录还包含主库对应的 `.manifests` 清单和 `archives/`，转存时一起带走。
6. 用 `/usr/bin/python3.11 -m modules.etf_workspace.storage_admin restore --backup /安全备份目录/首次归档前.sqlite3 --destination-runtime /新建的演练目录` 演练恢复，再检查数据库状态、账户/成交和历史证据。**同机备份不能防磁盘故障；首轮清理前应把至少一份完整备份转存到另一台机器或对象存储。**
7. `/usr/bin/python3.11 -m modules.etf_workspace.storage_admin archive --runtime ... --month YYYY-MM` 先预览；确认候选、空间预算和备份后加 `--apply`。默认仅归档早于上月的月份；若现有流水都在本月/上月，首轮没有可归档历史是正常结果，不声称能立即缩库。可显式用 `--keep-months 1` 仅保留当前月在线，当前月始终禁止归档。维护进程的 SQLite 临时目录应位于有足够空间的磁盘，不能使用受限 tmpfs；可先创建业务用户私有目录并通过进程环境 `SQLITE_TMPDIR=/var/lib/ai-invest-intraday/maintenance-tmp` 指定。
8. `/usr/bin/python3.11 -m modules.etf_workspace.storage_admin verify --runtime ...` 校验全部已登记月库，核对归档前后账户、成交、持仓和状态文档完全一致，验证历史查询后恢复原活动服务/定时器。归档后再制作一份完整备份并重复离线恢复演练。

发布脚本统一把新发布备份放入 `runtime/backups/release-YYYYMMDDTHHMMSS-<commit>.sqlite3`；发布日志仅保存该路径。成功发布后执行统一轮换；轮换失败记录错误并保留额外副本，不因此回滚已健康运行的代码。过去 `/var/backups/ai-invest/` 的副本和日志目录不会被新轮换自动删除，应单独盘点。

压缩主库和清理未被引用的历史代文件暂不自动执行。前者需独立停机窗口和空间预算，后者还需证明没有旧备份、读者或恢复流程引用。市场 5/15 分钟行情目录本版不改动。

每日复盘沿用既有调度，额外把容量观测写入 `health/storage-capacity.json`：磁盘余量、备份/月库/WAL占用、可复用页及告警。容量观测失败单独记录，仍尝试备份；备份失败沿用 `health/backup.json`，不撤销已完成的复盘。
