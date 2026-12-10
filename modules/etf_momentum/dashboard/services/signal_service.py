#!/usr/bin/env python3
"""动量信号服务层：池配置 + 信号缓存/历史 + 盘中预测 + 定时任务。"""

from __future__ import annotations

import os
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

_PROJECT_DIR = Path(__file__).resolve().parents[4]  # 仓库根
if str(_PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(_PROJECT_DIR))

from modules.etf_momentum import MODULE_CACHE_DIR
from modules.etf_momentum.dashboard import db  # noqa: E402
from modules.etf_momentum.dashboard.bizlog import (  # noqa: E402
    _biz, _log, parse_json_output, run_script,
)
from modules.etf_momentum.dashboard.cache import set as cache_set  # noqa: E402
from modules.etf_momentum.dashboard.market_tools import (  # noqa: E402
    _etf_display_name, _num, fetch_realtime_quotes,
)
from modules.etf_momentum.dashboard.scheduler import PRE_MARKET  # noqa: E402 - 盘前补数窗口


INTRADAY_TIME = "14:30:00"  # 分时版动量取数时间点（与盘中预测一致）


# ---------------------------------------------------------------------------
# 池与预设配置：默认值仅作兜底，运行期以 momentum_pools 表为准
# ---------------------------------------------------------------------------

_DEFAULT_SIGNAL_POOLS = {
    "recommended": {
        "desc": "推荐 4-ETF（黄金+纳指+创业板+恒生）",
        "codes": ["518880", "513100", "159915", "159920"],
    },
    "full": {
        "desc": "全池 11 只（宽基/行业/跨境/防御）",
        "codes": [
            "510300", "510500", "159915", "588000",
            "512880", "512690", "512010",
            "513100", "513180", "159920", "518880",
        ],
    },
}

_INTRADAY_PRICES_FILE = (
    _PROJECT_DIR / "modules/etf_momentum/data/cache/intraday_prices.json"
)

_DEFAULT_BACKTEST_PRESETS = {
    "default": ("518880,513100,159915", "黄金+纳指+创业板 (推荐3-ETF)"),
    "best3": ("518880,513100,159915", "黄金+纳指+创业板 (最优)"),
    "best4": ("518880,513100,159915,510300", "黄金+纳指+创业板+沪深300 (备选)"),
    "aggressive": ("518880,513100,159915,588000", "黄金+纳指+创业板+科创50 (激进)"),
    "full5": ("518880,513100,159915,510300,159920", "5只全明星"),
    "ashare": ("510300,159915,588000,510500", "A股纯宽基 (对比用)"),
    "original": ("159915,510300,512880,513180,512690,512010,159920,588000", "原始8-ETF池"),
    "all": ("518880,513100,159915,510300,588000,510050,512880,513180", "全品种大池"),
}

# 运行期池配置（DB 加载；默认值兜底）
SIGNAL_POOLS = dict(_DEFAULT_SIGNAL_POOLS)
BACKTEST_PRESETS = dict(_DEFAULT_BACKTEST_PRESETS)
for _preset_key, (_preset_codes, _preset_desc) in BACKTEST_PRESETS.items():
    SIGNAL_POOLS.setdefault(
        _preset_key,
        {"desc": f"回测预设: {_preset_desc}", "codes": _preset_codes.split(",")},
    )

# 动量池配置短缓存：避免每次 API 请求全表读 + 全局变量反复替换（30s 内复用）
_POOLS_TTL = 30.0
_POOLS_LOADED_AT = 0.0


