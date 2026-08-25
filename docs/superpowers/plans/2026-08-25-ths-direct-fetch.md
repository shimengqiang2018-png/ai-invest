# 同花顺直连读取持仓 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 本地代码通过 AppleScript 无障碍 API 直连同花顺 Mac 客户端，自动读取账户/持仓/委托/成交并自动直写数据库。

**Architecture:** 新增纯 stdlib 模块 `ths_fetch.py`（osascript 执行器 + 无障碍树自校准探测 + 导航读表 + 表头映射解析 + 自检管线）；`position_service.ths_sync()` 编排「管线 → `update_positions` 写持仓/账户/快照 → `save_ths_trades` 写委托/成交」；`server.py` 暴露 `GET /api/ths/fetch`；前端持仓页加按钮；可选定时（默认关）。零第三方依赖，不改任何现有 SQL 语义（仅新增 `ths_trades` 表 + 两个 db 函数）。

**Tech Stack:** Python 3 stdlib、`/usr/bin/osascript`（macOS System Events 无障碍 API）、MySQL（SQLAlchemy `?` 占位符，与 `db.py` 现有一致）、原生 JS 前端。测试用 `unittest`（项目未装 pytest），跑法：`cd 仓库根 && python3 -m unittest tests.test_ths_fetch -v`。

**Spec:** `docs/superpowers/specs/2026-08-25-ths-direct-fetch-design.md`

## Global Constraints

- 纯只读导航：**绝不触发下单/撤单/改单**，不读写账号密码（登录由用户在同花顺客户端完成）。
- `ths_trades` 表 DDL 已由用户确认；**改表前必须再确认**（红线）。
- 不引入第三方 Python 依赖（无 pytest、无 pyobjc、无 requests）。
- 自动直写语义：写库失败**保留旧快照**并返回错误；委托/成交写失败**不阻塞**持仓写库（次要数据）。
- 委托/成交写入用「先删当日该 kind 再插入」的替换式幂等，无唯一键依赖。
- 新增代码全部走 `unittest`；运行 `python3 -m unittest tests.test_ths_fetch -v` 必须全绿。
- 生产库只读；DB 级联调用只在 `ai_invest_scratch` 测试库验证。
- 代码语言注释用中文，风格对齐现有 `positions_parser.py` / `db.py`。

---

### Task 1: schema_mysql.sql 新增 `ths_trades` + db.py 存取函数

**Files:**
- Modify: `momentum-dashboard/schema_mysql.sql`（表文件末尾追加）
- Modify: `momentum-dashboard/db.py`（追加 `save_ths_trades` / `load_ths_trades`）
- Test: `tests/test_ths_trades_db.py`（新增，纯逻辑测试，不依赖 MySQL —— 用 mock `_exec`）

**Interfaces:**
- Consumes: `db._exec(sql, params)`（已存在，`?` 占位符）；`db._row_to_json`（已存在）。
- Produces:
  - `db.save_ths_trades(orders: list[dict], deals: list[dict]) -> int` — 先按 `(kind, trade_date)` 删当日，再插入，返回插入行数。
  - `db.load_ths_trades(kind: str | None = None, trade_date: str | None = None, limit: int = 200) -> list[dict]`。
  - 表 `ths_trades`（DDL 见 spec §4）。

- [ ] **Step 1: 写失败测试**

创建 `tests/test_ths_trades_db.py`：

```python
"""ths_trades 存取逻辑测试（mock db._exec，不依赖 MySQL）。"""
import unittest
from unittest import mock

import db


class SaveThsTradesTest(unittest.TestCase):
    def test_delete_then_insert_per_kind_date(self):
        orders = [{
            "kind": "entrust", "trade_date": "2026-08-25", "trade_time": "09:30:00",
            "code": "510300", "name": "300ETF", "side": "buy", "price": 4.10,
            "shares": 1000, "amount": 4100.0, "status": "已成",
            "contract_no": "A001", "fee": None, "revocable": 0, "raw_row": "…",
            "source": "同花顺",
        }]
        deals = [{
            "kind": "deal", "trade_date": "2026-08-25", "trade_time": "09:31:00",
            "code": "510300", "name": "300ETF", "side": "buy", "price": 4.10,
            "shares": 1000, "amount": 4100.0, "status": None,
            "contract_no": "D001", "fee": 5.0, "revocable": None, "raw_row": "…",
            "source": "同花顺",
        }]
        calls = []
        def fake_exec(sql, params=None):
            calls.append((sql, params))
            return mock.Mock()
        with mock.patch.object(db, "_exec", side_effect=fake_exec):
            inserted = db.save_ths_trades(orders, deals)
        self.assertEqual(inserted, 2)
        # 首次 DELETE 按 entrust + 当日
        del_sql, del_params = calls[0]
        self.assertIn("DELETE FROM ths_trades", del_sql)
        self.assertIn("kind = ?", del_sql)
        self.assertIn("trade_date = ?", del_sql)
        self.assertEqual(del_params, ["entrust", "2026-08-25"])
        # 第二组 DELETE 按 deal + 当日
        del_sql2, _ = calls[1]
        self.assertIn("DELETE FROM ths_trades", del_sql2)
        self.assertIn("deal", del_sql2)
        # 两段 INSERT 各带全部行
        self.assertEqual(sum(1 for s, _ in calls if s.startswith("INSERT")), 2)
        insert_sql = [s for s, _ in calls if s.startswith("INSERT")][0]
        for col in ("kind", "trade_date", "code", "name", "side", "price", "shares",
                    "amount", "status", "contract_no", "fee", "revocable", "raw_row"):
            self.assertIn(col, insert_sql)


class LoadThsTradesTest(unittest.TestCase):
    def test_load_filters_and_maps(self):
        fake = mock.MagicMock()
        fake.fetchall.return_value = [
            {"id": 1, "kind": "entrust", "trade_date": "2026-08-25", "trade_time": "09:30:00",
             "code": "510300", "name": "300ETF", "side": "buy", "price": 4.1, "shares": 1000,
             "amount": 4100.0, "status": "已成", "contract_no": "A001", "fee": None,
             "revocable": 0, "raw_row": "…", "source": "同花顺"},
        ]
        def fake_exec(sql, params=None):
            return fake
        with mock.patch.object(db, "_exec", side_effect=fake_exec):
            rows = db.load_ths_trades(kind="entrust", trade_date="2026-08-25")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["code"], "510300")
        self.assertEqual(rows[0]["revocable"], 0)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_trades_db -v`
Expected: FAIL — `AttributeError: module 'db' has no attribute 'save_ths_trades'`

- [ ] **Step 3: 实现 DDL**

在 `momentum-dashboard/schema_mysql.sql` 文件末尾追加：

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

- [ ] **Step 4: 实现 db.py 函数**

在 `momentum-dashboard/db.py` 末尾追加（紧接 `append_parse_history` 之后）：

