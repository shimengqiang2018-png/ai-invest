# 设计文档：Mac 本地直连同花顺客户端读取持仓

- 日期：2026-08-25
- 状态：待评审
- 范围：动量轮动交易系统（momentum-dashboard + tools）

## 背景与目标

现有持仓数据通过**手动截图 + OCR/视觉模型解析**（`positions_parser.py`，支持天天基金/东方财富/招商银行）进入系统，操作繁琐且有 OCR 误差。

目标：**本地代码直连同花顺 Mac 原生客户端**，自动读取「账户汇总 + 持仓明细 + 当日委托/成交」，**自动直写**数据库（失败保留旧快照），并支持持仓页按钮触发 + 可选定时同步。

参考实现：
- `zhuyifang/tonghuasun-agent`（Windows 专用：C# 插件注入同花顺远航版 → 本机 17180 API）—— **Mac 上不可移植**，仅借鉴"本机服务暴露持仓数据"的思路。
- `zetatez/evolving`（Mac 同花顺自动化引擎，AppleScript 无障碍读取）—— **本方案的核心机制来源**，并对其做"自校准"改进（见 §3）。

## 方案选型

| 方案 | 机制 | 结论 |
|---|---|---|
| **A. AppleScript 无障碍读取** | osascript + System Events 读 UI 表格 | ✅ **采用**：零依赖、精确文本值、纯只读、Mac 生态成熟先例 |
| B. 截图 + OCR 自动化 | screencapture + 现有视觉管线 | ✗ 仍有 OCR 误差，委托/成交列多易错位，等于手动截图自动化 |
| C. 逆向读客户端本地数据文件 | 解析 THS 本地缓存 | ✗ 持仓/账户实时来自券商服务器，客户端不落明文持仓库，不可行 |

## 架构与模块

```
前端 positions.js ──GET /api/ths/fetch──▶ server.py ──▶ position_service.ths_sync()
                                                            │
                              ┌─────────────────────────────┘
                              ▼
                    ths_fetch.py（新增，纯 stdlib，subprocess 调 /usr/bin/osascript）
                    ├─ probe_client()   检测进程/登录态/定位 UI 元素 → AX 路径映射
                    ├─ fetch_snapshot() 导航读账户/持仓/委托/成交 → 原始行文本
                    ├─ parse_snapshot() 按表头映射列 → 结构化
                    └─ run_pipeline()   fetch→parse→自检→ 输出 verified dict
                              │
                              ▼
                 positions_parser.update_positions(verified, source_note="同花顺直连")
                    ├─ holdings_current / account_summary_current
                    ├─ positions_snapshots（payload=全量 JSON）
                    └─ portfolio-latest.md
                    └─ position_service 顺带写 ths_trades（委托/成交）
```

### 模块职责

1. **`momentum-dashboard/ths_fetch.py`**（新增，纯 stdlib）
   - `probe_client()`：查进程「同花顺」→ 读窗口 AXTitle 判登录态（含"游客登录"→ 报"请先登录"）；递归 dump 无障碍树（role+title），按 `AXTitle ∈ {交易, 持仓, 委托, 成交, A股, 模拟, 股票, 科创板盘后, 创业板盘后}` 定位按钮 → 返回 `{逻辑入口 → AX 路径}` 映射 + 实盘/模拟盘判定。
   - `fetch_snapshot()`：按映射点击导航，对目标表格 `get value of every static text of every row`，连同表头(comments) 返回原始行文本。
   - `parse_snapshot()`：按表头列名映射列序，把文本行解析为 holdings / account_summary / orders(委托) / trades(成交)。
   - `run_pipeline()`：组装 fetch→parse→自检（市值≈股数×现价、代码 6 位等），输出 verified dict。
2. **`momentum-dashboard/position_service.py`**（改）：新增 `ths_sync()`——调 `run_pipeline()` → 自动直写 `update_positions(..., source_note="同花顺直连")` → 顺带写 `ths_trades`；任何异常回滚、保留旧快照、返回错误。
3. **`momentum-dashboard/server.py`**（改）：新增 `GET /api/ths/fetch`（`refresh=1` 强制重跑，失败回退旧缓存并标 stale）。
4. **`momentum-dashboard/static/js/positions.js`**（改）：持仓页加「直连同花顺刷新」按钮 + 状态条（source=同花顺直连、抓取时间、上次结果）。
5. **`momentum-dashboard/scheduler.py`**（改，可选）：注册**默认关闭**的盘后/盘中同步任务，配置开关控制。
6. **`momentum-dashboard/schema_mysql.sql`**（改）：新增 `ths_trades` 表（见 §4），**改前需用户确认**。

## 数据映射（零变更 + 一张新表）

| 数据块 | 来源 | 目标表 | 说明 |
|---|---|---|---|
| 账户汇总 | 同花顺账户卡片 | `account_summary_current`（source='同花顺'） | 列已齐全 |
| 持仓明细 | 同花顺持仓表 | `holdings_current`（source='同花顺'） | 列已齐全，`_classify_holding` 自动策略归属 |
| 全量快照 | 三块合并 | `positions_snapshots` | date/source/payload/created_at |
| 委托/成交 | 当日委托表 + 当日成交表 | **`ths_trades`（新增）** | kind 区分委托/成交 |

