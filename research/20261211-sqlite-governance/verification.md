# SQLite 容量治理与月度归档验收

日期：2026-12-11（上海）。状态：本地开发、集成和验收完成；未 SSH 到生产，未部署、清理或归档服务器数据，未提交或推送 Git。

## 分工与交付

- Claude Code：备份/恢复、完整副本验证、容量预算、独占维护锁、分类轮换、旧发布名单持久登记及相应测试。
- WorkBuddy（CodeBuddy CLI）：四张历史表月度归档、不可变月库与主库清单、历史查询/导出/证据关联及相应测试。
- Codex：具体方案、边界和验收条件；逐轮复查；存储工厂、日备、每日容量健康、管理 CLI、发布脚本集成；跨开发者恢复/并发/故障测试；前置空间保护及最终独立验证。
- 各轮异步任务标识、状态、过程日志和结果保存在本目录 `agents/`。所有外部任务均已完成。WorkBuddy 的无交互 Bash 权限阻止了它自行运行测试；以下结果由 Codex 直接执行验证，不采用其未运行的测试声明。

## 最终验证

| 验证 | 命令/依据 | 结果 |
|---|---|---|
| 全仓回归 | `AI_INVEST_RUN_MYSQL_TESTS=0 python3 -m unittest discover -s tests` | 1,343 项，9 项跳过，其余通过；见 `final-tests.log` |
| 最终归档与集成复验 | `python3 -m unittest modules.etf_workspace.tests.test_storage_archive modules.etf_workspace.tests.test_storage_governance_integration` | 47 项通过；见 `final-storage-checks.log` |
| 有界内存与内容校验 | `python3 research/20261211-sqlite-governance/verify_large_archive.py` | 20,000 条，每条含 2,048 字节证据，batch=128；逐行总摘要一致，归档校验通过 |
| 内存实测 | `large-archive-check.json` | Python 分配峰值 2,309,190 字节；进程峰值 RSS 43,315,200 字节（仅本机临时库样本） |
| Python 语法 | `py_compile` 检查备份、归档、repository、管理 CLI、复盘、发布脚本 | 通过 |
| Codex 兼容产物 | `python3 scripts/sync-codex-skills.py --check` | 21 个包一致；未改技能源码或生成产物 |
| 已跟踪文件差异检查 | `git diff --check` | 通过 |

关键验收覆盖：

- 日备/发布独立保留，新旧发布共用三份额度；显式旧发布登记持久化，后续默认轮换生效；未知/迁移/损坏/链接保护；候选和保留副本身份变化拒绝应用旧清单。
- 校验主库身份、初始化完成标记、完整性、外键及全部月库引用；新备份失败保留旧副本；完整备份恢复到新目录，历史价格字符串精度保留。
- 保留期、非法月份与非法日历日期、四表逐行保留、账本/状态/信号不变、报价外键、迟到记录合并、重复执行、跨月最新 N 条和全字段冲突拒绝。
- 月库发布后主库提交前故障回滚；维护锁跨线程互斥；读者取得主库快照后并发完成归档，读者仍读到一致历史。
- 低空间在复制月库、创建月库文件之前拒绝；目录持久化失败不覆盖旧备份；每日容量观测失败与已完成复盘隔离。

## 使用与边界

具体设计、首轮操作顺序、命令和回滚约束见 `docs/sqlite-capacity-archive-plan.md`；管理入口为 `modules/etf_workspace/storage_admin.py`。

- 保持 SQLite WAL 和既有单主库业务事务；不改变策略、账户、成交、行情采样或 5/15 分钟行情目录。
- 月库在本机保存，完整备份含主库、相应 `.manifests` 和同级 `archives/`。本次没有建立异地备份或验证服务器性能。
- 默认保留当前月和上月在线，可显式设置 `--keep-months 1`；当前月不能归档。
- 归档不自动 VACUUM，也不自动删除旧代/孤立月库；不能把逻辑删除等同于已经回收物理磁盘空间。物理压缩另需维护窗口与空间预算。
- 首次生产归档前应停写、制作完整备份并演练恢复；归档后不能只切回不认识月库的旧代码。
- 并行出现的 `AGENTS.md` 变更保留，不归入本次实现；原有研究报告和未跟踪数据未清理。
