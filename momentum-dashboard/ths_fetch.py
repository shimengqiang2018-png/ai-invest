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
import re
import subprocess
from datetime import datetime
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
        -- 显式逗号分隔符：as text 默认用空分隔符拼接
        set saveDelims to text item delimiters of AppleScript
        set text item delimiters of AppleScript to ","
        set btnText to btnTitles as text
        set text item delimiters of AppleScript to saveDelims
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
        -- 显式逗号/竖线分隔：as text 默认空分隔符且嵌套列表会拍平
        set saveDelims to text item delimiters of AppleScript
        set text item delimiters of AppleScript to ","
        set headText to headers as text
        set text item delimiters of AppleScript to saveDelims
      end try
      set rowText to ""
      try
        -- 显式逗号/竖线分隔：as text 默认空分隔符且嵌套列表会拍平
        repeat with rowIdx from 1 to count of rows
          set theRow to item rowIdx of rows
          set saveDelims2 to text item delimiters of AppleScript
          set text item delimiters of AppleScript to ","
          set rowStr to theRow as text
          set text item delimiters of AppleScript to saveDelims2
          if rowIdx > 1 then set rowText to rowText & "|"
          set rowText to rowText & rowStr
        end repeat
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
        -- 显式逗号/竖线分隔：as text 默认空分隔符且嵌套列表会拍平
        repeat with rowIdx from 1 to count of rows
          set theRow to item rowIdx of rows
          set saveDelims2 to text item delimiters of AppleScript
          set text item delimiters of AppleScript to ","
          set rowStr to theRow as text
          set text item delimiters of AppleScript to saveDelims2
          if rowIdx > 1 then set rowText to rowText & "|"
          set rowText to rowText & rowStr
        end repeat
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
            "revocable": 1 if str(obj.get("revocable") or "") in ("是", "1", "true", "可撤", "True") else 0,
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