```python
def save_ths_trades(orders: list[dict], deals: list[dict]) -> int:
    """写入同花顺直连委托/成交流水（先删当日该 kind 再插入，替换式幂等）。

    orders 每项: kind=entrust/trade_date/trade_time/code/name/side/price/shares/
        amount/status/contract_no/fee/revocable/raw_row/source
    deals 每项: kind=deal/... 同上（status/fee 用对应列）。
    """
    cols = (
        "kind", "trade_date", "trade_time", "code", "name", "side", "price",
        "shares", "amount", "status", "contract_no", "fee", "revocable",
        "raw_row", "source",
    )
    placeholders = ", ".join("?" for _ in cols)
    inserted = 0
    for rows, kind in ((orders, "entrust"), (deals, "deal")):
        if not rows:
            continue
        _exec(
            "DELETE FROM ths_trades WHERE kind = ? AND trade_date = ?",
            [kind, str(rows[0].get("trade_date"))],
        )
        data = [
            tuple([
                r.get("kind") or kind,
                r.get("trade_date"),
                r.get("trade_time"),
                r.get("code"),
                r.get("name"),
                r.get("side"),
                r.get("price"),
                r.get("shares"),
                r.get("amount"),
                r.get("status"),
                r.get("contract_no"),
                r.get("fee"),
                1 if r.get("revocable") else 0 if "revocable" in r else None,
                r.get("raw_row"),
                r.get("source") or "同花顺",
            ])
            for r in rows
        ]
        _exec(
            "INSERT INTO ths_trades "
            f"({', '.join(cols)}, updated_at) VALUES ({placeholders}, NOW())",
            data,
        )
        inserted += len(data)
    return inserted


def load_ths_trades(kind: str | None = None, trade_date: str | None = None, limit: int = 200) -> list[dict]:
    """查询 ths_trades 流水（kind/trade_date 可选过滤，按时间倒序）。"""
    where, params = [], []
    if kind:
        where.append("kind = ?")
        params.append(kind)
    if trade_date:
        where.append("trade_date = ?")
        params.append(trade_date)
    sql = (
        "SELECT id, kind, trade_date, trade_time, code, name, side, price, shares, "
        "amount, status, contract_no, fee, revocable, raw_row, source, created_at "
        "FROM ths_trades"
    )
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY trade_date DESC, trade_time DESC LIMIT ?"
    params.append(int(limit))
    rows = _exec(sql, params).fetchall()
    return [_row_to_json(dict(row)) for row in rows]
```

- [ ] **Step 5: 运行确认通过**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_trades_db -v`
Expected: PASS — 2 tests OK

- [ ] **Step 6: 回归现有 db 相关单测**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_db tests.test_db_cache tests.test_db_mysql -v 2>&1 | tail -5`
Expected: 无回归（`test_db_mysql` 无 MySQL 时跳过）

- [ ] **Step 7: Commit**

```bash
git add momentum-dashboard/schema_mysql.sql momentum-dashboard/db.py tests/test_ths_trades_db.py
git commit -m "新增 ths_trades 表与存取函数（同花顺直连委托/成交流水）"
```

---

### Task 2: ths_fetch.py — 错误类型 + osascript 执行器 + probe 输出解析

**Files:**
- Create: `momentum-dashboard/ths_fetch.py`
- Test: `tests/test_ths_fetch.py`

**Interfaces:**
- Consumes: 无（纯 stdlib；`subprocess`、`os`）。
- Produces:
  - `class ThsError(Exception)`：`__init__(self, code: str, message: str, **extra)`，`self.code` / `self.extra`。
  - `run_osascript(script: str, timeout: float = 90.0) -> str`：exec `/usr/bin/osascript -e script`；失败抛 `ThsError("osascript_error", ...)`（细分 `osascript_permission` 当 stderr 含权限字样）。
  - `parse_probe_output(text: str) -> dict`：把 probe AppleScript 的 `|` 分隔输出解析成 dict。

- [ ] **Step 1: 写失败测试**

追加到 `tests/test_ths_fetch.py`（新建文件，先只含本任务测试）：

```python
import subprocess
import unittest
from unittest import mock

from ths_fetch import ThsError, parse_probe_output, run_osascript


class RunOsascriptTest(unittest.TestCase):
    def test_ok_returns_trimmed_output(self):
        fake = mock.Mock()
        fake.returncode = 0
        fake.stdout = b"  app_running=true  \n"
        fake.stderr = b""
        with mock.patch("ths_fetch.subprocess.run", return_value=fake) as m:
            out = run_osascript("tell application 'x'")
        m.assert_called_once()
        args = m.call_args.args
        self.assertIn("osascript", args[0])
        self.assertEqual(out, "app_running=true")

    def test_permission_error_raises_code(self):
        fake = mock.Mock()
        fake.returncode = 1
        fake.stdout = b""
        fake.stderr = b"osascript is not allowed assistive access"
        with mock.patch("ths_fetch.subprocess.run", return_value=fake):
            with self.assertRaises(ThsError) as ctx:
                run_osascript("x")
        self.assertEqual(ctx.exception.code, "osascript_permission")

    def test_timeout_raises_code(self):
        with mock.patch("ths_fetch.subprocess.run", side_effect=subprocess.TimeoutExpired("osascript", 90)):
            with self.assertRaises(ThsError) as ctx:
                run_osascript("x")
        self.assertEqual(ctx.exception.code, "osascript_timeout")


class ParseProbeOutputTest(unittest.TestCase):
    def test_parses_pipe_fields(self):
        out = parse_probe_output(
            "app_running=true|window=同花顺|buttons=交易,行情,自选,A股,模拟,游客登录|login=guest"
        )
        self.assertTrue(out["app_running"])
        self.assertEqual(out["window"], "同花顺")
        self.assertIn("游客登录", out["buttons"])
        self.assertEqual(out["login"], "guest")

    def test_missing_buttons_defaults_empty(self):
        out = parse_probe_output("app_running=false")
        self.assertFalse(out["app_running"])
        self.assertEqual(out["buttons"], [])

    def test_unknown_fields_ignored(self):
        out = parse_probe_output("app_running=true|foo=1|bar=2")
        self.assertNotIn("foo", out)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_fetch -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'ths_fetch'`

- [ ] **Step 3: 实现**

创建 `momentum-dashboard/ths_fetch.py`：

```python
#!/usr/bin/env python3
"""同花顺 Mac 客户端直连读取（AppleScript 无障碍 API）。

纯 stdlib，零第三方依赖。机制参考 zetatez/evolving（Mac 同花顺自动化引擎），
关键改进：不硬编码 UI 索引，probe 时 dump 无障碍树按语义定位，
读表时对 scroll area 索引做自校准（1..6 尝试取非空行）。

数据流: probe_client() → fetch_snapshot() → parse_snapshot() → run_pipeline()
上游消费: position_service.ths_sync() 编排后写入 update_positions + ths_trades。
只读约束：本模块只做导航与读取，绝不触发下单/撤单/改单，不读写账号密码。
"""

from __future__ import annotations

import os
import subprocess
from typing import Optional

APP_NAME = "同花顺"
OSASCRIPT = "/usr/bin/osascript"


class ThsError(Exception):
    """同花顺直连错误（带错误码，供前端/上层区分处理）。"""

    def __init__(self, code: str, message: str, **extra) -> None:
        super().__init__(message)
        self.code = code
        self.extra = extra


def run_osascript(script: str, timeout: float = 90.0) -> str:
    """执行 AppleScript，返回去除首尾空白的 stdout。

    失败按 stderr 细分错误码：
      osascript_permission — 无障碍权限未授权
      osascript_timeout   — 执行超时（同花顺窗口卡死/加载慢）
      osascript_error     — 其他脚本执行错误
    """
    try:
        proc = subprocess.run(
            [OSASCRIPT, "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise ThsError(
            "osascript_timeout",
            f"osascript 执行超时（>{timeout:.0f}s），同花顺可能未响应或加载缓慢",
        ) from None
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        if "not allowed assistive access" in stderr or "assistive access" in stderr.lower():
            code = "osascript_permission"
            msg = (
                "osascript 无辅助功能权限。请到 系统设置→隐私与安全性→辅助功能，"
                f"勾选「{os.path.basename(os.environ.get('TERM_PROGRAM', '终端'))}」与「osascript」后重试"
            )
        else:
            code = "osascript_error"
            msg = f"osascript 执行失败: {stderr or proc.stdout or '未知错误'}"
        raise ThsError(code, msg, stderr=stderr) from None
    return (proc.stdout or "").strip()


def parse_probe_output(text: str) -> dict:
    """解析 probe AppleScript 输出（`|` 分隔的 key=value 字段）。

    已知字段: app_running(bool) / window / buttons(list) / login(guest|logged_in|unknown)。
    未知字段忽略；缺失字段用默认值，保证调用方总能取到结构。
    """
    result: dict = {"app_running": False, "window": "", "buttons": [], "login": "unknown"}
    for part in text.split("|"):
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        key, value = key.strip(), value.strip()
        if key == "app_running":
            result["app_running"] = value.lower() in ("true", "1", "yes")
        elif key == "window":
            result["window"] = value
        elif key == "buttons":
            result["buttons"] = [b for b in value.split(",") if b.strip()]
        elif key == "login":
            result["login"] = value if value else "unknown"
    return result
```

