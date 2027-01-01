# DBP 策略实时信号交接说明（2026-12-16）

## 现状

- 模块位置：`modules/etf_workspace/dbp/`
- 已部署正式版本：`/opt/ai-invest-intraday/releases/modules-1ed521af3cd3-064703`（commit `1ed521af3cd34f7459ac3102e00c30f66986fa40`）
- 已实现：
  - 历史冻结参考计划与回测指标（`config/reference_v1.json`，至 2026-12-01）
  - 腾讯日线实时抓取、15 只 ETF 实时价格、动态债券选择（`strategy/live.py`）
  - 三窗口委托建议（`strategy/orders.py`）：09:19 竞价、09:33 连续竞价、10:33 已确认卖款补单
  - 手动实盘/纸面账户、成交登记、风控、飞书通知、前端页面、systemd timers、workspace 导航与 SSO
- **未完成（当前实时信号不完整）**：
  - 核心 8 资产动量因子没有实时计算，目前沿用 2026-11-30 冻结核心权重；`strategy/live.py` 仅更新动态债券与价格
  - 因此当前盘前计划不能视为完整 DBP 策略信号，不可直接用于实盘

## 必须补齐的完整信号链

参考来源均在本地 `research/`（research 默认被 `.gitignore` 忽略，需要复制/重写）：

1. **核心资产评分** `research/20261213-etf-five/claude/run_intraday.py`：
   - `reg_score`（25 日加权回归动量，年化斜率×拟合度）
   - `weak_block`（`llt` 低延迟趋势 + 20 日前趋势跌幅过滤）
   - 8 资产：159915、159941、513030、513520、159985、518880、513100、513500
   - 冻结参考 `research/20261215-etf-livepath/shadow/standard-factors.bin`
2. **Picker 状态机** `research/20261215-etf-livepath/tracker.py`：
   - 5% 追踪止损（前日 high/close）、5 个交易日冷却、1.25 挑战者保留阈值
   - 权重 `0.5 + 0.12*tanh(eur/0.02)`，`eur` 来自 `research/20261213-etf-external/features.csv`（DEXUSEU 20 日变化，滞后 10 日）
3. **周度风险平价袖套（C-rp）** `research/20261213-etf-portfolio/portfolios.py`、`run.py`：
   - 4 组（cn / us+world / gold+commodity / bond）选组内最低波动代表
   - 协方差风险平价 + 目标波动 10%，每周首个交易日更新
   - 冻结参考 `research/20261215-etf-livepath/shadow/standard.bin` 的 `rp`
4. **混合/过滤因子** `research/20261215-etf-livepath/decoder.py`：
   - `combine(core, sleeve)`：80%核心+20%袖套，top4、纳指二选一、单只≤65%、总≤95%
   - `nas`：VXN/VIX 252 日滚动分位（`research/20261214-etf-options/asof.csv`，数据源 `us.csv` / CBOE VIX、VXN 历史）
   - `dip`：国内池 510300/510500/159915/518880 5 日跌幅≤-2%+120日正动量+成交额过滤，最弱者加至多 10%
   - `cut`：20 日下行方差占比≥0.67 且 20 日收益为负时，减半超出前日权重部分
5. **动态债券**（已实现但需对齐细节）：
   - `research/20261215-etf-credit/workbuddy/rule.py:pick`：120 日收益减最大回撤、20 日成交额≥100 万且至少 15 个有效日、score>0
   - `allocate`：删除 511010，按 `min(0.35, 0.90 - 其他权重)` 配置所选债券
6. **历史对账门槛**：
   - 用补齐后的实时引擎回算 2015-01-05 至 2026-12-01，逐日计划必须与 `research/20261215-etf-round2/runs/standard--DBP.json.gz` 决策一致
   - 标准指标必须复现 14.25% / 分钟回撤 7.507% / 比值 1.898 / 胜率 53.24%
   - 对账通过前不得开启实时委托建议

## 实时数据需求

- 15 只 ETF 日线/前复权 OHLCV、成交额：腾讯 fqkline（已接入 `_fetch_tencent_daily`）
- EUR/USD 日线：ECB CSV `https://data-api.ecb.europa.eu/service/data/EXR/D.USD.EUR.SP00.A?format=csvdata`（FRED 从服务器访问超时）
- VIX/VXN 日线：CBOE `https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv`、`VXN_History.csv`
- 冻结历史输入可从 research 导出：价格/成交额序列、`features.csv` eur、`us.csv` 波动率、`asof.csv`
- 任一源缺失或日期不新鲜必须 fail-closed，不生成委托

## 当前系统入口与运行方式

- 服务：`ai-invest-dbp-web.service`（127.0.0.1:8767）
- 定时器：`ai-invest-dbp-plan/open/followup/close.timer`
- 数据库：`/var/lib/ai-invest-dbp/dbp.sqlite3`
- 通知：`/etc/ai-invest-dbp.env`（`ETF_DBP_NOTIFY_ENABLE=1`, `ETF_DBP_NOTIFY_CHANNELS=feishu`），复用 `/etc/ai-invest-intraday.env`
- 登录：复用 `/etc/ai-invest-web.env` 的 `intraday_session` Cookie
- 页面：`https://8.133.225.219/dbp/`；workspace 总览与所有策略页已加「DBP策略台」入口

## 建议接手顺序

1. 在本地从 research 冻结数据构建 `signal_history_v1` 精简历史包并移植上述 1–4 因子（纯 Python/无 numpy 或随服务提供依赖）
2. 用 2015–2026-12-01 做逐日对账测试（不通过不部署）
3. 接入 ECB/CBOE 与腾讯日线实时增量，并把 `strategy/live.py` 的 `frozen_core_live_bond` 替换为完整实时 `signal_source=dbp-live-v1`
4. 通过服务器预发测试、纸面跟踪 ≥60 交易日后才允许真实人工下单
