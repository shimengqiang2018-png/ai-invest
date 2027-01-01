# DBP 模块与部署

线上只保留 DBP 策略台、登录入口及其运维入口。业务代码在 `modules/etf_workspace/dbp/`；`modules/etf_workspace/etf_session_notices.py` 是 DBP 复用的基金公告核对代码；`modules/etf_workspace/research/` 是历史研究证据。底层动量计算方式保留在 `tools/momentum_calcs.py`，不参与线上服务。

| 服务 | 内容 |
| --- | --- |
| `ai-invest-web.service` | 登录入口与策略总览（127.0.0.1:8766） |
| `ai-invest-dbp-web.service` | DBP 策略台页面与 API（127.0.0.1:8767） |
| `ai-invest-dbp-alerts.service` | DBP 纸面事件提醒 |
| `ai-invest-dbp-prefetch/plan/open/followup/close.timer` | DBP 盘前、开盘、跟进与收盘任务 |
| `ai-invest-dbp-audit.timer`、`ai-invest-dbp-shadow.timer` | 收盘独立复核、阶段 B 只读影子差异报告 |
| `ai-invest-production-guard.timer`、nginx、`ai-invest-web-tls.timer` | DBP 巡检、反向代理与 HTTPS 证书 |

原 ETF 交易台、股票数据页、主板行情采集服务和 ETF 动量轮动模块已于 2026-12-26 下线；登录入口与只含 DBP 的策略总览保留。旧的已安装 unit 在发布时停止并禁用。

`tools/` 保留跨模块行情、交易日历、通知、财务校验、日志和通用研究工具。新的业务逻辑应进入所属模块，不再集中堆放于 `tools/`。跨模块调用使用完整Python包名；不提供旧 `tools.*` 业务导入别名。脚本路径迁移清单为 `modules/path-migrations.json`。

## 数据归属

- ETF 交易台、股票数据采集、ETF 动量轮动模块及网格交易已于 2026-12-26 下线；历史研究、报告、旧运行库和旧缓存保留不删，不再由新代码写入。
- DBP 纸面账户独立存放在 `/var/lib/ai-invest-dbp/dbp.sqlite3`，行情由 DBP 自行获取。收盘任务保留 `ETF_DBP_DAILY_BACKUP=1`，按日归档并验证恢复。
- 只读影子报告写入独立的 `/var/lib/ai-invest-dbp-shadow/YYYY-MM-DD/report.json`（由 `ai-invest-dbp-shadow.timer` 每交易日 15:45 触发），只以 `mode=ro` 读取账本，不写账本、不报单、不发业务通知；报告含失败原因、未解释差异与执行诊断。
- 两个入口共用 `/etc/ai-invest-web.env`。DBP 通过本机 8766 端口完成登录、校验和退出。共享模式只接受根路径的 `intraday_session`。升级前只有 `dbp_session` 的用户需重新登录一次。独立开发模式仍可使用局部会话。
- 保留 `/var/lib/ai-invest-intraday/auth/revoked/` 或登录服务原 `--runtime` 下的撤销记录。旧环境文件仍可能提供飞书配置，勿随旧任务删除。巡检输出和通知配置见[生产巡检](production-log-monitor.md)。
- 公共原始行情 `data/market-history/`、生产 `/var/lib/ai-invest-market-history/`，以及既有 `research/` 与日期化研究输入作为历史证据保留，不重算、不删除。
- 缓存、运行库、凭据和本机日志不提交Git。所有生产环境文件仍在 `/etc/ai-invest-*.env`。

## DBP 停复牌证据

