# 持续生产巡检

`production-log-guard-v1`，每60秒运行一次独立巡检，不修改计划、成交和风控，不自动重启业务。
异常通过现有企业微信渠道报告，最多每轮一条汇总告警和一条汇总恢复，限制消息长度。

## 范围与阈值

| 检查 | 报告条件 |
| --- | --- |
| Web、盘中监控、Nginx状态 | 不正常运行持续60秒 |
| 自动重启 | NRestarts较上轮增加 |
| 程序异常 | 最近3分钟日志包含Traceback或明确异常类型，立即报告 |
| Web 5xx | 最近3分钟出现服务端5xx |
| 本机后端／公网HTTPS健康 | 检查失败持续60秒 |
| 盘前任务 | 交易日09:10后无当日完整计划 |
| 日内重规划任务 | 检查独立任务服务的失败结果和异常日志；正常等待数据不当作故障 |
| 盘后复盘 | 交易日15:20后未完成，持续120秒 |
| 数据库读写 | 无法读取业务证据或写入巡检健康记录，立即报告 |
| 监控停滞 | 交易时段采样年龄超过180秒，持续60秒 |
| 行情缺失／过期／K线不足 | 排除开盘09:55前及午休13:10前预热，持续300秒才报告；不擅自归因，可能为停牌或源延迟 |
| 磁盘 | 使用率达85%且持续60秒；95%升级critical |

401、404、公网探测、正常开盘预热、模型观望、价位未到、形态未确认、跳空失效等不当作程序故障。
数据告警依同一参照去重；不为消除告警而放宽实时条件。同一持续问题30分钟最多再次提醒一次，
连续两分钟未再检测到后报告恢复。短暂恢复会重新计算未发送数据异常的持续时间。
“恢复”仅表示巡检窗口恢复，不证明根因永久修复。发送失败不标记成功，下轮重试。

## 部署与权限

独立运维目录 `/opt/ai-invest-ops/current` 指向 `/opt/ai-invest-ops/releases/<版本>`。
其中 `production_log_guard.py`来自仓库 `tools/production_log_guard.py`，
`wecom_notify.py`为通知模块副本，测试放于 `tests/test_production_log_guard.py`。
业务服务继续使用 `/opt/ai-invest-intraday/current`，部署巡检不切换或重启交易服务。

unit和timer源文件在 `config/systemd/ai-invest-production-guard.*`，安装位置 `/etc/systemd/system/`。
通知沿用 `/etc/ai-invest-intraday.env`，不包含模型密钥配置，不打印环境文件。
进程启动阶段以root只读系统服务和journal，随后永久移除附加组并切换为ai-invest-monitor；
数据库、去重状态和网络通知均以该非root账号处理。代码目录root所有、业务账号只读。

日志不保存原始异常文本，只保留服务名、异常类型及计数，避免泄露日志中的凭据。
业务证据仅通过 `trading_storage` 读取，写入仅限health命名空间；禁止创建替代业务库。

## 持久化与可观测性

- 数据库健康文档：`health/production-monitor.json`，包含巡检时刻、服务状态、问题、持续时间和通知状态。
- 通知／恢复审计：`health/production-monitor-events/<event_id>.json`。
- 运维备用去重状态：`/var/lib/ai-invest-ops/guard-state.json`，ai-invest-monitor所有、0600。
- 数据库不可用时，告警状态和待回补审计保留于运维状态文件，数据库恢复后写回；不替代任何持仓、资金或信号数据。
- 执行日志：`journalctl -u ai-invest-production-guard.service`。
- 定时器：`systemctl list-timers ai-invest-production-guard.timer --all`。

```sh
systemctl status ai-invest-production-guard.timer
systemctl start ai-invest-production-guard.service
journalctl -u ai-invest-production-guard.service -n 30 --no-pager
# 停止持续巡检
systemctl disable --now ai-invest-production-guard.timer
```

系统仅部署在被检查的服务器本机。整机停机或出网完全中断时，无法从本机发出微信；
该情形需另设外部探活才能覆盖。该限制不影响本机日志、应用停滞和数据质量持续巡检。