def _reload_momentum_pools_from_db(force: bool = False) -> bool:
    """从 momentum_pools 表刷新 SIGNAL_POOLS/BACKTEST_PRESETS；表空则保持默认兜底。

    TTL 内（30s）直接复用内存池，避免高频请求重复读表；force=True 强制重读。
    """
    global SIGNAL_POOLS, BACKTEST_PRESETS, _POOLS_LOADED_AT
    now = time.time()
    # if not force and now - _POOLS_LOADED_AT < _POOLS_TTL:
    #     return True
    try:
        rows = db.load_momentum_pools()
        if not rows:
            _log("momentum_pools 表为空，使用默认池（如需自定义请先插入配置）", "WARN")
            return False
        pools: dict = {}
        presets: dict = {}
        for row in rows:
            if not row.get("enabled"):
                continue
            key = row.get("pool_key")
            if not key:
                continue
            codes = [c for c in str(row.get("codes") or "").split(",") if c]
            desc = row.get("description") or key
            pool_type = row.get("pool_type") or "signal"
            entry: dict = {"desc": desc, "codes": codes}
            if row.get("defensive_code"):
                entry["defensive_code"] = str(row["defensive_code"])
            if pool_type == "backtest":
                presets[key] = (",".join(codes), desc)
                entry["desc"] = f"回测预设: {desc}"
            pools[key] = entry
        if not pools:
            _log("momentum_pools 表无启用记录，使用默认池", "WARN")
            return False
        SIGNAL_POOLS = pools
        BACKTEST_PRESETS = presets
        _POOLS_LOADED_AT = now
        return True
    except Exception as exc:  # noqa: BLE001 - DB 不可达时回退默认池
        _log(f"momentum_pools 读取失败，使用默认池: {exc}", "WARN")
        return False


def cache_signals_from_monitor(
    momentum: dict,
    pool_key: str = "best4",
    momentum_period: int = 25,
    momentum_type: str = "slope",
    holding: str | None = None,
    switch_buffer: float = 1.5,
) -> None:
    """把策略监测里的动量信号写入信号页缓存，页面立即展示最新数据。"""
    # 盘中 envelope 里的 rotation.target / errors 是 dataclass，先转成纯 JSON，
    # 否则 cache_set 序列化必然失败（与 CLI --json 的 strict_json_dumps 同口径）。
    try:
        from tools.strategy_models import strict_json_dumps
        momentum = json.loads(strict_json_dumps(momentum))
    except Exception:  # noqa: BLE001 - 序列化失败时退回原对象，由 cache_set 告警
        pass
    if pool_key in SIGNAL_POOLS:
        codes = ",".join(SIGNAL_POOLS[pool_key]["codes"])
        pool_label = SIGNAL_POOLS[pool_key]["desc"]
    else:
        codes = pool_key
        pool_label = pool_key
    key = f"signals-v3|{momentum_type}|{momentum_period}|{codes}|h={holding or ''}|sb={switch_buffer}"
    data = {
        "status": momentum.get("status"),
        "as_of": momentum.get("as_of"),
        "items": momentum.get("items", []),
        "errors": momentum.get("errors", []),
        "selected": momentum.get("selected"),
        "rotation": momentum.get("rotation"),
        "position_fraction": momentum.get("position_fraction"),
        "position_advice": momentum.get("position_advice"),
        "position_rule": momentum.get("position_rule"),
        "pool_complete": momentum.get("pool_complete"),
        "pool_label": pool_label,
        "momentum_period": momentum_period,
    }
    if momentum.get("intraday_prediction"):
        data["intraday_prediction"] = True
    payload = {
        "ok": True,
        "cached": False,
        "stale": False,
        "server_time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "data": data,
    }
    try:
        cache_set(key, payload)
        _log(
            f"SCHED 信号缓存已更新 [{key}] as_of={momentum.get('as_of')} "
            f"仓位={momentum.get('position_advice') or '—'}"
        )
    except Exception as exc:
        _log(f"SCHED 信号缓存写入失败: {exc}", "WARN")


def record_signal_history(pool: str, momentum: int, data: dict) -> None:
    """把一次信号扫描结果写入 signal_history（每天每池每周期 upsert）。"""
    try:
        selected = data.get("selected") or {}
        rotation = data.get("rotation") or {}
        db.append_signal_history(
            data.get("as_of") or "",
            pool,
            momentum,
            data.get("status") or "",
            data.get("items") or [],
            selected.get("code"),
            selected.get("name"),
            rotation,
            data,
        )
    except Exception as exc:  # noqa: BLE001 - 落库失败不影响主流程
        _log(f"DB 信号历史写入失败: {exc}", "WARN")