- 支持 159941、513100、513500。每次核对实时公告列表、公告编号、正文代码、明确生效日及复牌时间、09:25 前发布时间。仅涉及“修订基金合同”的无关标题不阻断停牌公告，含糊更正或涉及停复牌的变更仍拦截。
- 仅当东财明确返回空证券列表时，另从广发基金或上交所按日期和标题获取官方 PDF，校验唯一交易代码，规范化空白及 Unicode 后全文必须与东财一致。代码冲突和证据缺失不得用备用来源覆盖。PDF 在有资源限制的独立进程中读取。生产使用只读文件 `/opt/ai-invest-dbp-deps/pypdf-7.4.2-py3-none-any.whl`，校验值见 `strategy/issuer.py`。本地可在虚拟环境安装 `pypdf==7.4.2`。缺少解析器时该验证分支拒绝通过。
- 公告检查记录、原始列表和正文、独立 PDF 保存在运行目录 `notice-evidence/YYYY-MM-DD/`，纳入对应日备份。08:38 起巡检提示持仓预取失败。计划涉及的公告核验失败时不提交决策和检查点，08:55 的计划任务可重试。无当日候选与获取失败分开记录。巡检同时显示已到期缺失窗口和分钟检查状态。
- 已持仓且目标完全不变、无申报和成交、两次盘中窗口均缺失、竞价缺口仅涉及支持的标的时，15:10 可以重新获取公告并尝试只估值。要求盘前已发布的有效公告、完整分钟数据、停牌期间前收零量、复牌后成交和收盘价核对。只在收盘记录中保存补验依据，不修改原决策、不补单、不补实时检查、不计完整日。失败交由 15:25 重试，证据不足保留人工复核。原有回撤熔断、人工暂停和未结账务准入检查继续生效。

## DBP 分钟行情与收盘复核

- `ETF_DBP_SOURCE_ORDER` 决定允许使用的行情源及日线顺序。生产的 `/etc/ai-invest-dbp.env` 另设 `ETF_DBP_MINUTE_SOURCE_ORDER=tencent,tdx,sina`，只调整已启用的分钟数据源顺序。未设置时沿用原有策略。开盘后优先沿用该标的最近已通过校验的来源。腾讯单个接口数据滞后时先尝试其他接口，不跨接口拼接分钟记录。
- 通达信 13:00 标记只有在存在 11:30 且能证明重复时才忽略。缺少 11:30 仍拒收，日志记录异常标记的前序时间、价格和成交量。跨源比较先独立核对 09:31 是否仅差实采竞价量，保留其余分钟差异。
- 只有收盘阶段可自动复核 09:33 至 10:32 的相邻分钟成交量归属差异。每对分钟须总量不变、第二分钟价格相同，第一分钟价差不超过原价的 0.05%。两版逐笔模拟申报和成交、阶段峰值及最大回撤必须相同，分钟净值差额不得超过盘前净值的 0.01%。任何补单机会、既有异常或熔断都不能凭该规则放行。差异超限、缺少依据或回放不一致时保留人工复核。
- 自动复核只记录在收盘窗口和审计事件的 `minute_review`。不改写早先的价格或成交，不增加完整验证天数。策略台和巡检区分已复核与待处理。人工复核仍使用 `scheduler --ack-revision`，提交复核日、复核人、依据及原始收盘记录摘要。切勿直接修改风控表。

## 测试与清理

完整回归命令保持 `python3 -m unittest discover -s tests`；公共测试通过 `tests/test_business_modules.py` 汇总模块测试。DBP 测试在 `modules/etf_workspace/dbp/tests/`；历史研究测试随 `research/` 代码保留。

## 生产发布

在服务器以root运行 `python3 scripts/deploy-production.py --commit <完整提交哈希>`，脚本从GitHub拉取指定提交到独立发布目录，先运行隔离回归，再备份 DBP 账本、更新实际安装 unit 中的路径、原子切换 `current` 并验证服务。登录 unit 缺失时按模板安装，已有 unit 迁移旧路径、参数和依赖，保留本机加固、日志及运行目录。发布会启用并启动登录服务，停用旧任务，包括尾盘 prepare、snapshot、signal、result 四组 service 和 timer。仅在工作日08:15前或16:10后的维护窗口执行，并在切换前再次检查窗口与定时任务状态。

发布测试使用独立systemd挂载命名空间，对生产运行库、行情档案和凭据不可见。发布证据与原配置副本保存在 `/var/backups/ai-invest/modules-<提交>-<时刻>/`，DBP 发布备份与日备份分别保存在 `/var/lib/ai-invest-dbp/backups/release-*` 和 `daily-*`。

切换期间暂停原本运行的证书定时器，确认续期任务空闲，结束后恢复定时器原状态。发布将本站 Nginx 配置与 `config/intraday_web_nginx.conf` 同步。通过 `nginx -t` 和本机服务身份检查后，配置有变化时重载 Nginx，再按巡检规则验证 HTTPS 路由。切换失败时恢复版本链接、unit、巡检脚本和站点配置，分别恢复原运行状态及开机启用状态。回滚不覆盖数据库。
