#!/usr/bin/env python3
"""导出同花顺当前窗口的辅助功能（AX）树，用于校准导航选择器。

用法:
    python3 -m ths_bridge.dump_ax --out /tmp/ths_ax_dump.txt

输出的文本树里可以看到交易页的按钮顺序、滚动区 / 表格 / 行 / 静态文本
结构，便于调整 driver.py 中的导航路径（例如“交易”按钮索引、持仓表所在的
滚动区序号）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .driver import CLIENT_NAME, SYSTEM_EVENTS, DriverError, _osascript, _render

_DUMP_JS = r"""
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
function esc(v) {
  var s = v === undefined || v === null ? '' : String(v);
  return s.replace(/[\t\n\r]+/g, ' ').replace(/\s+/g, ' ').slice(0, 160);
}
function dump(elem, depth, lines, cap) {
  if (lines.length >= cap) { return; }
  var role = '', title = '', val = '', desc = '', ident = '';
  try { role = String(elem.role()); } catch (e) {}
  try { title = String(elem.title()); } catch (e) {}
  try { val = String(elem.value()); } catch (e) {}
  try { desc = String(elem.description()); } catch (e) {}
  try { ident = String(elem.identifier()); } catch (e) {}
  var pad = '';
  for (var i = 0; i < depth; i++) { pad += '  '; }
  var line = pad + role;
  if (title) { line += '  title="' + esc(title) + '"'; }
  if (val) { line += '  value="' + esc(val) + '"'; }
  if (ident) { line += '  id="' + esc(ident) + '"'; }
  if (desc) { line += '  desc="' + esc(desc) + '"'; }
  lines.push(line);
  try {
    var subs = elem.uiElements();
    if (subs && subs.length && depth < 15) {
      for (var j = 0; j < subs.length; j++) { dump(subs[j], depth + 1, lines, cap); }
    }
  } catch (e) {}
}
function main() {
  var out = { ok: false, lines: [] };
  try {
    if (!activateThs()) { out.error = 'client_not_running'; return JSON.stringify(out); }
    delay(1.0);
    var sys = Application(SYSTEM_EVENTS);
    var proc = findProc(sys);
    if (!proc) { out.error = 'client_not_running'; return JSON.stringify(out); }
    var win = proc.windows[0];
    dump(win, 0, out.lines, 30000);
    out.ok = true;
  } catch (e) { out.error = String(e); }
  return JSON.stringify(out);
}
main();
"""


def dump_tree(out_path: str | None = None) -> Path:
    raw = _osascript(_render(_DUMP_JS), timeout=120)
    if not raw:
        raise DriverError("osascript 无输出")
    data = json.loads(raw)
    if not data.get("ok"):
        raise DriverError(f"导出失败: {data.get('error', '未知错误')}")
    lines = data.get("lines", [])
    if out_path:
        target = Path(out_path).expanduser()
    else:
        target = Path("/tmp") / "ths_ax_dump.txt"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"共 {len(lines)} 行 -> {target}", file=sys.stderr)
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description="导出同花顺 AX 树")
    parser.add_argument("--out", default=None, help="输出文件路径")
    args = parser.parse_args()
    path = dump_tree(args.out)
    print(f"AX 树已导出: {path}")


if __name__ == "__main__":
    main()
