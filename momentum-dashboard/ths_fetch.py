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
