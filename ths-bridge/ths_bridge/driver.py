"""同花顺 Mac 客户端驱动（JXA / AppleScript）。

通过 macOS 辅助功能（Accessibility）向同花顺客户端发送 UI 事件并读取
持仓 / 资金表格。导航路径参考开源项目 zetatez/evolving（AppleScript 版），
这里改用 JXA 以便直接输出 JSON。

注意：读取持仓要求
1) 同花顺已安装并处于登录状态；
2) 运行本脚本的终端 / IDE 已在
   系统设置 → 隐私与安全性 → 辅助功能 中获得授权；
3) osascript 已获得控制「系统事件」和「同花顺」的自动化授权
   （首次运行时会弹出授权提示）。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any

CLIENT_NAME = "同花顺"
CLIENT_BUNDLE_ID = "cn.com.10jqka.macstockPro"
SYSTEM_EVENTS = "/System/Library/CoreServices/System Events.app"

# 交易按钮的兜底索引（历史版本同花顺 Mac 交易按钮位于窗口第 6 个按钮，索引 5）
TRADE_BUTTON_FALLBACK_INDEX = 5


class DriverError(RuntimeError):
    pass


def _osascript(javascript: str, timeout: float = 60.0) -> str:
    exe = shutil.which("osascript") or "/usr/bin/osascript"
    try:
        proc = subprocess.run(
            [exe, "-l", "JavaScript", "-e", javascript],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise DriverError(f"osascript 执行超时（{timeout}s）") from exc
    if proc.returncode != 0:
        raise DriverError(f"osascript 执行失败: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _run_json(javascript: str, timeout: float = 60.0) -> dict[str, Any]:
    raw = _osascript(javascript, timeout=timeout)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DriverError(f"JXA 输出无法解析为 JSON: {raw[:200]}") from exc
    if not isinstance(data, dict):
        raise DriverError(f"JXA 输出不是对象: {raw[:200]}")
    return data


# ---------------------------------------------------------------------------
# JXA 脚本
# ---------------------------------------------------------------------------

_HEALTH_JS = r"""
function findProc(sys) {
  var ps = sys.processes();
  for (var i = 0; i < ps.length; i++) {
    try {
      if (ps[i].name() === CLIENT_NAME) { return ps[i]; }
    } catch (e) {}
  }
  return null;
}
function main() {
  var out = { client_running: false, windows: 0, process_names: [] };
  try {
    var sys = Application(SYSTEM_EVENTS);
    var proc = findProc(sys);
    if (proc) {
      out.client_running = true;
      try { out.windows = proc.windows().length; } catch (e) {}
    }
  } catch (e) { out.error = String(e); }
  return JSON.stringify(out);
}
main();
"""

_OPEN_TRADE_JS = r"""
function activateThs() {
  try { Application(CLIENT_BUNDLE_ID).activate(); return true; } catch (e) {}
  try { Application(CLIENT_NAME).activate(); return true; } catch (e) {}
  return false;
}
function findProc(sys) {
  var ps = sys.processes();
  for (var i = 0; i < ps.length; i++) {
    try {
      if (ps[i].name() === CLIENT_NAME) { return ps[i]; }
    } catch (e) {}
  }
  return null;
}
function hasButtonNamed(win, label) {
  try {
    var btns = win.buttons();
    for (var i = 0; i < btns.length; i++) {
      try { if (String(btns[i].title()) === label) { return true; } } catch (e) {}
    }
  } catch (e) {}
  return false;
}
function findTradeWindow(proc) {
  try {
    var wins = proc.windows();
    for (var i = 0; i < wins.length; i++) {
      try { if (hasButtonNamed(wins[i], '交易')) { return wins[i]; } } catch (e) {}
    }
  } catch (e) {}
  try { return proc.windows()[0]; } catch (e) { return null; }
}
function clickButton(win, label, index) {
  try {
    var btns = win.buttons();
    for (var i = 0; i < btns.length; i++) {
      try {
        var t = String(btns[i].title());
        if (t === label) { btns[i].click(); return true; }
      } catch (e) {}
    }
    for (var j = 0; j < btns.length; j++) {
      try {
        var t2 = String(btns[j].title());
        if (t2.indexOf(label) >= 0) { btns[j].click(); return true; }
      } catch (e) {}
    }
  } catch (e) {}
  if (index !== undefined) {
    try { win.buttons[index].click(); return true; } catch (e) {}
  }
  return false;
}
function main() {
  var out = { ok: false, stage: 'start', logged_in: false, client_running: true };
  try {
    if (!activateThs()) { out.client_running = false; return JSON.stringify(out); }
    delay(0.8);
    var sys = Application(SYSTEM_EVENTS);
    var proc = findProc(sys);
    if (!proc) { out.client_running = false; return JSON.stringify(out); }
    var win = findTradeWindow(proc);
    if (!win) { out.stage = 'no_window'; return JSON.stringify(out); }
    var clicked = clickButton(win, '交易', TRADE_BUTTON_FALLBACK_INDEX);
    out.stage = clicked ? 'trade_clicked' : 'trade_click_failed';
    delay(0.8);
    var sheets = [];
    try { sheets = win.sheets(); } catch (e) {}
    out.logged_in = sheets.length === 0;
    try { win.buttons.byName('A股').click(); out.stage = 'a_share'; } catch (e) {}
    delay(0.3);
    out.ok = true;
  } catch (e) {
    out.error = String(e);
  }
  return JSON.stringify(out);
}
main();
"""

_READ_POSITIONS_JS = r"""
function activateThs() {
  try { Application(CLIENT_BUNDLE_ID).activate(); return true; } catch (e) {}
  try { Application(CLIENT_NAME).activate(); return true; } catch (e) {}
  return false;
}
function findProc(sys) {
  var ps = sys.processes();
  for (var i = 0; i < ps.length; i++) {
    try {
      if (ps[i].name() === CLIENT_NAME) { return ps[i]; }
    } catch (e) {}
  }
  return null;
}
function hasButtonNamed(win, label) {
  try {
    var btns = win.buttons();
    for (var i = 0; i < btns.length; i++) {
      try { if (String(btns[i].title()) === label) { return true; } } catch (e) {}
    }
  } catch (e) {}
  return false;
}
function findTradeWindow(proc) {
  try {
    var wins = proc.windows();
    for (var i = 0; i < wins.length; i++) {
      try { if (hasButtonNamed(wins[i], '交易')) { return wins[i]; } } catch (e) {}
    }
  } catch (e) {}
  try { return proc.windows()[0]; } catch (e) { return null; }
}
function clickButton(win, label, index) {
  try {
    var btns = win.buttons();
    for (var i = 0; i < btns.length; i++) {
      try {
        var t = String(btns[i].title());
        if (t === label) { btns[i].click(); return true; }
      } catch (e) {}
    }
    for (var j = 0; j < btns.length; j++) {
      try {
        var t2 = String(btns[j].title());
        if (t2.indexOf(label) >= 0) { btns[j].click(); return true; }
      } catch (e) {}
    }
  } catch (e) {}
  if (index !== undefined) {
    try { win.buttons[index].click(); return true; } catch (e) {}
  }
  return false;
}
function walkTable(elem, depth, best) {
  if (depth > 14 || best.cap) { return; }
  try {
    var role = String(elem.role());
    if (role === 'AXTable') {
      try {
        var rows = elem.rows();
        var score = 0;
        var headers = [];
        try {
          var hb = elem.groups[0].buttons();
          for (var h = 0; h < hb.length; h++) { headers.push(String(hb[h].title())); }
        } catch (e) {}
        var data = [];
        for (var r = 0; r < rows.length && r < 500; r++) {
          var cells = [];
          try {
            var sts = rows[r].staticTexts();
            for (var c = 0; c < sts.length; c++) { cells.push(String(sts[c].value())); }
          } catch (e) {}
          score += cells.length;
          data.push(cells);
        }
        if (score > best.score) {
          best.score = score;
          best.headers = headers;
          best.rows = data;
          best.found = true;
        }
      } catch (e) {}
    }
    var subs = elem.uiElements();
    for (var i = 0; i < subs.length; i++) { walkTable(subs[i], depth + 1, best); }
  } catch (e) {}
}
function collectTexts(elems, acc, depth, cap) {
  if (depth > 14 || acc.length >= cap) { return; }
  for (var i = 0; i < elems.length; i++) {
    var e = elems[i];
    var role = '';
    try { role = String(e.role()); } catch (err) {}
    if (role === 'AXStaticText') {
      try { acc.push(String(e.value())); } catch (err) {}
    }
    try {
      var subs = e.uiElements();
      if (subs && subs.length) { collectTexts(subs, acc, depth + 1, cap); }
    } catch (err) {}
  }
}
function main() {
  var out = { ok: false, stage: 'start', logged_in: false,
              client_running: true, scroll_area: 0, headers: [], rows: [],
              texts: [], nav: {} };
  try {
    if (!activateThs()) { out.client_running = false; return JSON.stringify(out); }
    delay(0.8);
    var sys = Application(SYSTEM_EVENTS);
    var proc = findProc(sys);
    if (!proc) { out.client_running = false; return JSON.stringify(out); }
    var win = findTradeWindow(proc);
    if (!win) { out.stage = 'no_window'; return JSON.stringify(out); }
    if (!clickButton(win, '交易', TRADE_BUTTON_FALLBACK_INDEX)) {
      out.stage = 'no_trade_button';
      return JSON.stringify(out);
    }
    delay(0.8);
    var sheets = [];
    try { sheets = win.sheets(); } catch (e) {}
    out.logged_in = sheets.length === 0;
    out.nav.a_share = clickButton(win, 'A股', undefined); delay(0.3);
    out.nav.stock = clickButton(win, '股票', undefined); delay(0.2);
    out.nav.positions = clickButton(win, '持仓', undefined); delay(0.3);
    out.stage = 'positions_page';
    var best = { found: false, score: 0, headers: [], rows: [] };
    walkTable(win, 0, best);
    if (best.found) {
      out.headers = best.headers;
      out.rows = best.rows;
      out.ok = true;
    } else {
      out.stage = 'no_table_found';
      collectTexts([win], out.texts, 0, 400);
    }
  } catch (e) { out.error = String(e); }
  return JSON.stringify(out);
}
main();
"""

_READ_ASSETS_JS = r"""
function activateThs() {
  try { Application(CLIENT_BUNDLE_ID).activate(); return true; } catch (e) {}
  try { Application(CLIENT_NAME).activate(); return true; } catch (e) {}
  return false;
}
function findProc(sys) {
  var ps = sys.processes();
  for (var i = 0; i < ps.length; i++) {
    try {
      if (ps[i].name() === CLIENT_NAME) { return ps[i]; }
    } catch (e) {}
  }
  return null;
}
function hasButtonNamed(win, label) {
  try {
    var btns = win.buttons();
    for (var i = 0; i < btns.length; i++) {
      try { if (String(btns[i].title()) === label) { return true; } } catch (e) {}
    }
  } catch (e) {}
  return false;
}
function findTradeWindow(proc) {
  try {
    var wins = proc.windows();
    for (var i = 0; i < wins.length; i++) {
      try { if (hasButtonNamed(wins[i], '交易')) { return wins[i]; } } catch (e) {}
    }
  } catch (e) {}
  try { return proc.windows()[0]; } catch (e) { return null; }
}
function clickButton(win, label, index) {
  try {
    var btns = win.buttons();
    for (var i = 0; i < btns.length; i++) {
      try {
        var t = String(btns[i].title());
        if (t === label) { btns[i].click(); return true; }
      } catch (e) {}
    }
    for (var j = 0; j < btns.length; j++) {
      try {
        var t2 = String(btns[j].title());
        if (t2.indexOf(label) >= 0) { btns[j].click(); return true; }
      } catch (e) {}
    }
  } catch (e) {}
  if (index !== undefined) {
    try { win.buttons[index].click(); return true; } catch (e) {}
  }
  return false;
}
function collectTexts(elems, acc, depth) {
  if (depth > 12) { return; }
  for (var i = 0; i < elems.length; i++) {
    var e = elems[i];
    var role = '';
    try { role = String(e.role()); } catch (err) {}
    if (role === 'AXStaticText') {
      try { acc.push(String(e.value())); } catch (err) {}
    }
    try {
      var subs = e.uiElements();
      if (subs && subs.length) { collectTexts(subs, acc, depth + 1); }
    } catch (err) {}
  }
}
function main() {
  var out = { ok: false, stage: 'start', logged_in: false,
              client_running: true, texts: [], table: { headers: [], rows: [] } };
  try {
    if (!activateThs()) { out.client_running = false; return JSON.stringify(out); }
    delay(0.8);
    var sys = Application(SYSTEM_EVENTS);
    var proc = findProc(sys);
    if (!proc) { out.client_running = false; return JSON.stringify(out); }
    var win = findTradeWindow(proc);
    if (!win) { out.stage = 'no_window'; return JSON.stringify(out); }
    var clicked = clickButton(win, '交易', TRADE_BUTTON_FALLBACK_INDEX);
    if (!clicked) {
      out.stage = 'no_trade_button';
      return JSON.stringify(out);
    }
    delay(0.8);
    clickButton(win, 'A股', undefined); delay(0.3);
    var sheets = [];
    try { sheets = win.sheets(); } catch (e) {}
    out.logged_in = sheets.length === 0;
    var acc = [];
    collectTexts([win], acc, 0);
    out.texts = acc;
    try {
      var tbl = win.scrollAreas[0].tables[0];
      var headers = [];
      try {
        var btns = tbl.groups[0].buttons();
        for (var h = 0; h < btns.length; h++) {
          headers.push(String(btns[h].title()));
        }
      } catch (e) {}
      var rows = [];
      try {
        var rs = tbl.rows();
        for (var r = 0; r < rs.length; r++) {
          var cells = [];
          var sts = rs[r].staticTexts();
          for (var c = 0; c < sts.length; c++) {
            cells.push(String(sts[c].value()));
          }
          rows.push(cells);
        }
      } catch (e) {}
      out.table = { headers: headers, rows: rows };
    } catch (e) {}
    out.ok = out.texts.length > 0 || out.table.rows.length > 0;
    out.stage = 'assets_page';
  } catch (e) { out.error = String(e); }
  return JSON.stringify(out);
}
main();
"""


def _render(script: str) -> str:
    """把 Python 常量里的占位符替换为运行时值。"""
    return (
        script.replace("CLIENT_NAME", json.dumps(CLIENT_NAME, ensure_ascii=False))
        .replace("CLIENT_BUNDLE_ID", json.dumps(CLIENT_BUNDLE_ID))
        .replace("SYSTEM_EVENTS", json.dumps(SYSTEM_EVENTS))
        .replace("TRADE_BUTTON_FALLBACK_INDEX", str(TRADE_BUTTON_FALLBACK_INDEX))
    )


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------


def health() -> dict[str, Any]:
    return _run_json(_render(_HEALTH_JS), timeout=20)


def open_trade_page() -> dict[str, Any]:
    return _run_json(_render(_OPEN_TRADE_JS), timeout=40)


def read_positions_raw() -> dict[str, Any]:
    """读取持仓表格原始数据（未解析）。"""
    return _run_json(_render(_READ_POSITIONS_JS), timeout=60)


def read_assets_raw() -> dict[str, Any]:
    """读取资金摘要原始数据（未解析）。"""
    return _run_json(_render(_READ_ASSETS_JS), timeout=60)
