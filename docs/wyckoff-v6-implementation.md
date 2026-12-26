> 历史文档 · 2026-12-26 已下线 ETF 交易台。本页的盘前计划、盘中监控、复盘、成交登记、模型规则和旧存储说明已停用。现行功能见[模块结构](module-structure.md)。

# v6量价算法实施及分阶段启用

日期：2026-11-12，北京时间。依据[新版评估](wyckoff-algorithm-assessment-20261112.md)实施，研究参数不等于盈利验证。

## 生效边界

新生成计划使用`wm-v6-price-volume`、`wyckoff_policy=wyckoff-pv-v1`。默认`wyckoff_new_structures=shadow`。

- 原有W/M入场增加ETF自身量价背景和推进质量过滤；联动、计划价区、交易方向、次数、时段及成本继续独立核验。
- 新增`SPRING_TEST`、`SOS_LPS`、`JOC_RETEST`、`SOW_LPSY`候选，先影子记录，不增加买卖通知，不自动下单。
- v6入场后的结构失效判断独立于全部参照同步：入场后闭合线破锚点、量增、反向三维推进、收盘不利且最新报价仍未收复时，产生退出提醒。静态价格与时间保护保持优先。
- 已有旧规则T仓不自动迁移。已闭市的当日计划不回写新版本，历史事件与成交不重算覆盖。后续自动计划生成使用v6。

## 实现

- `modules/etf_workspace/wyckoff_signal.py`：闭合线验证、背景、量价特征、因果关键位、结构候选、持仓失效证据及影子统计。没有数据库和通知调用。
- `modules/etf_workspace/intraday_t_monitor.py`：组合候选与原有入场、成本、方向、持仓逻辑。
- `modules/etf_workspace/trading_audit.py`、`modules/etf_workspace/storage/repository.py`：通过既有db层保存特征、原因和候选；没有增加散落的SQL。
- `modules/etf_workspace/daily_trade_review.py`：逐标的汇总影子候选，保留实际成交与模拟分离。
- `modules/etf_workspace/wyckoff_replay.py`：只读已归档采样，逐轮比较旧信号与v6规则。不以收盘全图补造历史快照。
- 页面判断区及收盘复盘显示背景、候选类型、确认时刻与观察属性。

## 数据库字段及兼容

沿用schema v1及既有字段，不需要破坏性迁移：

| 字段／位置 | 内容 |
| --- | --- |
| `evaluations.payload_json → report.wyckoff` | 规则参数、背景、量价、关键位、候选及校验链 |
| `evaluations.payload_json → report.position_evidence` | 持仓状态、锚点、入场后闭合证据及失效／恢复理由 |
| `evaluations.reasons_json` | 增加标的自身正T／反T量价是否允许的判断 |
| `signals.kind = SHADOW_*`，`stage=evaluation` | 量价观察候选，份额0，与`notification`分开 |
| `positions.payload_json` | 真实登记入场时刻、原规则版本、上下结构锚点 |
| `daily_reviews.payload_json → assets[].wyckoff_shadow` | 去重候选与预警统计，胜率为空，不冒充交易结果 |

字段注释仍由现有schema文档机制管理，JSON内部字段含义见本节。同一判断内容的重试幂等；所有实际采样保留，不把重试或轮询次数当成独立交易数。

候选中的`warning_at`和`test_at`指结构内对应K线的结束时刻，不表示那些时刻已经发过预警。`known_at`及`first_observed_at`标明实际识别时刻；此前的结构起点不能回填为早已成交。关键价位只能从脉冲前已知K线取得。

## 参数及局限

背景最少4根连续闭合线，最多使用近期8根；新结构包含此前4根、1—3根的推进波、1—4根测试及确认。推进波同时记录累计量、耗时、平均速率和价格进展，避免只识别单根长阳／长阴。普通午休不填造K线，下午重新积累连续结构。相对量用同源近期中位数，尚无跨日同时间段标准化数据，已在特征中标注。

触发相对量下限0.25、测试平均量比上限0.85、振幅比例上限1.1、收盘位置0.65／0.35、结构退出量比1.2等均为固定试行参数，不归于作者，也未声称最优。三高／三低指高点、低点、收盘三个维度，不是三根线。

新结构生成已知支撑、阻力及失效价的场景提案，但`changes_live_plan=false`。本阶段不自动改盘前价区、方向、交易份额或参照权重。盘中自动重建并启用计划需要另行验证资金、风险和有效版本，不能把影子提案当成已通过风控的计划。

新增结构预留`active`模式用于独立验证后的发布；此次部署保持`shadow`。结构识别通过合成测试及既有数据回放，不代表已具备样本外收益证据。

## 回放

```sh
python3 modules/etf_workspace/wyckoff_replay.py --runtime /var/lib/ai-invest-intraday \
  --day 2026-11-12 --output /tmp/wyckoff-v6-replay.json
```

按当时保存的账户状态、计划方向与报价重放，报告事件轮询数、去重候选和数据缺口。不改真实信号、成交、当天复盘或计划；不是完整交易路径收益模拟。后续交易日继续使用独立样本影子观察，不按一天高低点调参。

验证范围：新增量价与因果边界测试、既有交易／Web／数据库测试，以及四项前端检查。实际部署及回放结果追加在运维记录中。

## 本次部署验证

- 2026-11-12 19:21，北京时间，生效路径：`/opt/ai-invest-intraday/releases/20261112-wyckoff-v6a`。
- 服务器完整173项相关测试通过；本地语法及四项前端检查通过。生产文件与本地代码哈希一致，公网实际返回的`app.js`也一致。
- 回放1820轮采样，全部成功解析：159941一个、513290四个、512880零个、513310两个结构候选；部分候选同向同刻但结构类型不同，不代表七笔独立交易。未新增模拟成交，未推断收益。
- 两个业务服务正常，内外网`healthz`通过；未登录`/api/state`返回401；数据库schema v1、完整性正常、无外键错误。启动日志未发现Python异常。
- 回放和部署证据通过db层保存在`documents`逻辑键`research/wyckoff-v6-replay-20261112.json`、`research/wyckoff-v6-deployment-20261112.json`。
- 切换前备份：`/var/lib/ai-invest-intraday/backups/pre-wyckoff-v6a.sqlite3`。上一版本为`20261112-asset-review5`。
- 今天四个已收盘计划保留v5；定时器下一次为2026-11-13 08:55，自动分析生成的新计划使用v6。没有手动伪造或发布明日计划。
- 企业微信完成通知已发送，接口返回`errcode=0`。

单日回放不是样本外胜率验证，新结构继续影子观察；自动盘中重建价区和参照权重调整尚不启用。