- [ ] **Step 4: 运行确认通过**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_fetch -v`
Expected: PASS — 6 tests OK

- [ ] **Step 5: Commit**

```bash
git add momentum-dashboard/ths_fetch.py tests/test_ths_fetch.py
git commit -m "ths_fetch: 错误类型/osascript执行器/probe输出解析"
```

---

### Task 3: ths_fetch.py — probe_client（进程/登录态/按钮定位）

**Files:**
- Modify: `momentum-dashboard/ths_fetch.py`
- Test: `tests/test_ths_fetch.py`（追加）

**Interfaces:**
- Consumes: `run_osascript`、`parse_probe_output`、`APP_NAME`（Task 2）。
- Produces:
  - `PROBE_SCRIPT: str` — probe AppleScript（激活同花顺、读窗口标题与全部按钮 AXTitle、判登录态）。
  - `probe_client(timeout: float = 90.0) -> dict` — 返回 `{"app_running", "window", "buttons", "login", "mode"}`；`mode` ∈ `{"real","sim","unknown"}`（buttons 含「模拟」→ sim，否则 real）。
  - `_probe_login(buttons: list[str], window: str) -> str` — 纯逻辑：按钮含「游客登录」→ guest；含「退出」→ logged_in；否则 unknown（单测覆盖）。

- [ ] **Step 1: 追加失败测试**

在 `tests/test_ths_fetch.py` 追加：

```python
from ths_fetch import ThsError, _probe_login, parse_probe_output, probe_client, run_osascript


class ProbeLoginTest(unittest.TestCase):
    def test_guest_detected(self):
        self.assertEqual(_probe_login(["游客登录", "登录"], "同花顺"), "guest")

    def test_logged_in_detected(self):
        self.assertEqual(_probe_login(["A股", "退出"], "同花顺"), "logged_in")

    def test_unknown_when_no_signal(self):
        self.assertEqual(_probe_login(["行情", "自选"], "同花顺"), "unknown")


class ProbeClientTest(unittest.TestCase):
    def test_returns_parsed_probe_with_mode(self):
        raw = ("app_running=true|window=同花顺|"
               "buttons=交易,行情,自选,A股,模拟,游客登录|login=guest")
        with mock.patch("ths_fetch.run_osascript", return_value=raw) as m:
            info = probe_client()
        self.assertEqual(info["login"], "guest")
        self.assertEqual(info["mode"], "sim")  # 按钮含「模拟」
        self.assertTrue(m.called)

    def test_mode_real_when_no_sim_button(self):
        raw = "app_running=true|buttons=交易,A股,退出|login=logged_in"
        with mock.patch("ths_fetch.run_osascript", return_value=raw):
            info = probe_client()
        self.assertEqual(info["mode"], "real")
        self.assertEqual(info["login"], "logged_in")
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_fetch -v`
Expected: FAIL — `ImportError: cannot import name 'probe_client'`

- [ ] **Step 3: 实现**

在 `momentum-dashboard/ths_fetch.py` 追加：

```python
PROBE_SCRIPT = f"""
on run
  tell application "System Events"
    set appRunning to exists (processes whose name is "{APP_NAME}")
    if not appRunning then
      return "app_running=false"
    end if
  end tell
  tell application "{APP_NAME}" to activate
  delay 0.6
  tell application "System Events"
    tell process "{APP_NAME}"
      set winTitle to ""
      try
        set winTitle to value of attribute "AXTitle" of window 1
      end try
      set btnTitles to ""
      try
        set btnTitles to value of attribute "AXTitle" of every button of window 1
      end try
      set btnText to ""
      try
        set btnText to btnTitles as text
      end try
      set loginTag to "unknown"
      if btnText contains "游客登录" then
        set loginTag to "guest"
      else if btnText contains "退出" then
        set loginTag to "logged_in"
      end if
    end tell
  end tell
  return "app_running=true|window=" & winTitle & "|buttons=" & btnText & "|login=" & loginTag
end run
"""


def _probe_login(buttons: list[str], window: str) -> str:
    """从按钮标题推断登录态：游客登录 → guest；含退出 → logged_in；否则 unknown。"""
    text = " ".join(buttons or []) + " " + (window or "")
    if "游客登录" in text:
        return "guest"
    if "退出" in text:
        return "logged_in"
    return "unknown"


def probe_client(timeout: float = 90.0) -> dict:
    """探测同花顺客户端：进程是否存在、登录态、主窗口按钮集合、实盘/模拟模式。"""
    text = run_osascript(PROBE_SCRIPT, timeout=timeout)
    info = parse_probe_output(text)
    info["login"] = _probe_login(info.get("buttons"), info.get("window"))
    info["mode"] = "sim" if "模拟" in (info.get("buttons") or []) else "real"
    return info
```

- [ ] **Step 4: 运行确认通过**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_fetch -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add momentum-dashboard/ths_fetch.py tests/test_ths_fetch.py
git commit -m "ths_fetch: probe_client 探测进程/登录态/模式"
```

---

### Task 4: ths_fetch.py — fetch_snapshot（导航读表，scroll area 自校准）

**Files:**
- Modify: `momentum-dashboard/ths_fetch.py`
- Test: `tests/test_ths_fetch.py`（追加）

**Interfaces:**
- Consumes: `APP_NAME`、`run_osascript`、`ThsError`（Task 2）。
- Produces:
  - `READ_SCRIPT_TEMPLATE: str` — 导航点击序列 + 对每个 scroll area 1..6 读「表头 + 每行 static text」，取首个非空行集合。
  - `fetch_snapshot(probe: dict, timeout: float = 120.0) -> dict` — 返回：
    ```
    {"mode", "account_rows", "holding_headers", "holding_rows",
     "order_headers", "order_rows", "deal_headers", "deal_rows"}
    ```
    任一页读空 → 该页 headers=[] / rows=[]（不抛错）。
  - `_nav_script(buttons: list[str], page: str) -> str` — 生成到指定页的点击脚本（按钮标题已在 probe 里确认存在才传入）。
  - `_parse_table_output(text: str) -> tuple[list[str], list[list[str]]]` — 解析 `headers|ROWS|...` 输出（纯逻辑，单测覆盖）。

- [ ] **Step 1: 追加失败测试**

在 `tests/test_ths_fetch.py` 追加：

```python
from ths_fetch import ThsError, _parse_table_output, fetch_snapshot, parse_probe_output, probe_client


class ParseTableOutputTest(unittest.TestCase):
    def test_headers_and_rows(self):
        headers, rows = _parse_table_output(
            "代码,名称,持仓|ROWS|510300,300ETF,1000|159915,创业板,200"
        )
        self.assertEqual(headers, ["代码", "名称", "持仓"])
        self.assertEqual(rows, [["510300", "300ETF", "1000"], ["159915", "创业板", "200"]])

    def test_no_rows(self):
        headers, rows = _parse_table_output("代码,名称|ROWS|")
        self.assertEqual(headers, ["代码", "名称"])
        self.assertEqual(rows, [])


class FetchSnapshotTest(unittest.TestCase):
    def test_reads_four_pages(self):
        probe = {"app_running": True, "login": "logged_in", "mode": "real",
                 "buttons": ["交易", "A股", "股票", "持仓", "委托", "成交"]}
        fake_outputs = [
            "总资产,123456.78|ROWS|可用资金,5000.00",       # account (scroll area 1)
            "代码,名称,持仓|ROWS|510300,300ETF,1000",      # holdings
            "时间,代码,操作,状态|ROWS|09:30,510300,买入,已成",  # orders
            "时间,代码,成交价|ROWS|09:31,510300,4.10",       # deals
        ]
        with mock.patch("ths_fetch.run_osascript", side_effect=fake_outputs) as m:
            raw = fetch_snapshot(probe)
        self.assertEqual(len(m.call_args_list), 4)
        self.assertEqual(raw["holding_rows"], [["510300", "300ETF", "1000"]])
        self.assertEqual(raw["order_rows"], [["09:30", "510300", "买入", "已成"]])
        self.assertEqual(raw["account_rows"], [["总资产", "123456.78"], ["可用资金", "5000.00"]])

    def test_guest_raises(self):
        probe = {"app_running": True, "login": "guest", "mode": "real", "buttons": []}
        with self.assertRaises(ThsError) as ctx:
            fetch_snapshot(probe)
        self.assertEqual(ctx.exception.code, "not_logged_in")
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_fetch -v`
Expected: FAIL — `ImportError: cannot import name 'fetch_snapshot'`