`holdings_current` / `account_summary_current` 列与 positions_parser 产物已对齐，无需 DDL。

### 新增表 `ths_trades`

```sql
CREATE TABLE IF NOT EXISTS ths_trades (
  id           BIGINT        NOT NULL AUTO_INCREMENT COMMENT '主键',
  kind         VARCHAR(16)   NOT NULL                COMMENT 'entrust=委托 / deal=成交',
  trade_date   DATE          NOT NULL                COMMENT '交易日期',
  trade_time   VARCHAR(16)   DEFAULT NULL            COMMENT '时间(HH:MM:SS)',
  code         VARCHAR(16)   NOT NULL                COMMENT '代码',
  name         VARCHAR(64)   DEFAULT NULL            COMMENT '名称',
  side         VARCHAR(8)    DEFAULT NULL            COMMENT '方向: buy/sell',
  price        DECIMAL(12,3) DEFAULT NULL            COMMENT '价格(元)',
  shares       INT           DEFAULT NULL            COMMENT '数量(股)',
  amount       DECIMAL(16,3) DEFAULT NULL            COMMENT '金额(元)',
  status       VARCHAR(16)   DEFAULT NULL            COMMENT '委托状态: 已成/部成/未成/已撤(entrust)',
  contract_no  VARCHAR(32)   DEFAULT NULL            COMMENT '合同编号',
  fee          DECIMAL(12,3) DEFAULT NULL            COMMENT '费用(deal)',
  revocable    TINYINT(1)    DEFAULT NULL            COMMENT '是否可撤(entrust)',
  raw_row      TEXT          DEFAULT NULL            COMMENT '原始行文本(留底)',
  source       VARCHAR(16)   NOT NULL DEFAULT '同花顺' COMMENT '来源',
  created_at   DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  updated_at   DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (id),
  KEY idx_kind_date (kind, trade_date),
  KEY idx_code (code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='同花顺直连委托/成交流水';
```

- 单表 + `kind` 区分委托/成交；`raw_row` 留原始行文本便于日后适配列漂移。
- **无唯一键**：写库用「先删当日该 kind 再插入」的替换式幂等（每天覆盖当天流水，避免合同编号缺失/重复冲突）。
- 写库时机：`position_service.ths_sync()` 在 `update_positions` 后顺带写；**委托/成交写失败不阻塞持仓写库**（次要数据）。

## 自动化读取细节（自校准，对 evolving 的改进）

不硬编码 `button 6` / `scroll area 4/5` 等特定版本索引。流程：

1. **probe_client()**：查进程 → 判登录态（游客登录检测）→ 递归 dump 无障碍树 → 按 AXTitle 语义定位按钮，输出 AX 路径映射。
2. **fetch_snapshot()**：按映射导航 → 读目标表格全部 row 的 static text + 表头。
3. 实盘/模拟盘自动探测：probe 时看「模拟」按钮是否存在；路径记录在返回中。

## 错误处理与安全（红线）

| 场景 | 处理 |
|---|---|
| 无「辅助功能」授权 | 捕获 osascript 权限错误 → 返回引导文案（系统设置→隐私与安全性→辅助功能→终端） |
| 同花顺未运行 | `open -a 同花顺` 拉起并等待，或返回明确错误 |
| 游客登录/未登录 | 返回「请先在同花顺登录」，不写库 |
| UI 结构变化（probe 定位失败） | 返回 UI dump 诊断片段 + 明确错误码，不写库 |
| 数据自检失败 | 复用现有 verify 逻辑，异常回滚，保留旧快照 |
| **只读约束** | 仅点击导航 + 读表；无任何下单/撤单/改单；不读写账号密码（登录由用户在客户端完成） |
| 写库原子性 | `update_positions` 现有事务语义 + 失败保留旧快照 |

## 前端与定时

- **持仓页按钮**：「直连同花顺刷新」→ 进度提示 → 成功后刷新持仓/账户卡片；展示 `source=同花顺直连 + 抓取时间`。
- **定时（可选，默认关）**：`scheduler.py` 注册任务（如交易日 15:30 盘后同步），配置开关控制，避免打扰盘中。

## 测试计划

- **单测**（`tests/test_ths_fetch.py`）：`parse_snapshot` 用 mock 文本行覆盖——股票/科创板/创业板/空持仓/游客态/列序漂移；`probe` 路径选择逻辑。
- **集成冒烟**：真实同花顺客户端 `probe_client()` + `fetch_snapshot()`（需授权辅助功能 + 已登录），跑通后自动直写一次并核对 `holdings_current` / `ths_trades`。
- **回归**：现有 279 单测 + API 全绿；`DB_NAME=ai_invest_scratch` 测试库验证直写。

## 边界与风险

- 同花顺 Mac 客户端闭源，无障碍树属性随版本演进可能变化；自校准降低脆弱性但无法根除，probe 失败返回 dump 便于适配。
- 自动化需常驻辅助功能授权；同花顺需保持登录；实盘路径依赖客户端真实 UI。
- `ths_trades` 为本次新增表，后续如需交易流水统计/对账在既有表上扩展。
