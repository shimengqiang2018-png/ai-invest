#!/usr/bin/env python3
"""估值引擎：DCF三场景 / Graham估值 / PEG / Piotroski F-Score / 同行比较"""
import json
import math
import argparse
import sys

# 与 fetch_data.py 的联动
try:
    from fetch_data import fetch_stock as fetch_stock_us
except ImportError:
    fetch_stock_us = None

# 同行 PE 映射表（按行业/赛道）
SECTOR_PEERS = {
    "semiconductors": ["NVDA", "AMD", "INTC", "QCOM", "AVGO", "TSM", "MU"],
    "cloud": ["MSFT", "AMZN", "GOOGL", "CRM", "NOW"],
    "consumer_tech": ["AAPL", "META", "SNAP"],
    "ev": ["TSLA", "GM", "F", "NIO", "LI", "RIVN"],
    "financial": ["JPM", "BAC", "GS", "MS", "WFC"],
    "china_internet": ["BABA", "TCEHY", "BIDU", "JD", "PDD", "NTES", "MEITUAN"],
    "china_liquor": ["600519.SS", "000858.SZ", "000568.SZ"],
    "china_bank": ["600036.SS", "601398.SS", "601939.SH"],
}

# 行业默认 WACC 和终值增长
INDUSTRY_DEFAULTS = {
    "semiconductors": {"wacc": 0.10, "terminal_growth": 0.035},
    "cloud": {"wacc": 0.09, "terminal_growth": 0.03},
    "consumer_tech": {"wacc": 0.08, "terminal_growth": 0.025},
    "ev": {"wacc": 0.12, "terminal_growth": 0.02},
    "financial": {"wacc": 0.09, "terminal_growth": 0.02},
    "china_internet": {"wacc": 0.11, "terminal_growth": 0.03},
    "default": {"wacc": 0.10, "terminal_growth": 0.025},
}


# ──────────────────────────── DCF 三场景 ────────────────────────────

def dcf_three_scenarios(
    base_revenue: float,
    fcf_margin: float,
    base_growth: float,
    wacc: float = 0.10,
    terminal_growth: float = 0.025,
    net_debt: float = 0,
    shares: float = 1,
    projection_years: int = 5,
) -> dict:
    """计算 Bull / Base / Bear 三场景 DCF 估值"""

    def _dcf_value(growth_yr1: float, w: float, tg: float) -> float:
        rev = base_revenue
        pv_sum = 0.0
        g = growth_yr1
        for yr in range(1, projection_years + 1):
            rev *= (1 + g)
            fcf = rev * fcf_margin
            pv_sum += fcf / (1 + w) ** yr
            g *= 0.85  # 逐年衰减
        w_eff = max(w, tg + 0.01)
        terminal_fcf = rev * fcf_margin * (1 + tg)
        terminal_value = terminal_fcf / (w_eff - tg)
        pv_terminal = terminal_value / (1 + w_eff) ** projection_years
        enterprise_value = pv_sum + pv_terminal
        equity_value = enterprise_value - net_debt
        return round(equity_value / shares, 2) if shares > 0 else 0

    bull_growth = min(base_growth * 1.30, 0.80)
    bear_growth = max(base_growth * 0.70, 0.02)

    return {
        "method": "DCF (3-Scenario)",
        "parameters": {
            "base_revenue": base_revenue,
            "fcf_margin": fcf_margin,
            "base_growth_yr1": round(base_growth * 100, 1),
            "wacc": round(wacc * 100, 1),
            "terminal_growth": round(terminal_growth * 100, 1),
            "projection_years": projection_years,
        },
        "scenarios": {
            "bull": {
                "growth_yr1": round(bull_growth * 100, 1),
                "wacc": round(wacc * 0.95 * 100, 1),
                "terminal_growth": round(min(terminal_growth + 0.01, 0.04) * 100, 1),
                "fair_value": _dcf_value(bull_growth, wacc * 0.95, min(terminal_growth + 0.01, 0.04)),
            },
            "base": {
                "growth_yr1": round(base_growth * 100, 1),
                "wacc": round(wacc * 100, 1),
                "terminal_growth": round(terminal_growth * 100, 1),
                "fair_value": _dcf_value(base_growth, wacc, terminal_growth),
            },
            "bear": {
                "growth_yr1": round(bear_growth * 100, 1),
                "wacc": round(wacc * 1.05 * 100, 1),
                "terminal_growth": round(max(terminal_growth - 0.005, 0.01) * 100, 1),
                "fair_value": _dcf_value(bear_growth, wacc * 1.05, max(terminal_growth - 0.005, 0.01)),
            },
        },
    }