- [ ] **Step 3: 实现**

在 `momentum-dashboard/ths_fetch.py` 追加：

```python
def _parse_table_output(text: str) -> tuple[list[str], list[list[str]]]:
    """解析读表 AppleScript 输出：`headers|ROWS|row1|row2...`。

    返回 (表头列表, 行列表)；空行/空表头容错。
    """
    if "|ROWS|" not in text:
        return [], []
    head_part, _, rows_part = text.partition("|ROWS|")
    headers = [h.strip() for h in head_part.split(",") if h.strip()]
    rows = []
    for line in rows_part.split("|"):
        cells = [c.strip() for c in line.split(",")]
        if cells and not (len(cells) == 1 and cells[0] == ""):
            rows.append(cells)
    return headers, rows


def _nav_click(applescript_parts: list[str]) -> str:
    """把 [按钮标题] 序列展开成『逐个 try-click』的 AppleScript 片段。"""
    clicks = []
    for title in applescript_parts:
        clicks.append(
            f'      try\n'
            f'        click button "{title}" of window 1\n'
            f'      end try'
        )
    return "\n".join(clicks)


READ_SCRIPT_TEMPLATE = """
on run
  tell application "{app}" to activate
  delay 0.4
  tell application "System Events"
    tell process "{app}"
{nav}
      delay 0.3
      set headers to ""
      set rows to ""
      repeat with areaIdx from 1 to 6
        try
          set candHeaders to value of attribute "AXTitle" of button of group 1 of table 1 of scroll area areaIdx of window 1
          set candRows to value of every static text of every row of table 1 of scroll area areaIdx of window 1
          if (count of candRows) > 0 then
            set headers to candHeaders
            set rows to candRows
            exit repeat
          end if
        end try
      end repeat
      set headText to ""
      try
        set headText to headers as text
      end try
      set rowText to ""
      try
        set rowText to rows as text
      end try
    end tell
  end tell
  return headText & "|ROWS|" & rowText
end run
"""


def _account_script(app: str) -> str:
    """账户卡片读取：scroll area 1 直接读，不导航到子 tab。"""
    return f"""
on run
  tell application "{app}" to activate
  delay 0.4
  tell application "System Events"
    tell process "{app}"
      set rows to ""
      try
        set rows to value of every static text of every UI element of every row of table 1 of scroll area 1 of window 1
      end try
      set rowText to ""
      try
        set rowText to rows as text
      end try
    end tell
  end tell
  return "|ROWS|" & rowText
end run
"""


def fetch_snapshot(probe: dict, timeout: float = 120.0) -> dict:
    """按 probe 结果导航读取账户/持仓/委托/成交四块原始行文本。

    probe.buttons 是主窗口按钮集合，本函数只点击其中已存在的标题（自校准），
    不依赖硬编码索引。scroll area 索引由脚本内 1..6 自校准。
    """
    if not probe.get("app_running"):
        raise ThsError("app_not_running", "同花顺客户端未运行，请先启动并登录")
    if probe.get("login") == "guest":
        raise ThsError("not_logged_in", "同花顺当前为游客登录，请先登录账号")

    buttons = probe.get("buttons") or []
    mode = probe.get("mode", "real")
    # 导航序列：交易入口 → 板块页(A股/模拟) → 资产页(股票/科创板盘后/创业板盘后)
    trade_entry = next((b for b in buttons if b in ("交易", "交易中心")), None)
    board = "模拟" if mode == "sim" else "A股"
    asset = next((b for b in buttons if b in ("股票", "科创板盘后", "创业板盘后")), "股票")

    nav_account = [t for t in (trade_entry, board, asset) if t]
    nav_hold = [t for t in (trade_entry, board, asset, "持仓") if t]
    nav_order = [t for t in (trade_entry, board, asset, "委托") if t]
    nav_deal = [t for t in (trade_entry, board, asset, "成交") if t]

    account_rows = []
    try:
        acct_text = run_osascript(_account_script(APP_NAME), timeout=timeout)
        _, account_rows = _parse_table_output(acct_text)
    except ThsError:
        account_rows = []

    def _read_page(nav: list[str]) -> tuple[list[str], list[list[str]]]:
        script = READ_SCRIPT_TEMPLATE.format(
            app=APP_NAME, nav=_nav_click(nav)
        )
        text = run_osascript(script, timeout=timeout)
        return _parse_table_output(text)

    holding_headers, holding_rows = _read_page(nav_hold)
    order_headers, order_rows = _read_page(nav_order)
    deal_headers, deal_rows = _read_page(nav_deal)
    return {
        "mode": mode,
        "account_rows": account_rows,
        "holding_headers": holding_headers,
        "holding_rows": holding_rows,
        "order_headers": order_headers,
        "order_rows": order_rows,
        "deal_headers": deal_headers,
        "deal_rows": deal_rows,
    }
```

- [ ] **Step 4: 运行确认通过**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_fetch -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add momentum-dashboard/ths_fetch.py tests/test_ths_fetch.py
git commit -m "ths_fetch: fetch_snapshot 导航读表 + scroll area 自校准"
```

---

### Task 5: ths_fetch.py — parse_snapshot（表头映射 → 结构化）

**Files:**
- Modify: `momentum-dashboard/ths_fetch.py`
- Test: `tests/test_ths_fetch.py`（追加）

**Interfaces:**
- Consumes: `fetch_snapshot` 的 raw dict（Task 4）。
- Produces:
  - `parse_snapshot(raw: dict, today: str | None = None) -> dict` — 返回 **update_positions 兼容的 verified dict**：
    ```
    {"account_summary": {...含 issues},
     "holdings": [每项含 code/name/shares/available/price/cost/market_value/pnl/
                   pnl_pct/weight_pct/daily_pnl/source="同花顺"/verified=True/
                   status/errors/warnings],
     "orders": [委托行，ths_trades entrust 字段集],
     "trades": [快照兼容 trade {date,action,code,name,price,shares,amount} + 成交扩展字段],
     "cross_validation": [], "status": "ok"|"warn"|"error", "counts": {...},
     "verified_at": iso}
    ```
  - `_build_col_map(headers: list[str], aliases: dict[str, str]) -> list[str]` — 表头→规范字段列表（未知列映射为空串，纯逻辑可测）。
  - `_parse_num(raw) -> float | None` — 去千分位/`--`/正负号后转 float。
  - 模块常量 `HOLDING_ALIASES / ORDER_ALIASES / DEAL_ALIASES / ACCOUNT_ALIASES`。

- [ ] **Step 1: 追加失败测试**

在 `tests/test_ths_fetch.py` 追加：

```python
from ths_fetch import HOLDING_ALIASES, _build_col_map, _parse_num, parse_snapshot


class ColMapTest(unittest.TestCase):
    def test_maps_known_and_skips_unknown(self):
        fields = _build_col_map(["代码", "名称", "持仓", "现价", "市盈率"], HOLDING_ALIASES)
        self.assertEqual(fields, ["code", "name", "shares", "price", ""])

    def test_no_headers(self):
        self.assertEqual(_build_col_map([], HOLDING_ALIASES), [])


