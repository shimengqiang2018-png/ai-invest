#!/usr/bin/env python3
"""分钟级行情取数层（东财当日 1 分钟 / 新浪近两周 5 分钟 / 腾讯当日分时兜底）。

纯标准库，不依赖数据库。返回统一结构：

    {"trade_date": "2026-08-25", "trade_time": "14:30:00",
     "price": 9.53, "volume": 123456, "amount": 123456789.0, "source": "eastmoney"}

用法（供 intraday_archive.py 与调度器调用）::

    from intraday_data import fetch_eastmoney_trends, fetch_sina_minute
    rows = fetch_eastmoney_trends("518880")       # 当日 1 分钟
    bars = fetch_sina_minute("518880", scale=5)   # 近两周 5 分钟 K
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime


def _market_symbol(code: str) -> str:
    code = str(code).strip().lower().replace(".sh", "").replace(".sz", "")
    if code.startswith(("5", "6", "9")):
        return "sh" + code
    if code.startswith(("0", "1", "2", "3")):
        return "sz" + code
    return "sh" + code


def _secid(code: str) -> str:
    sym = _market_symbol(code)
    market = 1 if sym.startswith("sh") else 0
    return f"{market}.{code.strip().lower().replace('.sh','').replace('.sz','')}"


def _get_json(url: str, headers: dict | None = None, retries: int = 3) -> object:
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://finance.sina.com.cn",
                    **(headers or {}),
                },
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                text = resp.read().decode("utf-8", "replace")
            return json.loads(text)
        except Exception as exc:  # noqa: BLE001 - 网络抖动重试
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"分钟数据获取失败: {last_error}")


def _hhmm(time_str: str) -> str:
    text = time_str.strip()
    if ":" in text:
        parts = text.split(":")
        return f"{parts[0].zfill(2)}:{parts[1].zfill(2)}:00"
    # 紧凑格式（腾讯分时 "0930" / "930"）
    text = text.zfill(4)
    return f"{text[:2]}:{text[2:]}:00"


def fetch_eastmoney_trends(code: str, retries: int = 3) -> list[dict]:
    """当日 1 分钟分时（约 241 点）。来源: push2.eastmoney trends2。"""
    params = {
        "secid": _secid(code),
        "fields1": "f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
        "iscr": "0",
        "ndays": "1",
    }
    url = "https://push2.eastmoney.com/api/qt/stock/trends2/get?" + urllib.parse.urlencode(params)
    payload = _get_json(url, retries=retries)
    data = payload.get("data") or {}
    rows = []
    for line in data.get("trends") or []:
        parts = line.split(",")
        if len(parts) < 8:
            continue
        day, clock = parts[0].split(" ")
        rows.append(
            {
                "trade_date": day,
                "trade_time": _hhmm(clock),
                "price": float(parts[2]),
                "volume": int(float(parts[5])),
                "amount": float(parts[6]),
                "source": "eastmoney",
            }
        )
    return rows


def fetch_sina_minute(
    code: str, scale: int = 5, datalen: int = 500, retries: int = 3
) -> list[dict]:
    """分钟 K 线（scale=1/5/15/30/60；免费版约近两周）。来源: quotes.sina.cn。"""
    params = {
        "symbol": _market_symbol(code),
        "scale": str(scale),
        "ma": "no",
        "datalen": str(datalen),
    }
    url = (
        "https://quotes.sina.cn/cn/api/json_v2.php/"
        "CN_MarketDataService.getKLineData?" + urllib.parse.urlencode(params)
    )
    payload = _get_json(url, retries=retries)
    if not isinstance(payload, list):
        return []
    rows = []
    for bar in payload:
        day = (bar.get("day") or "").strip()
        if not day or len(day) < 16:
            continue
        rows.append(
            {
                "trade_date": day[:10],
                "trade_time": _hhmm(day[11:16]),
                "price": float(bar["close"]),
                "volume": int(float(bar.get("volume") or 0)),
                "amount": float(bar.get("amount") or 0),
                "source": "sina",
            }
        )
    return rows


def fetch_tencent_minute(code: str, retries: int = 3) -> list[dict]:
    """当日 1 分钟分时（东财失败时兜底）。来源: web.ifzq.gtimg.cn。"""
    sym = _market_symbol(code)
    url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={sym}"
    payload = _get_json(
        url, headers={"Referer": "https://gu.qq.com/"}, retries=retries
    )
    data = (payload.get("data") or {}).get(sym) or {}
    minute = (data.get("data") or {}).get("data") or []
    # 日期在嵌套 data.date 里，格式 YYYYMMDD（如 20260825）
    date_raw = str((data.get("data") or {}).get("date") or data.get("date") or "").strip()
    if re.fullmatch(r"\d{8}", date_raw):
        date = f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:]}"
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_raw):
        date = date_raw
    else:
        # 腾讯分时只有当日数据，结构异常时兜底为今天
        from datetime import datetime
        from zoneinfo import ZoneInfo

        date = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
    rows = []
    for line in minute:
        parts = str(line).split(" ")
        if len(parts) < 3:
            continue
        trade_date = date or ""
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", trade_date):
            continue  # 日期非法直接丢弃，避免脏数据入库
        rows.append(
            {
                "trade_date": trade_date,
                "trade_time": _hhmm(parts[0][-4:] if len(parts[0]) > 4 else parts[0]),
                "price": float(parts[1]),
                "volume": int(float(parts[2])),
                "amount": None,
                "source": "tencent",
            }
        )
    return rows


def fetch_today_minute(code: str) -> tuple[list[dict], str]:
    """当日 1 分钟分时，多源自动降级：东财 → 腾讯 → 新浪1分钟。

    Returns:
        (rows, source_used) — 全部失败时 rows=[]，source_used 为最后一个错误。
    """
    attempts = (
        ("eastmoney", lambda: fetch_eastmoney_trends(code)),
        ("tencent", lambda: fetch_tencent_minute(code)),
        ("sina(1min)", lambda: fetch_sina_minute(code, scale=1, datalen=300)),
    )
    last_error = ""
    for source, fetcher in attempts:
        try:
            rows = fetcher()
            if rows:
                return rows, source
            last_error = f"{source}: 返回空数据"
        except Exception as exc:  # noqa: BLE001 - 单源失败降级下一源
            last_error = f"{source}: {exc}"
    return [], last_error


def fetch_backfill_minute(
    code: str,
    backfill_days: int = 30,
    skip_today: bool = True,
    today: str | None = None,
) -> tuple[list[dict], str]:
    """近期分钟 K 回填：新浪5分钟 + 15分钟（必要时30分钟）合并取并集。

    同一 (date, time) 点以更高分辨率为准（5分钟 > 15分钟 > 30分钟），
    这样 14:30 点近 11 天用 5 分钟收盘，更早日期用 15 分钟近似，
    可覆盖 25+ 个交易日（动量窗口）。skip_today=True 时剔除今天，
    今天的点由 1 分钟分时源负责。

    Returns:
        (rows, source_used) — 全部失败时 rows=[]，source_used 为错误信息。
    """
    attempts = (
        ("sina(5min)", 5, min(500, max(60, backfill_days * 50))),
        ("sina(15min)", 15, min(500, max(30, backfill_days * 17))),
        ("sina(30min)", 30, min(500, max(20, backfill_days * 9))),
    )
    used: list[str] = []
    errors: list[str] = []
    rows_by_key: dict[tuple[str, str], dict] = {}
    for source, scale, datalen in attempts:
        try:
            rows = fetch_sina_minute(code, scale=scale, datalen=datalen)
        except Exception as exc:  # noqa: BLE001 - 单源失败继续下一源
            errors.append(f"{source}: {exc}")
            continue
        if not rows:
            errors.append(f"{source}: 返回空数据")
            continue
        used.append(source)
        for row in rows:
            key = (row["trade_date"], row["trade_time"])
            # 第一次写入 = 更高分辨率优先
            rows_by_key.setdefault(key, row)
    merged = list(rows_by_key.values())
    if skip_today:
        today = today or datetime.now().astimezone().strftime("%Y-%m-%d")
        merged = [row for row in merged if row["trade_date"] < today]
    merged.sort(key=lambda row: (row["trade_date"], row["trade_time"]))
    if not merged:
        return [], "；".join(errors) or "全部源返回空"
    return merged, "+".join(used)
