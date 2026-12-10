# 生产日志检查：2026-11-13盘前

检查窗口：2026-11-12 23:45至2026-11-1309:03，北京时间。
当前release：`20261112-modules/etf_workspace/model-skills-v1`。只读检查业务数据，未修改计划、持仓、成交或交易门槛。

## 运行状态

- Web、盘中监控和Nginx运行正常，Web/监控NRestarts均为0。
- 任务08:55:00开始，08:55:21完成；四标的计划发布成功，数据截止前一交易日，source_errors为空。
- 模型DeepSeek首选直接成功，无备用和格式重试；三个skill均记录实际加载版本。
- 09:00定时器复用相同analysis_id的已完成结果，不是再次调用模型或重复生成。
- 内外健康接口200；SQLite完整性ok，外键检查无错误，磁盘使用29%，available内存约1.3GiB。
- 昨日四标的复盘完整，四项模型回复均采纳，无model_error。
- 今日Nginx error.log检查时218行均为notice，主要是证书检查后的平滑重载；无warn/error/crit。访问日志没有5xx。
- 日志可见公网探测.env、credentials.json、.git/config等路径，相关请求均返回401；此证据不等于完整安全审计。

## 业务发现

### 四标的当天都禁止新增入场

159941、513290、512880、513310的模型confidence均为low，程序将entry_enabled设为false，planned_quantity为0。
证券还包含观望/无份额原因。盘中实时形态满足也不会自行恢复入场权限；非服务器异常。
截至检查仍未开盘，不能据此验证今日实时行情或买卖信号质量。

### 盘前摘要没有以最终执行状态为准

摘要描述三标的保留反T、一个标的双向条件场景，但最终程序四项均不允许入场。
条件研究与可执行计划未在摘要中明确区分，容易误以为当天有可执行T计划。
应由校验完成后的程序状态补充最终执行摘要，并把候选研究与入场许可分别展示。

### 证券零份额原因被模型错误解释

原始模型把候选cap=0描述为“无可用风险额度”。
按原函数、生产候选、实际佣金、双边滑点，以100份复算五个候选：现金和风险额度均足够，
但净收益风险比均约0.588235，低于程序要求1.2。因此此处不能解释为资金不足。
现函数返回cap=0时把各项结果统一置0，缺少结构化拒绝原因，导致模型自行归因。
应由候选计算直接输出cash/risk/reward_risk/lot等具体拒绝条件，模型只引用已计算原因。
不应仅为产生信号而取消资金、费用或收益风险比门槛。

## 证据来源

`journalctl`：ai-invest-web、ai-invest-intraday、ai-invest-analysis、ai-invest-review、ai-invest-web-tls、nginx。
Nginx access/error日志；systemctl服务状态和timers；数据库存储层读取：
`analysis/2026-11-13/report.json`及对应`runs/<analysis_id>-research.json`、`-model.json`；
`reviews/2026-11-12.json`、`health/backup.json`及各计划snapshot。
Analysis ID：`dc20259093f64947baa39f70fdcf5bea`。