def _archive_intraday_prices(pool_key: str, archive_today: bool = True) -> None:
    """把池子标的分钟价写入 MySQL（幂等）。

    archive_today=True  （收盘后 15:05）：抓当日 1 分钟分时 + 近期 5 分钟；
                         当天已归档则跳过。
    archive_today=False （盘前 08:40）  ：只补近期 5 分钟；仅当有标的缺昨日
                         14:30 点时执行（避免每天重复抓取）。
    """
    try:
        from modules.etf_momentum.dashboard.intraday_archive import archive_pool
    except ImportError:
        return
    if pool_key in SIGNAL_POOLS:
        codes = list(SIGNAL_POOLS[pool_key]["codes"])
    else:
        codes = [c.strip() for c in str(pool_key).split(",") if c.strip()]
    if not codes:
        return
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    if archive_today:
        try:
            already = all(
                (db.get_latest_intraday_date(code, INTRADAY_TIME) or "") == today
                for code in codes
            )
        except Exception:  # noqa: BLE001 - 表不可用时直接尝试归档
            already = False
        if already:
            return
    else:
        # 盘前：只补"缺昨日 14:30 点"的标的
        yesterday = (
            datetime.now().astimezone().date() - timedelta(days=1)
        ).isoformat()
        try:
            missing = [
                code for code in codes
                if (db.get_latest_intraday_date(code, INTRADAY_TIME) or "") < yesterday
            ]
        except Exception:  # noqa: BLE001 - 表不可用时全部视为缺失
            missing = codes
        if not missing:
            return
        codes = missing
    try:
        report = archive_pool(
            codes,
            trade_time=INTRADAY_TIME,
            backfill_days=30,
            archive_today=archive_today,
        )
        _log(
            "SCHED 分钟价归档完成" + ("(盘前补数)" if not archive_today else "")
            + ": " + json.dumps(report, ensure_ascii=False)[:400]
        )
    except Exception as exc:  # noqa: BLE001 - 归档失败不影响信号主流程
        _log(f"SCHED 分钟价归档失败: {exc}", "WARN")