class ParseNumTest(unittest.TestCase):
    def test_parse_variants(self):
        self.assertEqual(_parse_num("4,100.000"), 4100.0)
        self.assertEqual(_parse_num("-1,234.50"), -1234.5)
        self.assertEqual(_parse_num("--"), None)
        self.assertEqual(_parse_num(""), None)
        self.assertAlmostEqual(_parse_num("+5.88%"), 5.88)


class ParseSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.raw = {
            "mode": "real",
            "account_rows": [
                ["总资产", "123,456.78"], ["证券市值", "100,000.00"],
                ["可用资金", "23,456.78"], ["持仓盈亏", "1,234.50"],
                ["当日盈亏", "56.70"],
            ],
            "holding_headers": ["代码", "名称", "持仓", "可用", "现价", "成本", "市值", "盈亏", "盈亏率"],
            "holding_rows": [["510300", "300ETF", "1000", "500", "4.100", "3.900", "4100.000", "200.000", "5.13"]],
            "order_headers": ["时间", "代码", "名称", "操作", "委托价", "委托数量", "状态", "合同编号", "可撤"],
            "order_rows": [["09:30:00", "510300", "300ETF", "买入", "4.100", "1000", "已成", "A001", "0"]],
            "deal_headers": ["时间", "代码", "名称", "操作", "成交价", "成交数量", "成交金额", "费用", "合同编号"],
            "deal_rows": [["09:31:00", "510300", "300ETF", "买入", "4.100", "1000", "4100.000", "5.00", "D001"]],
        }

    def test_parses_holdings_and_account(self):
        verified = parse_snapshot(self.raw, today="2026-08-25")
        self.assertEqual(verified["status"], "ok")
        h = verified["holdings"][0]
        self.assertEqual(h["code"], "510300")
        self.assertEqual(h["shares"], 1000)
        self.assertAlmostEqual(h["price"], 4.1)
        self.assertEqual(h["source"], "同花顺")
        self.assertTrue(h["verified"])
        self.assertEqual(verified["account_summary"]["total_assets"], 123456.78)

    def test_parses_orders_and_trades(self):
        verified = parse_snapshot(self.raw, today="2026-08-25")
        self.assertEqual(verified["orders"][0]["kind"], "entrust")
        self.assertEqual(verified["orders"][0]["contract_no"], "A001")
        self.assertEqual(verified["trades"][0]["kind"], "deal")
        self.assertEqual(verified["trades"][0]["action"], "buy")

    def test_empty_holdings_still_ok(self):
        raw = {**self.raw, "holding_headers": ["代码"], "holding_rows": []}
        verified = parse_snapshot(raw, today="2026-08-25")
        self.assertEqual(verified["holdings"], [])
        self.assertEqual(verified["status"], "ok")

    def test_bad_holding_code_flags_warn(self):
        raw = {**self.raw, "holding_rows": [["ABCDEF", "300ETF", "1000", "500", "4.1", "3.9", "4100", "200", "5.13"]]}
        verified = parse_snapshot(raw, today="2026-08-25")
        self.assertEqual(verified["status"], "warn")
        self.assertIn("代码格式", verified["holdings"][0]["warnings"][0])
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_fetch -v`
Expected: FAIL — `ImportError: cannot import name 'parse_snapshot'`

- [ ] **Step 3: 实现**

在 `momentum-dashboard/ths_fetch.py` 追加：

```python
import re
from datetime import datetime

_NUM_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_PCT_RE = re.compile(r"([-+]?[0-9]+(?:\.[0-9]+)?)%")

HOLDING_ALIASES = {
    "代码": "code", "名称": "name", "持仓": "shares", "可用": "available",
    "现价": "price", "成本": "cost", "市值": "market_value", "盈亏": "pnl",
    "盈亏率": "pnl_pct", "当日盈亏": "daily_pnl", "占仓位": "weight_pct",
}
ORDER_ALIASES = {
    "时间": "trade_time", "代码": "code", "名称": "name", "操作": "side",
    "委托价": "price", "委托数量": "shares", "委托金额": "amount",
    "成交价": "deal_price", "成交数量": "deal_shares", "成交金额": "deal_amount",
    "状态": "status", "合同编号": "contract_no", "可撤": "revocable",
}
DEAL_ALIASES = {
    "时间": "trade_time", "代码": "code", "名称": "name", "操作": "side",
    "成交价": "price", "成交数量": "shares", "成交金额": "amount",
    "费用": "fee", "合同编号": "contract_no",
}
ACCOUNT_ALIASES = {
    "总资产": "total_assets", "证券市值": "securities_value",
    "可用资金": "available_cash", "可取资金": "withdrawable",
    "持仓盈亏": "total_pnl", "当日盈亏": "daily_pnl",
}
SIDE_ALIASES = {"买入": "buy", "买": "buy", "卖出": "sell", "卖": "sell"}


def _build_col_map(headers: list[str], aliases: dict[str, str]) -> list[str]:
    """把表头标题映射为规范字段名；未知列映射为空串（解析时跳过）。"""
    return [aliases.get(h.strip(), "") for h in (headers or [])]