# ──────────────────────────── Graham 估值 ────────────────────────────

def graham_valuation(eps: float, bvps: float, growth_rate: float = 0,
                     aaa_yield: float = 4.5) -> dict:
    """Graham Number + Graham Formula"""
    results = {}

    # Graham Number
    if eps > 0 and bvps > 0:
        gn = math.sqrt(22.5 * eps * bvps)
        gn_low = math.sqrt(20.0 * eps * bvps)
        gn_high = math.sqrt(25.0 * eps * bvps)
        results["graham_number"] = {
            "formula": "√(22.5 × EPS × BVPS)",
            "fair_value": round(gn, 2),
            "range_low": round(gn_low, 2),
            "range_high": round(gn_high, 2),
            "applicable": bvps >= 10.0,
            "note": "BVPS<10时公式不可靠（轻资产公司）" if bvps < 10.0 else "",
        }

    # Graham Formula
    if eps > 0 and aaa_yield > 0:
        g = max(0, min(growth_rate, 20))
        iv = (eps * (8.5 + 2 * g) * 4.4) / aaa_yield
        results["graham_formula"] = {
            "formula": "EPS × (8.5 + 2g) × 4.4 / Y",
            "growth_rate_used": g,
            "aaa_yield": aaa_yield,
            "fair_value": round(iv, 2),
        }

    return results


# ──────────────────────────── PEG & 相对估值 ────────────────────────────

def peg_analysis(pe: float, growth_rate: float) -> dict:
    """PEG 分析"""
    if not pe or not growth_rate or growth_rate <= 0:
        return {"error": "数据不足"}
    peg = round(pe / (growth_rate * 100), 2)
    return {
        "pe": round(pe, 1),
        "growth_rate_pct": round(growth_rate * 100, 1),
        "peg": peg,
        "assessment": "低估" if peg < 1 else ("合理" if peg < 2 else "高估"),
        "note": "Peter Lynch: PEG < 1 有吸引力，PEG > 2 在为故事付钱",
    }


def peer_comparison(ticker: str, current_pe: float, sector: str = None) -> dict:
    """同行 PE 比较"""
    # 使用映射表获取同行列表
    peers = []
    for key in SECTOR_PEERS:
        if ticker.upper() in SECTOR_PEERS[key]:
            peers = [p for p in SECTOR_PEERS[key] if p.upper() != ticker.upper()]
            break

    return {
        "ticker": ticker,
        "current_pe": current_pe,
        "peer_list": peers,
        "note": "完整同行数据需 yfinance 获取，此处提供同行列表供手动对比",
    }


# ──────────────────────────── Piotroski F-Score ────────────────────────────

def piotroski_fscore(data: dict) -> dict:
    """Piotroski F-Score (0-9)，基于已有财务数据"""
    score = 0
    details = []

    # 盈利能力 (4项)
    net_income = data.get("net_income", 0)
    roa = (data.get("roa") or 0)
    ocf = data.get("operating_cash_flow", 0)
    total_assets = data.get("total_assets", 1)

    if net_income > 0:
        score += 1
        details.append("✅ 净利润为正")
    else:
        details.append("❌ 净利润为负")

    if roa > 0:
        score += 1
        details.append("✅ ROA为正")
    else:
        details.append("❌ ROA为负")

    if ocf > 0:
        score += 1
        details.append("✅ 经营现金流为正")
    else:
        details.append("❌ 经营现金流为负")

    if ocf > net_income > 0:
        score += 1
        details.append("✅ OCF > NI（盈利质量好）")
    elif net_income > 0:
        details.append("⚠ OCF < NI（关注盈利质量）")

    # 财务健康 (3项)
    debt = data.get("total_debt", 0)
    ca = data.get("current_assets", 0)
    cl = data.get("current_liabilities", 1)
    shares = data.get("shares_outstanding", 0)

    if cl > 0:
        cr = ca / cl
        if cr > 0:
            score += 1
            details.append(f"✅ 流动比率 {cr:.2f}")
    else:
        details.append("❌ 无流动比率数据")

    if shares > 0:
        details.append(f"ℹ 股本数据: {shares:,.0f}股")

    if total_assets > 0:
        debt_ratio = debt / total_assets
        if debt_ratio < 0.5:
            score += 1
            details.append(f"✅ 负债率 {debt_ratio:.1%} < 50%")
        else:
            details.append(f"⚠ 负债率 {debt_ratio:.1%} 偏高")

    gross_margin = data.get("gross_margin")
    if gross_margin is not None:
        if gross_margin > 30:
            score += 1
            details.append(f"✅ 毛利率 {gross_margin:.1f}% > 30%")

    return {
        "f_score": score,
        "max_score": 9,
        "assessment": "优秀" if score >= 7 else ("良好" if score >= 5 else ("一般" if score >= 3 else "弱")),
        "details": details,
        "note": "F-Score ≥ 7 = 财务健康，≤ 2 = 高风险（基于可用数据，实际评分可能不同）",
    }