def run_intraday_prediction() -> dict:
    """每日 14:30 盘中信号预测：用当天实时价合成当日 bar 跑动量扫描。

    14:30-15:00 为 provisional；15:00 后 market_closed=True（当日锁定信号）。
    实时行情整体失败直接抛错；部分失败返回 intraday_complete=False，
    由调用方决定不覆盖已有缓存。非交易日（周末）直接拒绝。
    """
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    from tools.etf_market_data import (
        MarketDataSeries,
        _content_hash,
        load_etf_series,
    )
    from modules.etf_momentum.momentum_signal import scan

    now_cn = datetime.now(ZoneInfo("Asia/Shanghai"))
    if now_cn.weekday() >= 5:
        raise ValueError("非交易日（周末），跳过盘中预测")
    cfg = db.get_signal_default_config()
    pool_key = cfg.get("pool_key") or "best4"
    momentum_period = int(cfg.get("momentum") or 25)
    momentum_type = (cfg.get("momentum_type") or "slope").strip()
    switch_buffer = float(cfg.get("switch_buffer") or 1.5)
    holding = (cfg.get("holding") or "").strip().upper() or None
    if pool_key in SIGNAL_POOLS:
        codes = list(SIGNAL_POOLS[pool_key]["codes"])
    else:
        codes = [c.strip() for c in str(pool_key).split(",") if c.strip()]
    if not codes:
        raise ValueError(f"信号配置中的信号池无效: {pool_key}")
    pool = {code: _etf_display_name(code) for code in codes}
    today = now_cn.date().isoformat()
    quotes = fetch_realtime_quotes(codes)
    series_by_code = {}
    errors: list[str] = []
    fresh_codes: list[str] = []
    for code in codes:
        try:
            saved_offline = os.environ.get("ETF_DATA_OFFLINE")
            os.environ["ETF_DATA_OFFLINE"] = "1"
            try:
                series = load_etf_series(code, count=300, cache_dir=MODULE_CACHE_DIR)
            finally:
                if saved_offline is not None:
                    os.environ["ETF_DATA_OFFLINE"] = saved_offline
                else:
                    os.environ.pop("ETF_DATA_OFFLINE", None)
            bars = list(series.bars)
            price = _num((quotes or {}).get(code, {}).get("price"))
            if price is None or price <= 0:
                # 停牌/行情缺失/无效价：不合成假 bar，保持昨日序列并标记缺失
                series_by_code[code] = series
                errors.append(f"{code}: 实时价缺失或非法（{price}），使用缓存")
                continue
            if bars[-1]["date"] == today:
                series_by_code[code] = series
                fresh_codes.append(code)
                continue
            prev_close = bars[-1]["close"]
            new_bar = {
                "date": today,
                "open": prev_close,
                "close": price,
                "high": max(prev_close, price),
                "low": min(prev_close, price),
                "volume": bars[-1]["volume"],  # 沿用昨量，避免 volume=0 触发"缩量/放量"误报
            }
            merged = bars + [new_bar]
            manifest = replace(
                series.manifest,
                end_date=today,
                bar_count=len(merged),
                content_hash=_content_hash(merged),
            )
            series_by_code[code] = MarketDataSeries(tuple(merged), manifest)
            fresh_codes.append(code)
        except Exception as exc:
            errors.append(f"{code}: {exc}")
    if not fresh_codes:
        raise ValueError("实时行情整体获取失败，无法生成盘中预测")
    # 分时版动量：历史日期用 MySQL 存档的 14:30 分时价，缺失回退日收盘；
    # 最后一天（今天）用合成 bar 的实时价（或已存档的当日 14:30 价）。
    momentum_prices_by_code: dict[str, dict] = {}
    start_lookback = (now_cn.date() - timedelta(days=momentum_period + 15)).isoformat()
    for code, series in series_by_code.items():
        try:
            archived = db.get_intraday_price_map(code, start_lookback, today, INTRADAY_TIME)
        except Exception:  # noqa: BLE001 - 存档表不可用时回退日线
            archived = {}
        momentum_prices_by_code[code] = {
            bar["date"]: archived.get(bar["date"], bar["close"])
            for bar in series.bars
        }
    envelope = scan(
        pool,
        momentum_period,
        momentum_type=momentum_type,
        series_by_code=series_by_code,
        momentum_prices_by_code=momentum_prices_by_code,
        market_closed=(now_cn.hour * 60 + now_cn.minute) >= 15 * 60,
        now=now_cn,
        switch_buffer=switch_buffer,
        holding=holding,
    )
    envelope["intraday_prediction"] = True
    envelope["as_of"] = today
    envelope["momentum_type"] = momentum_type
    envelope["intraday_complete"] = len(fresh_codes) == len(codes) and not errors
    if errors:
        envelope.setdefault("errors", []).extend(errors)
    return envelope


def _notify_feishu(text: str) -> bool:
    """发送飞书通知（失败只记日志，不影响主流程）。"""
    try:
        from tools.feishu_notify import send_markdown

        send_markdown(text)
        return True
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响调度主流程
        _log(f"SCHED 飞书通知发送失败: {exc}", "WARN")
        return False