def _parse_num(raw) -> float | None:
    """解析金额/价格文本：去千分位、容忍 +% / -% / -- 等展示格式。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text in ("--", "-", "—"):
        return None
    m = _PCT_RE.search(text)
    if m:
        return float(m.group(1))
    nums = _NUM_RE.findall(text.replace(",", ""))
    if not nums:
        return None
    value = float(nums[0])
    return -value if text.lstrip().startswith("-") and value > 0 else value


def _side(raw) -> str | None:
    if not raw:
        return None
    text = str(raw).strip()
    return SIDE_ALIASES.get(text) or text.lower()


def _row_to_obj(fields: list[str], cells: list[str]) -> dict:
    """按 col_map 生成的字段列表把一行单元格转成 {field: raw}。"""
    obj: dict = {}
    for field, cell in zip(fields, cells):
        if field:
            obj[field] = cell
    return obj


def parse_snapshot(raw: dict, today: str | None = None) -> dict:
    """把 fetch_snapshot 的原始行文本解析成 update_positions 兼容的 verified dict。"""
    today = today or datetime.now().strftime("%Y-%m-%d")

    # --- 账户汇总 ---
    summary_issues: list[str] = []
    summary: dict = {}
    acct_fields = [_build_col_map([r[0] for r in raw.get("account_rows", [])], ACCOUNT_ALIASES)]
    # account_rows 为 [label, value] 双列，先拆成 header/value 两列
    acct_vals = [r[1] if len(r) > 1 else "" for r in raw.get("account_rows", [])]
    acct_map = {}
    for row in raw.get("account_rows", []):
        if len(row) >= 2:
            acct_map[row[0].strip()] = row[1]
    for label, field in ACCOUNT_ALIASES.items():
        val = _parse_num(acct_map.get(label))
        if val is not None:
            summary[field] = round(val, 3)
    sec_value = summary.get("securities_value")
    total_assets = summary.get("total_assets")
    summary["position_ratio"] = (
        round(sec_value / total_assets * 100, 2)
        if sec_value is not None and total_assets
        else None
    )
    summary["issues"] = summary_issues

    # --- 持仓 ---
    holding_fields = _build_col_map(raw.get("holding_headers", []), HOLDING_ALIASES)
    holdings: list[dict] = []
    for cells in raw.get("holding_rows", []):
        obj = _row_to_obj(holding_fields, cells)
        code = str(obj.get("code") or "").strip()
        errors: list[str] = []
        warnings: list[str] = []
        if not re.fullmatch(r"\d{6}", code):
            errors.append(f"代码格式非法: {code!r}")
        shares = int(_parse_num(obj.get("shares")) or 0)
        if shares <= 0:
            errors.append("持仓数量缺失或非法")
        price = _parse_num(obj.get("price"))
        market_value = _parse_num(obj.get("market_value"))
        pnl = _parse_num(obj.get("pnl"))
        pnl_pct = _parse_num(obj.get("pnl_pct"))
        if price and shares and market_value:
            calc_mv = round(price * shares, 2)
            diff = abs(market_value - calc_mv) / max(market_value, 1.0)
            if diff > 0.02:
                warnings.append(
                    f"市值与现价×数量偏差 {diff * 100:.1f}%"
                    f"（市值 {market_value} vs 计算 {calc_mv}）"
                )
        weight = (
            round(market_value / total_assets * 100, 2)
            if market_value is not None and total_assets
            else None
        )
        status = "error" if errors else "warn" if warnings else "ok"
        holdings.append({
            "code": code,
            "name": obj.get("name"),
            "shares": shares,
            "available": int(_parse_num(obj.get("available")) or 0),
            "price": price,
            "cost": _parse_num(obj.get("cost")),
            "market_value": market_value,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
            "daily_pnl": _parse_num(obj.get("daily_pnl")),
            "weight_pct": weight,
            "source": "同花顺",
            "verified": True,
            "status": status,
            "errors": errors,
            "warnings": warnings,
            "issues": errors + warnings,
        })

    # --- 委托（ths_trades entrust）---
    order_fields = _build_col_map(raw.get("order_headers", []), ORDER_ALIASES)
    orders: list[dict] = []
    for cells in raw.get("order_rows", []):
        obj = _row_to_obj(order_fields, cells)
        orders.append({
            "kind": "entrust",
            "trade_date": today,
            "trade_time": obj.get("trade_time"),
            "code": str(obj.get("code") or "").strip(),
            "name": obj.get("name"),
            "side": _side(obj.get("side")),
            "price": _parse_num(obj.get("price") or obj.get("deal_price")),
            "shares": int(_parse_num(obj.get("shares")) or 0),
            "amount": _parse_num(obj.get("amount") or obj.get("deal_amount")),
            "status": obj.get("status"),
            "contract_no": obj.get("contract_no"),
            "fee": None,
            "revocable": 1 if str(obj.get("revocable")) not in ("", "0", "false", "False") else 0,
            "raw_row": ",".join(cells),
            "source": "同花顺",
        })

    # --- 成交（快照兼容 trades + ths_trades deal）---
    deal_fields = _build_col_map(raw.get("deal_headers", []), DEAL_ALIASES)
    trades: list[dict] = []
    for cells in raw.get("deal_rows", []):
        obj = _row_to_obj(deal_fields, cells)
        action = _side(obj.get("side"))
        trades.append({
            "kind": "deal",
            "trade_date": today,
            "trade_time": obj.get("trade_time"),
            "date": today,
            "action": action,
            "code": str(obj.get("code") or "").strip(),
            "name": obj.get("name"),
            "price": _parse_num(obj.get("price")),
            "shares": int(_parse_num(obj.get("shares")) or 0),
            "amount": _parse_num(obj.get("amount")),
            "fee": _parse_num(obj.get("fee")),
            "contract_no": obj.get("contract_no"),
            "raw_row": ",".join(cells),
            "source": "同花顺",
        })

    holdings_errors = sum(1 for h in holdings if h["status"] == "error")
    holdings_warn = sum(1 for h in holdings if h["status"] == "warn")
    status = "error" if (holdings_errors or summary_issues) else "warn" if holdings_warn else "ok"
    return {
        "account_summary": summary,
        "holdings": holdings,
        "orders": orders,
        "trades": trades,
        "cross_validation": [],
        "status": status,
        "counts": {
            "holdings": len(holdings),
            "orders": len(orders),
            "trades": len(trades),
            "holdings_ok": sum(1 for h in holdings if h["status"] == "ok"),
            "holdings_warn": holdings_warn,
            "holdings_error": holdings_errors,
        },
        "verified_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
```

- [ ] **Step 4: 运行确认通过**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_fetch -v`
Expected: PASS（若 `test_empty_holdings_still_ok` 因 `holding_fields` 为 `["code"]` 且 `acct_vals` 变量未用到告警，忽略即可）

- [ ] **Step 5: Commit**

```bash
git add momentum-dashboard/ths_fetch.py tests/test_ths_fetch.py
git commit -m "ths_fetch: parse_snapshot 表头映射解析账户/持仓/委托/成交"
```

---

### Task 6: ths_fetch.py — run_pipeline（编排 + 自检）

**Files:**
- Modify: `momentum-dashboard/ths_fetch.py`
- Test: `tests/test_ths_fetch.py`（追加）

**Interfaces:**
- Consumes: `probe_client` / `fetch_snapshot` / `parse_snapshot`（Task 3-5），可注入以单测。
- Produces:
  - `run_pipeline(probe=None, fetch=None, parse=None, today=None) -> dict` — 依次探测→取数→解析；`status=="error"` 时抛 `ThsError("verify_failed", ...)`（自动直写前阻断）；返回 verified dict。

- [ ] **Step 1: 追加失败测试**

在 `tests/test_ths_fetch.py` 追加：

```python
from ths_fetch import ThsError, run_pipeline


class RunPipelineTest(unittest.TestCase):
    def test_ok_path_returns_verified(self):
        probe = {"app_running": True, "login": "logged_in", "mode": "real",
                 "buttons": ["交易", "A股", "股票", "持仓", "委托", "成交"]}
        raw = {
            "mode": "real",
            "account_rows": [["总资产", "100000.00"], ["证券市值", "80000.00"]],
            "holding_headers": ["代码", "名称", "持仓", "现价", "市值"],
            "holding_rows": [["510300", "300ETF", "1000", "4.100", "4100.000"]],
            "order_headers": [], "order_rows": [],
            "deal_headers": [], "deal_rows": [],
        }
        verified = run_pipeline(
            probe=lambda: probe, fetch=lambda p: raw, parse=parse_snapshot,
            today="2026-08-25",
        )
        self.assertEqual(verified["status"], "ok")
        self.assertEqual(verified["holdings"][0]["code"], "510300")

    def test_verify_error_raises(self):
        probe = {"app_running": True, "login": "logged_in", "mode": "real", "buttons": []}
        raw = {
            "mode": "real",
            "account_rows": [],
            "holding_headers": ["代码", "名称", "持仓"],
            "holding_rows": [["ABC", "坏代码", "0"]],  # 代码非法 + 数量0 → error
            "order_headers": [], "order_rows": [],
            "deal_headers": [], "deal_rows": [],
        }
        with self.assertRaises(ThsError) as ctx:
            run_pipeline(probe=lambda: probe, fetch=lambda p: raw, parse=parse_snapshot,
                         today="2026-08-25")
        self.assertEqual(ctx.exception.code, "verify_failed")

    def test_guest_probe_raises_before_fetch(self):
        probe = {"app_running": True, "login": "guest", "mode": "real", "buttons": []}
        with self.assertRaises(ThsError) as ctx:
            run_pipeline(probe=lambda: probe)
        self.assertEqual(ctx.exception.code, "not_logged_in")
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_fetch -v`
Expected: FAIL — `ImportError: cannot import name 'run_pipeline'`

- [ ] **Step 3: 实现**

在 `momentum-dashboard/ths_fetch.py` 追加：

```python
def run_pipeline(probe=None, fetch=None, parse=None, today: str | None = None) -> dict:
    """直连管线：probe → fetch → parse → 自检 → verified dict。

    probe/fetch/parse 可注入（默认用本模块实现），便于单测。
    status=="error" 时抛 ThsError("verify_failed")，阻断自动直写。
    """
    probe = probe or probe_client
    fetch = fetch or fetch_snapshot
    parse = parse or parse_snapshot

    info = probe()
    if not info.get("app_running"):
        raise ThsError("app_not_running", "同花顺客户端未运行，请先启动并登录")
    if info.get("login") == "guest":
        raise ThsError("not_logged_in", "同花顺当前为游客登录，请先登录账号")

    raw = fetch(info)
    verified = parse(raw, today=today)
    if verified["status"] == "error":
        issues = [
            " / ".join(h.get("issues") or [])
            for h in verified.get("holdings") or []
            if h.get("status") == "error"
        ]
        raise ThsError(
            "verify_failed",
            "同花顺数据自检未通过，已取消写入：" + ("；".join(issues) or "存在非法持仓"),
            status=verified["status"],
            counts=verified.get("counts"),
        )
    return verified
```

- [ ] **Step 4: 运行确认通过**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_fetch -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add momentum-dashboard/ths_fetch.py tests/test_ths_fetch.py
git commit -m "ths_fetch: run_pipeline 编排管线 + 自检阻断"
```

---

### Task 7: position_service.ths_sync() — 自动直写编排

**Files:**
- Modify: `momentum-dashboard/services/position_service.py`
- Test: `tests/test_ths_fetch.py`（追加 service 层测试）

**Interfaces:**
- Consumes: `ths_fetch.run_pipeline`（Task 6）、`positions_parser.update_positions`、`db.save_ths_trades`（Task 1）。
- Produces:
  - `position_service.ths_sync() -> dict` — 返回 `{"ok": True, "verified": {...}, "snapshot": {...}, "trades_written": int}`；异常抛 `ThsError`/`RuntimeError`，由上层转 HTTP 错误。

- [ ] **Step 1: 追加失败测试**

在 `tests/test_ths_fetch.py` 追加：

```python
from services import position_service


class ThsSyncTest(unittest.TestCase):
    def test_auto_writes_and_saves_trades(self):
        verified = {
            "status": "ok", "account_summary": {"total_assets": 100000.0},
            "holdings": [{"code": "510300", "status": "ok"}],
            "orders": [{"kind": "entrust", "trade_date": "2026-08-25"}],
            "trades": [], "cross_validation": [], "counts": {}, "verified_at": "…",
        }
        snapshot = {"date": "2026-08-25", "holdings": []}
        with mock.patch("ths_fetch.run_pipeline", return_value=verified), \
             mock.patch("positions_parser.update_positions", return_value=snapshot) as up, \
             mock.patch("db.save_ths_trades", return_value=1) as st:
            result = position_service.ths_sync()
        up.assert_called_once()
        self.assertEqual(up.call_args.args[1], "同花顺直连")
        st.assert_called_once_with(verified["orders"], verified["trades"])
        self.assertTrue(result["ok"])

    def test_trades_write_failure_does_not_block(self):
        verified = {"status": "ok", "orders": [], "trades": []}
        with mock.patch("ths_fetch.run_pipeline", return_value=verified), \
             mock.patch("positions_parser.update_positions", return_value={"date": "…"}), \
             mock.patch("db.save_ths_trades", side_effect=RuntimeError("db down")):
            result = position_service.ths_sync()
        self.assertTrue(result["ok"])
        self.assertEqual(result["trades_written"], 0)
        self.assertIn("trades_error", result)
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_fetch -v`
Expected: FAIL — `AttributeError: module 'services.position_service' has no attribute 'ths_sync'`

- [ ] **Step 3: 实现**

在 `momentum-dashboard/services/position_service.py` 末尾追加：

```python
def ths_sync() -> dict:
    """同花顺直连自动直写：管线 → 持仓/账户/快照 → 委托/成交流水。

    语义：
      - 数据自检失败（run_pipeline 抛 ThsError）→ 向上抛，不写库，旧快照保留。
      - update_positions 写库失败 → 抛 RuntimeError，旧快照保留。
      - 委托/成交写 ths_trades 失败 → 记日志降级，不阻塞持仓写库（次要数据）。
    """
    import logging
    log = logging.getLogger("momentum-dashboard")

    from ths_fetch import ThsError, run_pipeline
    from positions_parser import update_positions

    verified = run_pipeline()
    snapshot = update_positions(verified, source_note="同花顺直连")

    trades_written = 0
    trades_error = None
    try:
        from db import save_ths_trades
        trades_written = save_ths_trades(
            verified.get("orders") or [], verified.get("trades") or []
        )
    except Exception as exc:  # noqa: BLE001
        trades_error = str(exc)
        log.warning("THS 委托/成交写库失败（不阻塞持仓）: %s", exc)

    return {
        "ok": True,
        "verified": verified,
        "snapshot": snapshot,
        "trades_written": trades_written,
        "trades_error": trades_error,
    }
```

- [ ] **Step 4: 运行确认通过**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest tests.test_ths_fetch -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add momentum-dashboard/services/position_service.py tests/test_ths_fetch.py
git commit -m "position_service: ths_sync 自动直写编排（委托/成交降级）"
```

---

### Task 8: server.py — GET /api/ths/fetch

**Files:**
- Modify: `momentum-dashboard/server.py`
- Test: 手动冒烟（curl）

**Interfaces:**
- Consumes: `position_service.ths_sync`（Task 7）、`ThsError`（Task 2）、现有 envelope（`{"ok","cached","stale","data"}`）。
- Produces:
  - `GET /api/ths/fetch` — 触发一次直连直写；`refresh=1` 语义与现有接口一致（本接口无缓存，恒 fresh）。
  - `ROUTES["/api/ths/fetch"] = api_ths_fetch`。

- [ ] **Step 1: 实现**

在 `momentum-dashboard/server.py` 的 `api_positions`（约 941 行）之后新增：

```python
def api_ths_fetch(params=None):
    """同花顺直连抓取并自动直写（账户/持仓/委托/成交）。"""
    from ths_fetch import ThsError
    from services.position_service import ths_sync
    _log("THS-FETCH 开始直连同花顺读取持仓", "INFO")
    try:
        result = ths_sync()
    except ThsError as exc:
        _log(f"THS-FETCH 失败 [{exc.code}]: {exc}", "ERROR")
        raise ValueError(f"{exc.code}: {exc}") from exc
    except Exception as exc:  # noqa: BLE001
        _log(f"THS-FETCH 失败: {exc}", "ERROR")
        raise
    verified = result.get("verified") or {}
    snapshot = result.get("snapshot") or {}
    holdings = len(verified.get("holdings") or [])
    orders = len(verified.get("orders") or [])
    trades = len(verified.get("trades") or [])
    _log(
        f"THS-FETCH 完成 持仓={holdings} 委托={orders} 成交={trades} "
        f"trades_written={result.get('trades_written')}",
        "INFO",
    )
    return {
        "ok": True,
        "cached": False,
        "stale": False,
        "server_time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "data": {
            "source": "同花顺直连",
            "date": snapshot.get("date"),
            "counts": verified.get("counts") or {},
            "trades_written": result.get("trades_written"),
            "trades_error": result.get("trades_error"),
            "summary": {
                "holdings": holdings,
                "orders": orders,
                "trades": trades,
            },
            "verified_status": verified.get("status"),
        },
    }
```

在 `ROUTES` 字典（约 2397 行）`"/api/positions"` 一行后追加：

```python
    "/api/ths/fetch": api_ths_fetch,
```

- [ ] **Step 2: 冒烟测试（无客户端场景）**

Run: 起测试实例（若已起则跳过）——`cd /Users/shimengqiang/IdeaProjects/public/ai-invest && DB_NAME=ai_invest_scratch nohup python3 momentum-dashboard/server.py --port 8766 --no-scheduler >/tmp/ths-srv.log 2>&1 &`，然后：

Run: `curl -s 'http://127.0.0.1:8766/api/ths/fetch'`
Expected: 400 且 body 含 `app_not_running` 或 `not_logged_in`（本机未开同花顺/游客态时）——证明路由挂载、错误透传正常。

- [ ] **Step 3: 重启生产实例并验证注册（用户操作，需确认）**

在用户确认后，重启生产 server（`kill 旧PID && nohup python3 momentum-dashboard/server.py >/tmp/server.log 2>&1 &`），`curl 'http://127.0.0.1:8765/api/ths/fetch'` 应返回 400（含明确错误码）而非 404。

- [ ] **Step 4: Commit**

```bash
git add momentum-dashboard/server.py
git commit -m "server: 新增 /api/ths/fetch 直连直写接口"
```

---

### Task 9: 前端持仓页按钮 + 状态展示

**Files:**
- Modify: `momentum-dashboard/static/index.html`（持仓 tab 工具栏）
- Modify: `momentum-dashboard/static/js/positions.js`
- Test: 手动浏览器验证

**Interfaces:**
- Consumes: `GET /api/ths/fetch`（Task 8）、现有 `api()` / `state` / `toast`（core.js）。
- Produces: 持仓页「直连同花顺刷新」按钮 + 状态 span + 成功后重渲染。

- [ ] **Step 1: 改 HTML**

在 `momentum-dashboard/static/index.html` 约 550-555 行的持仓工具栏（`pos-provider` 选择器与 `pos-upload-btn` 所在行）追加按钮与状态：

```html
          <button class="btn" id="ths-fetch-btn">直连同花顺刷新</button>
          <span class="muted" id="ths-fetch-status"></span>
```

- [ ] **Step 2: 改 JS**

在 `momentum-dashboard/static/js/positions.js` 顶部 import 处追加（若已有则合并）：

```js
import { api, applyEnvelope, state, toast } from "./core.js";
```

（`api`/`state`/`toast` 已在 import，无需改动。）

在 `renderPositions` 之后追加直连按钮绑定函数，并在文件底部导出/挂载：

```js
/* 同花顺直连刷新 */
function bindThsFetch() {
  const btn = $("#ths-fetch-btn");
  if (!btn) return;
  btn.addEventListener("click", async () => {
    const status = $("#ths-fetch-status");
    btn.disabled = true;
    status.textContent = "正在直连同花顺读取…";
    try {
      const body = await api("/api/ths/fetch", { refresh: 1, timeoutMs: 180000 });
      const d = body.data || {};
      status.textContent =
        `已更新（${d.date ? String(d.date).slice(0, 19) : "—"}）持仓 ${(d.counts || {}).holdings ?? "—"} 只 · ` +
        `委托 ${(d.summary || {}).orders ?? "—"} · 成交 ${(d.summary || {}).trades ?? "—"}` +
        (d.trades_error ? `（流水写库降级: ${d.trades_error}）` : "");
      await renderPositions();
      toast("同花顺直连更新成功");
    } catch (err) {
      status.textContent = "";
      toast(`同花顺直连失败: ${(err && err.message) || err}`, true);
    } finally {
      btn.disabled = false;
    }
  });
}
```

在文件末尾的导出语句追加 `bindThsFetch`；若文件无导出块，改为在末尾 `window.addEventListener("load", bindThsFetch)`（先确认 `positions.js` 现有导出/挂载方式，保持一致）。

- [ ] **Step 3: 浏览器验证**

起 8766 测试实例 → chrome 打开 `http://127.0.0.1:8766/#positions` → 确认「直连同花顺刷新」按钮出现、无 console error；点击后（本机未开同花顺）应弹 toast 报错且按钮恢复可用。

- [ ] **Step 4: Commit**

```bash
git add momentum-dashboard/static/index.html momentum-dashboard/static/js/positions.js
git commit -m "前端: 持仓页新增同花顺直连刷新按钮与状态"
```

---

### Task 10: 可选定时同步（默认关，env 门控）

**Files:**
- Modify: `momentum-dashboard/server.py`（main 中 scheduler 装配）
- Test: 手动验证 env 开关

**Interfaces:**
- Consumes: `position_service.ths_sync`（Task 7）、现有 `_SCHEDULER`（scheduler.py）。
- Produces: 环境变量 `THS_AUTO_SYNC=1` 时，把 scheduler 的 job 包装为「先跑原 signal 任务，收盘窗口 15:30-15:35 加跑一次 ths_sync」。

- [ ] **Step 1: 实现**

在 `momentum-dashboard/server.py` 的 main 中 scheduler 装配处（约 3690-3696 行）改为：

```python
    if scheduler_enabled:
        from scheduler import Scheduler
        _SCHEDULER = Scheduler(job=signal_svc.scheduled_job, log=_log, name="sched")
        if os.environ.get("THS_AUTO_SYNC", "0") == "1":
            from services.position_service import ths_sync

            def _job_with_ths():
                signal_svc.scheduled_job()
                try:
                    from datetime import datetime
                    now = datetime.now()
                    if now.hour == 15 and now.minute >= 30:
                        _log("THS-AUTO 盘后直连同花顺同步持仓", "INFO")
                        ths_sync()
                except Exception as exc:  # noqa: BLE001
                    _log(f"THS-AUTO 直连同步失败: {exc}", "ERROR")

            _SCHEDULER = Scheduler(job=_job_with_ths, log=_log, name="sched")
        _SCHEDULER.start()
```

- [ ] **Step 2: 验证开关**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && grep -n 'THS_AUTO_SYNC' momentum-dashboard/server.py`
Expected: 两处（env 读取 + 注释），默认关闭（未设置时走原 job）。

- [ ] **Step 3: Commit**

```bash
git add momentum-dashboard/server.py
git commit -m "scheduler: THS_AUTO_SYNC 可选盘后直连同花顺同步（默认关）"
```

---

### Task 11: 全量回归 + 真实客户端冒烟

**Files:**
- Test: 全部测试

- [ ] **Step 1: 全量单测**

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -m unittest discover -s tests -v 2>&1 | tail -8`
Expected: 全部 PASS（`test_db_mysql` 无库时跳过；`test_etf_market_data` 不加 `ETF_DATA_OFFLINE=1`）。

- [ ] **Step 2: DB 集成（scratch 库建表）**

Run: `mysql -u root -p123456 ai_invest_scratch < momentum-dashboard/schema_mysql.sql && mysql -u root -p123456 -e "SHOW TABLES LIKE 'ths_trades'" ai_invest_scratch`
Expected: 表存在；`DESC ths_trades` 18 列与 DDL 一致。

- [ ] **Step 3: 真实客户端冒烟（需用户授权辅助功能 + 同花顺已登录）**

用户操作：Mac 系统设置→隐私与安全性→辅助功能，勾选 Terminal/Code 宿主。随后运行：

Run: `cd /Users/shimengqiang/IdeaProjects/public/ai-invest && python3 -c "from ths_fetch import probe_client; print(probe_client())"`
Expected: `app_running=true`、`login=logged_in`、`mode=real/sim`、按钮集合非空。然后：

Run: `curl -s 'http://127.0.0.1:8765/api/ths/fetch'`
Expected: 200，`data.summary.holdings` 等与同花顺持仓一致；`curl '.../api/positions'` 的 source 变为「同花顺直连」。

- [ ] **Step 4: 整理归档（用户全局 CLAUDE.md 要求）**

把本次实现要点、踩坑、真实客户端校准结果写入 `~/IdeaProjects/docs/{YYYYMMDD}_同花顺直连实现_v1.md`，含：背景、probe 校准的按钮/scroll area 实测值、解析列映射、错误码表、安全边界。

- [ ] **Step 5: Commit 收尾**

```bash
git add -A && git commit -m "同花顺直连读取持仓：全量回归通过 + 文档归档"
```

---

## Self-Review 记录

**Spec 覆盖：**
- AppleScript 无障碍读取（spec §3）→ Task 2-4 ✅
- 账户+持仓+委托/成交（spec §2 数据映射）→ Task 5 parse ✅
- 自动直写 + 失败保留旧快照 + 委托/成交降级（spec §4 错误处理）→ Task 6-7 ✅
- `ths_trades` 建表（spec §4 DDL）→ Task 1 ✅
- 按钮 + 可选定时（spec §5）→ Task 9-10 ✅
- 测试计划（spec §6）→ Task 11 ✅
- 只读/不碰账号密码红线 → Global Constraints + Task 2-4 代码 ✅

**占位符扫描：** 无 TBD/TODO；每步含完整代码与命令。

**类型一致性：** `verified` dict 形状在 Task 5/6/7 间一致（`orders` 委托 + `trades` 成交扩展 + `update_positions` 兼容字段）；`save_ths_trades(orders, deals)` 在 Task 1/7 签名一致；`run_pipeline(probe, fetch, parse, today)` 在 Task 6/7 一致。
