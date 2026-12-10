---
paths:
  - "modules/etf_momentum/dashboard/**"
  - "tools/momentum_*.py"
  - "tools/etf_*.py"
  - "tools/strategy_*.py"
  - "tests/**"
---

# 动量交易系统（modules/etf_momentum/dashboard + tools）

本地 Web 仪表盘 + 策略脚本，把动量轮动策略（信号扫描、策略监测、回测、审计、选品）封装成带前端页面的应用。仪表盘本身零框架依赖（Python 标准库 `http.server` + 原生 JS/Canvas），只有数据层用到 SQLAlchemy + PyMySQL。

## 常用命令

### 动量仪表盘

```bash
python3 modules/etf_momentum/dashboard/server.py            # 启动，浏览器开 http://127.0.0.1:8765
python3 modules/etf_momentum/dashboard/server.py --online   # 页面加载时也联网刷新数据
python3 modules/etf_momentum/dashboard/server.py --no-scheduler   # 关闭交易时段定时任务
tail -f modules/etf_momentum/dashboard/server-$(date +%Y%m%d).log  # 观察请求/缓存/子进程日志
```

### 测试（必须从仓库根目录运行，`tools` 依赖 sys.path 里的 cwd）

```bash
python3 -m pytest tests/                                  # 全部
python3 -m pytest modules/etf_momentum/tests/test_momentum_core.py             # 单文件
python3 -m pytest modules/etf_momentum/tests/test_momentum_core.py::TestXxx::test_yyy   # 单用例
# unittest 风格等价写法
python3 -m unittest modules.etf_momentum.tests.test_momentum_core
```

`modules/etf_momentum/tests/test_db_mysql.py` 是集成测试，依赖本地 MySQL（invest 用户 + `ai_invest_scratch` 库），无库时跳过。

### 策略脚本（均为 `--json` 输出，供仪表盘子进程调用）

```bash
ETF_DATA_OFFLINE=1 python3 modules/etf_momentum/momentum_signal.py --pool 518880,513100,159915,159920 --json
python3 modules/etf_momentum/strategy_monitor.py --json
python3 modules/etf_momentum/momentum_etf_backtest.py --json
```

## 分层（modules/etf_momentum/dashboard/）

- **`server.py`** — 本地 API 服务（`ThreadingHTTPServer`，端口 8765，仅监听 127.0.0.1）。把 `tools/` 里的策略脚本当**子进程**封装成 `GET /api/*` JSON 接口；核心逻辑不重写，只做编排。
- **`services/`** — 业务服务层：`signal_service`（信号池/盘中预测/定时任务）、`position_service`（持仓快照/策略归属）、`grid_service`（网格配置/触发分析）。
- **`db.py`** — **唯一含 SQL 的层**（SQLAlchemy + MySQL，读 `.env` 的 `DB_*`）。对外只暴露函数接口；**表结构由 `schema_mysql.sql` 手工维护，代码不自动建表/迁移/种子**。
- **`cache.py`** — 缓存抽象（`get/set/cached/configure`），默认后端是 MySQL `cache` 表（持久化），`memory` 仅用于单测。
- **`models.py`** — 多厂商 LLM 客户端（OpenAI 兼容 + Anthropic Messages），Key 从环境变量读、不落盘。
- **`scheduler.py` / `bizlog.py` / `market_tools.py` / `positions_parser.py`** — 交易时段定时任务 / 业务日志与子进程执行器 / 行情技术面工具 / 持仓截图 AI 解析。

## 策略引擎（tools/）

- **`momentum_core.py`** — **共享核心**：`MomentumConfig`、`SignalSnapshot`、`evaluate_momentum_signal`、`rank_momentum_signals`、`select_rotation_target`、RSRS 因子。被信号扫描、回测、单测共同引用，**改动影响面最大**。
- `momentum_signal.py` — 五条件信号扫描（RSRS/MA20/波动/量能/RSI）+ 轮动决策
- `momentum_etf_backtest.py` — 回测引擎（分段验证 / DSR / 枚举寻优）
- `strategy_monitor.py` / `strategy_audit.py` / `monitor_alert.py` — 组合监测 / 风险审计 / 邮件告警
- `etf_market_data.py` — K 线四源交叉校验 + `data/cache` 缓存
- `financial_rigor.py` / `report_audit.py` — 投研侧严谨性工具（两子系统共用）

## 关键约定（改交易侧代码必读）

- **默认离线**：页面只读 `data/cache`，点「刷新数据」才联网；脚本可用 `ETF_DATA_OFFLINE=1` 强制只读缓存。
- **数据库 schema 变更属红线**：先改 `schema_mysql.sql`，改前必须向用户确认（代码不自动迁移，表结构与 `momentum_pools`/`grid_configs` 等初始数据需人工维护）。
- **`.env` 已 gitignore**：存 `DB_*`、`DEEPSEEK_API_KEY`、`QQ_SMTP_*` 等，勿提交。
- 数据流：K 线 → `data/cache` → 策略脚本 → MySQL（`cache`/`signal_history`/`backtest_results`/`grid_triggers` 等）；API 结果走 cache 层（带 TTL），`refresh=1` 强制重跑、失败自动回退旧缓存并标 `stale`。
