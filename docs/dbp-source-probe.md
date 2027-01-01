# DBP 生产信号源验收

新增数据源、变更数据解析或调整切源顺序时，在生产服务器上使用 DBP 服务用户、服务环境和目标版本验证。开发机经过 VPN 的结果只用于排查。逐项核对主备来源，自动切源成功不能证明原来源可用。

## 手动检查

选择上一个境内交易日和所需美股交易日都已收盘、当日计划尚未生成的目标日。最好在境内开盘前检查，腾讯分时切换到新交易日后无法用该接口重取上个交易日的完整数据。示例中的日期要按检查日替换。先确认目标版本目录内包含探测脚本，核对与盘前服务一致的环境文件顺序。

```bash
systemd-run --quiet --pipe --wait --collect \
  -p User=ai-invest-monitor -p Group=ai-invest-monitor \
  -p WorkingDirectory=/opt/ai-invest-intraday/current \
  -p EnvironmentFile=/etc/ai-invest-web.env \
  -p EnvironmentFile=-/etc/ai-invest-intraday.env \
  -p EnvironmentFile=-/etc/ai-invest-notifications.env \
  -p EnvironmentFile=-/etc/ai-invest-dbp.env \
  -p ProtectSystem=strict -p ReadOnlyPaths=/var/lib/ai-invest-dbp \
  -p PrivateTmp=true -p NoNewPrivileges=true -p RuntimeMaxSec=240 \
  /usr/bin/python3.11 -B -u -m modules.etf_workspace.dbp.source_probe --day 2027-01-04
```

脚本从只读账本创建临时副本，使用空行情缓存，调用真实行情适配器和盘前数据校验。不会调用交易任务、发送通知、写入生产缓存或提交决策。运行会向外部行情服务请求公开数据，请避开正式任务窗口。

## 判定

- 每行 JSON 包含检查名称、状态、耗时和结果。输出缺少末尾 `finished` 或进程异常退出时，按未完成处理。
- 退出码 0 表示本次检查的接口和数据样本均通过。1 表示预取与盘前行情通过，但有独立来源或证据未通过。2 表示预取或盘前行情失败，参数错误也会返回 2。
- `prefetch/cold` 验证八个海外输入、数据日期与历史衔接。`market/staged` 使用临时预取结果和实时获取的境内日线，验证决策输入。它不代表竞价、计划落库或全天窗口已执行。
- 腾讯与 Yahoo 按域名单测。通达信按配置站点逐一读取样本日线，然后按提供方检查标的池。前复权可能依赖新浪因子，多个域名不等于多个独立数据商。
- `notice` 使用近期有正式停牌公告的样本。若候选版本包含巨潮适配器，另比对巨潮和广发的 PDF 正文。事后补取公告产生的 `replay` 只用于定位缺口，不覆盖原检查结论。
- `snapshot` 只验证报价和日期。竞价必须在交易日 09:25 至 09:30 用实际成交回执核验。境外数据源在休市日能访问，也不能证明交易日 08:15 已更新。

## 候选切源验收

在启用候选代码的隔离副本中，检查以下字段。所有故障注入只在本次探测进程内生效。

- `prefetch/failover` 重新复制只读账本，使用另一空缓存。同时让 CBOE 首入口、腾讯日线和新浪外汇超时，要求第二个 CBOE 入口、两只新浪美股和两组 ECB 汇率均通过。随后恢复境内路由，使用这批预取结果重新校验盘前输入。此项失败也会返回 1。
- 两个 CBOE 入口分别强制读 CSV，逐日比对。它们只计一个供应商。VIXTerm 的公开页面标注上游为 Yahoo Finance。只允许 VIX、VIX3M、VIX9D 用官方前收核验一次，检查品种、期限、时区、收盘分钟、涨跌、延迟和过期标志。禁止使用期货、跨日连续补点或为 VXN 代用。CNBC 仍须有精确时刻。全部失败时不生成预取缓存。
- 新浪美股接口返回原始收盘。QQQ 和 SPY 要求至少 21 个连续交易日、当前复权区间因子为 1 且现金调整为 0、区间起点距目标不超过 90 个自然日、与冻结历史最近三个交易日的相对价格一致。仅返回锚点及之后的价格，排除除息前价格。探测另与腾讯前复权逐日比对。除权附近或历史不足时允许该路径报告失败。
- 境内新浪日线在同一批次内共享一份原始响应，前复权另验因子。独立探测仍逐项调用。空数组可重取一次，缺分钟不得补零。腾讯单站异常应检查其他站点和整个供应商的结果。
- 查看 `market_source_rejected`、`market_host_fallback`、`market_fallback` 和隔离目录中的 `quote-evidence`。成功切源不撤销单测失败。独立运行的临时目录退出时清除，长期验收请保存标准输出。公告扩展补丁额外保留 `notice-evidence` 下的发行人列表原文和元数据。
