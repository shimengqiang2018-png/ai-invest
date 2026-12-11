# 服务器存储清理与验收记录（2026-12-11）

执行与验收时间：2026-12-11 13:35:49（北京时间）。范围是一次性的系统日志、包缓存、行情部署备份与交易服务旧发布版本清理。容量按文件系统已分配空间统计，MiB/GiB 为二进制单位。本文记录当次已执行并验收的结果，不重新声称本轮做过新的生产检查；早前已跟踪的验收文档保持其历史事实不变。下文路径为合法标准运维位置，用于后续操作定位，不作为敏感信息处理。

## 结果概览

磁盘使用率由 54% 降至 51%，可用空间 18.41 GiB（19,772,686,336 bytes），相对清理前净增加 1.26 GiB。净变化包含期间正常业务写入，目录差额与 `df` 净变化不强求逐字节一致。

| 对象 | 清理前 | 清理后 | 目录减少 |
|---|---:|---:|---:|
| 系统日志 | 1064.05 MiB | 432.04 MiB | 632.02 MiB |
| 包下载缓存 | 228.98 MiB | 5.05 MiB | 223.93 MiB |
| 行情部署/诊断备份 | 435.91 MiB | 244.70 MiB | 191.22 MiB |
| 交易服务发布版本 | 283.58 MiB | 38.15 MiB | 245.43 MiB |

## 已完成的四项操作

1. **journald 持久容量上限**：新增 `/etc/systemd/journald.conf.d/90-ai-invest-capacity.conf`，生效配置 `SystemMaxUse=512M`、`SystemMaxFileSize=64M`、`SystemKeepFree=2G`。只重启 journald；rotate 后按 512M vacuum，未按三天等时间条件截断。近期 journal 可读，当前占用约 432.0M；配置持续约束后续日志增长，活跃文件粒度会影响观察值。
2. **包缓存**：确认没有 dnf/yum/rpm/packagekit 事务进程后执行 `dnf clean all`，删除 47 个缓存文件，保留约 5.05MiB 正常残留；未卸载任何系统软件包。后续安装/升级仍可能重新生成缓存，未设置高频清理任务。
3. **行情部署备份**：只删除 `20261202-incremental-optimization/{seed,legacy,optimized}` 三套隔离性能测试副本，释放 191.22 MiB。同级的 `code` 回滚实现保留；月线/缺口修复前的原始行情、源端响应、历史 manifest 与其他诊断材料均保留；未删除备份父目录。剩余约 244.70MiB 有已核对用途。
4. **旧发布版本**：使用只读预览 + 显式 apply 的清理脚本，持现有 deploy 锁，核对 current、上次健康发布记录、精确 71 个候选的 dev/inode/mtime/allocated 指纹、进程/服务/cron/文本与软链接引用，拒绝链接、挂载与跨盘，删除前再次核查；实际删除 71 个旧目录，释放 245.43 MiB。保留 `modules-3e735d4afa3e-101639` 与 `modules-be5bc0a54691-130336`，其中 `modules-be5bc0a54691-130336` 为当时当前版本，`modules-3e735d4afa3e-101639` 为已健康运行的前版。

清理采用经独立复核的冻结脚本快照；执行结果以当次验收记录和最终状态为准。业务应用代码未改，因此未重复跑全仓测试。

## 生产验收

- nginx、web、intraday、live-quotes 均 active，健康接口返回 ok。
- 原发布前活动的业务定时器保持 active，production guard 与行情采集 timer active；`ai-invest-market-history-backfill.service` 为 inactive，本轮未启动或停止它，不称其为持续运行服务。
- 账户快照、持仓、成交、计划与活动策略散列与 13:14 恢复验收基准完全一致；交易数据库备份仍合计 **1 份**，位于 `/var/lib/ai-invest-intraday/backups/`。
- 当前 release 软链接未变，上一版本目录存在；71 个候选全部消失，无删除失败，post-check 通过。
- 正式行情目录、SQLite 主库与账本、swap 未删除或重排。
- 最终状态记录的位置包括：`/var/log/journal`、`/var/cache/dnf`、`/opt/ai-invest-market-history/backups`、`/opt/ai-invest-intraday/releases`，以及 `/var/lib/ai-invest-intraday/backups/` 下的单份数据库备份。

## 未执行与后续

- 流水**月度归档与 VACUUM 未执行**，仍属后续独立任务；本次不得描述为已完成。
- 旧发布目录清理是一次性审核执行，未接入未来每次发布的自动轮换。后续若继续保持两版，须用更新后的候选、current 与前版信息重新预览核查，不能直接重跑这份历史指纹清单。
- journal 容量限制已持久生效；包缓存与行情备份的清理不是周期性定时任务。