# ──────────────────────────── 敏感度矩阵 ────────────────────────────

def sensitivity_matrix(base_rev: float, fcf_margin: float,
                       net_debt: float, shares: float) -> dict:
    """WACC × 终值增长率敏感度矩阵"""
    wacc_range = [0.07, 0.08, 0.09, 0.10, 0.11, 0.12]
    tgr_range = [0.02, 0.025, 0.03, 0.035, 0.04]
    matrix = []
    for w in wacc_range:
        row = []
        for tg in tgr_range:
            result = dcf_three_scenarios(base_rev, fcf_margin, 0.10, w, tg, net_debt, shares)
            row.append(result["scenarios"]["base"]["fair_value"])
        matrix.append(row)
    return {"wacc_range": wacc_range, "tgr_range": tgr_range, "fair_value_matrix": matrix}


# ──────────────────────────── CLI入口 ────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="投资估值引擎")
    parser.add_argument("ticker", help="标的代码")
    parser.add_argument("--market", choices=["cn", "hk", "us"], default="us")
    parser.add_argument("--sector", help="行业（用于同行比较和默认参数）")
    parser.add_argument("--json", action="store_true", help="JSON输出")
    args = parser.parse_args()

    # 从 fetch_data 获取基础数据
    data = {}
    if fetch_stock_us and args.market == "us":
        data = fetch_stock_us(args.ticker)

    # 选择行业默认参数
    sector_key = args.sector or "default"
    params = INDUSTRY_DEFAULTS.get(sector_key, INDUSTRY_DEFAULTS["default"])

    # 运行估值
    rev = data.get("revenue", 0) or 100e9  # fallback
    fcf = data.get("free_cash_flow", 0) or data.get("operating_cash_flow", 0) or rev * 0.15
    fcf_margin = max(0.05, min(0.60, fcf / rev)) if rev > 0 else 0.15
    eps = data.get("eps", 0) or 0
    bvps = data.get("bvps", 0) or 0
    pe = data.get("pe", 0) or 0
    growth = 0.10
    if data.get("pe_percentile"):
        pe_pct = data["pe_percentile"]
    else:
        pe_pct = None

    results = {
        "ticker": args.ticker,
        "market": args.market,
        "dcf": dcf_three_scenarios(
            base_revenue=rev, fcf_margin=fcf_margin,
            base_growth=growth, wacc=params["wacc"],
            terminal_growth=params["terminal_growth"],
            net_debt=data.get("total_debt", 0) - (data.get("total_assets", 0) * 0.1),
            shares=data.get("shares_outstanding", 1),
        ),
        "graham": graham_valuation(eps, bvps, growth),
        "peg": peg_analysis(pe, growth) if pe else None,
        "pe_percentile": pe_pct,
        "piotroski": piotroski_fscore(data) if data else {"f_score": "数据不足"},
        "sensitivity": sensitivity_matrix(rev, fcf_margin,
                                           data.get("total_debt", 0), data.get("shares_outstanding", 1)),
    }

    # 三场景混合估值
    dcf_scenarios = results["dcf"]["scenarios"]
    blended = round(
        0.50 * dcf_scenarios["base"]["fair_value"] +
        0.30 * dcf_scenarios["bull"]["fair_value"] +
        0.20 * dcf_scenarios["bear"]["fair_value"], 2
    )
    results["blended_fair_value"] = {
        "formula": "50% DCF Base + 30% DCF Bull + 20% DCF Bear",
        "value": blended,
    }

    print(json.dumps(results, indent=2, ensure_ascii=False, default=str))
    return results


if __name__ == "__main__":
    main()