def _signal_markdown(data: dict, momentum_type: str, intraday: bool = False) -> str:
    """把一次信号结果转成飞书 markdown 摘要（webhook 兼容：标题/加粗/列表）。

    内容包含：时间、动量版本、状态、决策（目标/仓位/轮动理由）、
    候选标的评分明细（本地实现：斜率动量按 momentum_calcs 口径计算，
    分时版用归档的 14:30 分时价，缺失回退日收盘）。
    """
    try:
        from modules.etf_momentum.momentum_versions import version_label
    except ImportError:
        version_label = lambda t: t  # noqa: E731 - 兼容直接执行
    status = data.get("status") or "unknown"
    selected = data.get("selected") or {}
    rotation = data.get("rotation") or {}
    items = data.get("items") or []
    period = data.get("momentum_period") or 25
    lines = [
        "## 📈 策略信号",
        f"**时间**：{data.get('as_of') or '-'}"
        + ("（14:30 盘中预测）" if intraday else ""),
        f"**动量版本**：{version_label(momentum_type)}（{period}日 · 本地实现）"
        f" · **状态**：{status}",
        "",
        "**决策**：",
    ]
    if selected:
        lines.append(
            f"- 目标：**{selected.get('code')} {selected.get('name')}**"
            f" · 信号 {selected.get('signal_strength') or 'none'}"
        )
    elif status == "no_signal":
        lines.append("- 目标：**持币等待**（无通过标的）")
    else:
        lines.append("- 目标：—")
    if data.get("position_advice"):
        lines.append(f"- 仓位：{data.get('position_advice')}")
    if rotation:
        lines.append(f"- 轮动：{rotation.get('action')} — {rotation.get('reason') or ''}")
    lines.append("")
    lines.append(f"**候选评分**（{len(items)} 只）：")
    if items:
        for index, item in enumerate(items[:5], 1):
            code = item.get("code")
            score = item.get("rsrs_score")
            slope = item.get("slope_annual_pct")
            r2 = item.get("r_squared")
            rsi = item.get("rsi")
            passed = "✅" if item.get("pass") else "❌"
            score_s = f"{score:.4f}" if isinstance(score, (int, float)) else "—"
            slope_s = f"{slope:.1f}%" if isinstance(slope, (int, float)) else "—"
            r2_s = f"{r2:.2f}" if isinstance(r2, (int, float)) else "—"
            rsi_s = f"{rsi:.0f}" if isinstance(rsi, (int, float)) else "—"
            lines.append(
                f"{index}. **{item.get('name') or code}**({code}) "
                f"动量分 {score_s} · 斜率 {slope_s} · R² {r2_s}"
                f" · RSI {rsi_s} {passed}"
            )
    else:
        lines.append("- 无候选数据")
    return "\n".join(lines)


