# 飞书通知格式

2026-11-21 起，统一飞书入口默认生成富文本卡片。卡片使用中性蓝标题，保留原始事件日期、时间、标的、业务数字及链接，不根据收益正负推断告警等级。

| 场景 | 调用入口 |
| --- | --- |
| 盘前计划 | `daily_plan_generator` → `intraday_t_monitor.notify` |
| 盘中交易及风控 | `intraday_t_monitor.notify` |
| 日内重规划 | `intraday_replan` → `intraday_t_monitor.notify` |
| 收盘复盘 | `daily_trade_review.notification_message` |
| 尾盘隔夜选股 | `overnight.runtime` → `notification_dispatch` |
| 运维异常及恢复 | `production_log_guard`、`monitor_alert` |
| 动量及轮动 | `modules/etf_momentum/dashboard/services/signal_service.py` |
| Codex 任务通知 | `codex_notify` |
| 原企业微信兼容入口 | `wecom_notify.send_text/send_markdown` → `notification_dispatch` |

以上入口最终调用 `feishu_notify.send_text` 或 `send_markdown`。显式选择企业微信的底层发送逻辑不变。

## 收盘复盘

按账户表现、逐标的调仓/复盘、T 交易分段。账户金额采用千分位并保留两位小数；原始账户收益比率先乘以 100，再保留两位小数。例如 `-1629.800` 元、比率 `-0.0238709626392631491684708787` 显示为 `-1,629.80元`、`-2.39%`。

格式化使用 Decimal 和四舍五入；零值不显示负零。缺失、非法或非有限金额及收益率显示“待确认”，不补成零收益。账户收益与 T 独立收益的区别、实际交易笔数及费用仍保留。

其他通知仅对明确标注为收益率、回报率、年化收益等且已带百分号的值保留两位小数，不猜测没有单位的小数含义。价格、份数、止损阈值和仓位限制保持原文。普通文本先转义 Markdown 元字符，再为独立分节添加强调；已有 Markdown 通知保留结构。

## 选择格式

默认配置为：

```sh
FEISHU_MESSAGE_FORMAT=card
```

需要纯文本时设置为 `text`。配置沿用现有通知配置加载顺序：进程环境、项目 `.env`、私有通知环境文件。服务器使用 `/etc/ai-invest-intraday.env`；修改后，长期运行的盘中服务需重启，定时任务下次启动时读取新值。不要把 Webhook 和签名密钥写入版本库。

`send_text`、`send_markdown` 的调用方式、签名、受理结果、去重逻辑均保持原接口。标题、正文、签名及截断提示都计入 19,000 字节限制；超长时明确提示截断，并尽量保留原工作台链接。

格式预览位于 `research/20261121-feishu-review-format/`。预览生成和离线测试不调用真实 Webhook。

卡片结构参考：[飞书自定义机器人指南](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot)、[飞书 Markdown 文档](https://open.feishu.cn/document/common-capabilities/message-card/message-cards-content/using-markdown-tags)。
