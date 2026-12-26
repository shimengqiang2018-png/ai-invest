> 2026-12-26 起旧交易台、行情采集与动量模块下线。当前保留登录入口、DBP 策略台及对应巡检：覆盖 Web 登录入口、nginx、DBP 服务与账本、系统日志。原盘前计划、盘中监控、复盘、行情数据检查已停用。

# 持续生产巡检

`production-log-guard-v1`，每60秒运行一次独立巡检，不修改计划、成交和风控，不自动重启业务。
异常通过飞书群机器人报告，最多每轮一条汇总告警和一条汇总恢复，限制消息长度。

## 范围与阈值

| 检查 | 报告条件 |
| --- | --- |
| 登录服务、Nginx 状态 | 不正常运行持续60秒 |
| 自动重启 | NRestarts较上轮增加 |
| 程序异常 | 最近3分钟日志包含Traceback或明确异常类型，立即报告 |
| Web 5xx | 最近3分钟出现服务端5xx |
| 登录服务和公网 HTTPS | 本机 8766 和公网 `/healthz` 必须返回工作台身份。首页须有登录表单和入口脚本，匿名访问 `/workspace` 须以 302 跳回本站首页，`/dbp/` 须返回 DBP 登录页。持续失败 60 秒报告 |
| DBP | 独立检查 8767 纸面服务、提醒进程、定时器、预取与交易日各阶段、账本、结算和日备份，具体规则见 `modules/etf_workspace/dbp/production_checks.py` |
| DBP 数据盘 | 使用率达 85% 且持续 60 秒，95% 升级为严重告警 |
| 飞书配置 | 配置缺失或无法读取时，本机健康记录标记异常 |

公网检查不携带用户凭据，不跟随重定向。一般故障每 30 分钟最多重复提醒一次。DBP 持续故障单独去重。连续两分钟未再次出现后报告恢复，发送失败保留待重试状态。

## 部署与权限

独立运维目录 `/opt/ai-invest-ops/current` 指向 `/opt/ai-invest-ops/releases/<版本>`。
其中 `production_log_guard.py`来自仓库 `tools/production_log_guard.py`，
飞书发送使用业务发布目录中的 `tools/feishu_notify.py` 和 `tools/notification_config.py`，测试放于 `tests/test_production_log_guard.py`。
业务服务继续使用 `/opt/ai-invest-intraday/current`，部署巡检不切换或重启交易服务。

unit和timer源文件在 `config/systemd/ai-invest-production-guard.*`，安装位置 `/etc/systemd/system/`。
巡检和 DBP 提醒、定时任务兼容原 `/etc/ai-invest-intraday.env`，并支持在 `/etc/ai-invest-notifications.env` 单独保存 `FEISHU_WEBHOOK_URL`、可选的 `FEISHU_SIGN_SECRET` 和 `FEISHU_MESSAGE_FORMAT`。两个文件均为可选加载，后者覆盖前者的同名值。DBP 另有独立环境文件。发布不移动或删除凭据。飞书提醒进程仍要求有效的通知配置。
进程启动阶段以root只读系统服务和journal，随后永久移除附加组并切换为ai-invest-monitor；
数据库、去重状态和网络通知均以该非root账号处理。代码目录root所有、业务账号只读。

日志不保存原始异常文本，只保留服务名、异常类型及计数，避免泄露日志中的凭据。
DBP 账本只读检查，巡检不创建业务库。

## 持久化与可观测性

- 本机健康文档 `/var/lib/ai-invest-ops/health/production-monitor.json`，包含巡检时刻、服务状态、问题、持续时间和通知状态。
- 通知／恢复审计：`/var/lib/ai-invest-ops/health/production-monitor-events/<event_id>.json`。
- 运维备用去重状态：`/var/lib/ai-invest-ops/guard-state.json`，ai-invest-monitor所有、0600。
- 健康文档写入失败时，待回补事件保留在运维状态文件。旧运行目录中的历史文档保留。
- 执行日志：`journalctl -u ai-invest-production-guard.service`。
- 定时器：`systemctl list-timers ai-invest-production-guard.timer --all`。

### 按天文件日志

所有业务服务同时写入 `/data/log/ai-invest/<service>-YYYY-MM-DD.log`，按北京时间
自然日分割，每个服务只保留最近 3 个日期文件。目录由
`config/systemd/ai-invest-logs.conf` 创建，属主为 `ai-invest-monitor`；
systemd 单元通过 `AI_INVEST_LOG_ROOT` 和 `ReadWritePaths` 放行该目录。

```sh
ls -lh /data/log/ai-invest
tail -n 50 /data/log/ai-invest/production-guard-$(TZ=Asia/Shanghai date +%F).log
# 仅预览将被清理的文件
cd /opt/ai-invest-intraday/current
python3 -m tools.service_logging --root /data/log/ai-invest --keep-days 3
# 实际删除超过 3 天的日期文件
python3 -m tools.service_logging --root /data/log/ai-invest --keep-days 3 --apply
```

服务器首次启用或调整权限时，以 root 执行
`scripts/configure-service-logging.sh`；加 `--apply` 才会清理旧日期文件，
加 `--vacuum-journal` 才会额外收缩 journald 到 3 天，加 `--restart` 才会重启
登录服务与 DBP 页面服务。文件日志写盘失败时进程自动退回 stderr，不阻塞业务。

```sh
systemctl status ai-invest-production-guard.timer
systemctl start ai-invest-production-guard.service
journalctl -u ai-invest-production-guard.service -n 30 --no-pager
# 停止持续巡检
systemctl disable --now ai-invest-production-guard.timer
```

系统仅部署在被检查的服务器本机。整机停机或出网完全中断时，无法从本机发出飞书通知；
该情形需另设外部探活才能覆盖。该限制不影响本机日志、应用停滞和数据质量持续巡检。
