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