def scheduled_job() -> None:
    """定时任务：14:30 后用当天实时价做盘中信号预测 + 飞书通知；
    其余时段跑 strategy_monitor 全量报告 + 飞书通知。"""
    from zoneinfo import ZoneInfo

    started = time.time()
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    _log("SCHED 定时任务开始：刷新信号 + 飞书通知")
    result = "error"
    detail = {}
    feishu_sent = False
    cfg_pool = "best4"  # 兜底默认：失败告警需要，可能因 DB 读取失败而未赋值
    cfg_momentum = 25
    try:
        now_cn = datetime.now(ZoneInfo("Asia/Shanghai"))
        hour_minute = now_cn.hour * 60 + now_cn.minute
        _reload_momentum_pools_from_db()
        cfg = db.get_signal_default_config()
        cfg_pool = cfg.get("pool_key") or "best4"
        cfg_momentum = int(cfg.get("momentum") or 25)
        cfg_momentum_type = (cfg.get("momentum_type") or "slope").strip()
        cfg_sb = float(cfg.get("switch_buffer") or 1.5)
        cfg_holding = (cfg.get("holding") or "").strip().upper() or None
        # ── 盘前（08:30~09:02）：补近期分钟数据，确保 14:30 盘中预测有分时价 ──
        if PRE_MARKET[0] <= hour_minute < PRE_MARKET[1]:
            _archive_intraday_prices(cfg_pool, archive_today=False)
            _log(f"SCHED 盘前分钟价补数完成: pool={cfg_pool}")
            result = "ok"
            detail = {"pre_market_archive": True, "pool": cfg_pool}
            return
        # ── 收盘后（15:05 起）归档分钟价：当日 1 分钟 + 近期 5 分钟 ──
        if hour_minute >= 15 * 60 + 5:
            _archive_intraday_prices(cfg_pool)
        # ── 14:30 之后：用实时行情合成当日 bar 跑信号（不用历史 bar，当天数据可能未更新）───
        if hour_minute >= 14 * 60 + 30:
            envelope = run_intraday_prediction()
            selected = envelope.get("selected") or {}
            is_complete = bool(envelope.get("intraday_complete"))

            # 完整时才覆盖缓存 + 写历史；不完整时保留上一版缓存
            if is_complete:
                cache_signals_from_monitor(
                    envelope,
                    pool_key=cfg_pool,
                    momentum_period=cfg_momentum,
                    momentum_type=cfg_momentum_type,
                    holding=cfg_holding,
                    switch_buffer=cfg_sb,
                )
                record_signal_history(cfg_pool, cfg_momentum, envelope)
            else:
                _log(
                    f"SCHED 盘中预测不完整（{len(envelope.get('errors') or [])} 个问题），"
                    f"保留上一版信号缓存",
                    "WARN",
                )

            # 飞书通知（即使行情部分失败也通知，标注不完整）
            feishu_sent = _notify_feishu(
                _signal_markdown(envelope, cfg_momentum_type, intraday=True)
            )
            _log(
                f"SCHED 盘中信号预测: as_of={envelope.get('as_of')} "
                f"selected={selected.get('code')} {selected.get('signal_strength')} "
                f"complete={is_complete}"
            )
            result = "ok"
            detail = {
                "as_of": envelope.get("as_of"),
                "intraday": True,
                "complete": is_complete,
                "errors": (envelope.get("errors") or [])[:5],
                "selected": selected.get("code"),
            }
            return
        monitor_args = [
            "strategy_monitor.py",
            "--json",
            "--momentum", str(cfg_momentum),
            "--momentum-type", cfg_momentum_type,
            "--intraday-prices", str(_INTRADAY_PRICES_FILE),
            "--switch-buffer", str(cfg_sb),
        ]
        if cfg_pool in SIGNAL_POOLS:
            monitor_args += ["--pool", ",".join(SIGNAL_POOLS[cfg_pool]["codes"])]
        else:
            monitor_args += ["--pool", cfg_pool]
        if cfg_holding:
            monitor_args += ["--holding", cfg_holding]
        stdout = run_script(monitor_args, timeout=600, offline=False)
        report = parse_json_output(stdout)
        momentum = report.get("momentum") or {}
        if momentum.get("items"):
            cache_signals_from_monitor(
                momentum,
                pool_key=cfg_pool,
                momentum_period=cfg_momentum,
                momentum_type=cfg_momentum_type,
                holding=cfg_holding,
                switch_buffer=cfg_sb,
            )
            record_signal_history(cfg_pool, cfg_momentum, momentum)
        feishu_sent = _notify_feishu(_signal_markdown(momentum, cfg_momentum_type))
        result = "ok"
        detail = {
            "as_of": momentum.get("as_of"),
            "items": len(momentum.get("items") or []),
            "selected": (momentum.get("selected") or {}).get("code"),
        }
        _biz(
            "SCHED",
            f"信号刷新 as_of={momentum.get('as_of')} 飞书已发送 "
            f"耗时 {time.time() - started:.1f}s",
        )
    except Exception as exc:  # noqa: BLE001 - 任务失败记录后不再向上抛
        detail = {"error": str(exc)}
        _log(f"SCHED 定时任务失败: {exc}", "ERROR")
        # 主流程失败发飞书兜底告警，避免静默无通知（如 strategy_monitor 超时）
        feishu_sent = _notify_feishu(f"## ⚠️ 策略信号生成失败\n> {exc}")
    finally:
        try:
            # email_sent 列兼容旧表结构，实际记录的是飞书通知是否发出
            db.append_scheduler_run(
                "schedule",
                started_at,
                datetime.now().astimezone().isoformat(timespec="seconds"),
                int((time.time() - started) * 1000),
                result,
                detail,
                int(feishu_sent),
            )
        except Exception as exc:  # noqa: BLE001
            _log(f"DB 调度记录写入失败: {exc}", "WARN")
