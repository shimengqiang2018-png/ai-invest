#!/usr/bin/env python3
"""投资数据获取 — 调用嵌入的 ashare_data.py（零依赖，自包含）。

自动发现脚本路径（优先同目录嵌入副本），支持 A股/港股/美股。
新增 K线、龙虎榜、北向资金、个股新闻端点。

用法: python3 fetch_data.py <command> <args>
    etf CODE        → ETF 全量数据
    fund CODE       → 场外基金数据
    stock CODE      → A股行情+财务+K线
    kline CODE      → 日K线 + MA均线
    dragon_tiger    → 龙虎榜
    north_flow      → 北向资金
    news CODE       → 个股新闻
    index CODE      → 指数估值
    market          → 大盘全景
    fx              → 汇率
"""

import json, subprocess, sys, os


def _find_script():
    """自动发现 ashare_data.py 路径。

    查找优先级：
    1. 同目录下嵌入副本（独立安装模式，零依赖）
    2. 项目 tools/ashare_data.py（开发模式，在 ai-berkshire 项目内）
    3. 环境变量 ASHARE_DATA_SCRIPT
    """
    skill_dir = os.path.dirname(os.path.abspath(__file__))
    # 方式1: 同目录下的嵌入副本（独立安装模式）
    local = os.path.join(skill_dir, "ashare_data.py")
    if os.path.exists(local):
        return local
    # 方式2: 项目 tools/ 目录（开发模式）
    project_dir = os.path.normpath(os.path.join(skill_dir, "../../.."))
    script = os.path.join(project_dir, "tools", "ashare_data.py")
    if os.path.exists(script):
        return script
    # 方式3: 常见项目路径
    candidates = [
        os.path.expanduser("~/ai-berkshire/tools/ashare_data.py"),
        os.path.expanduser("~/IdeaProjects/public/ai-berkshire/tools/ashare_data.py"),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    # 最后 fallback 到环境变量
    if os.environ.get("ASHARE_DATA_SCRIPT"):
        return os.environ["ASHARE_DATA_SCRIPT"]
    raise FileNotFoundError(
        "无法找到 ashare_data.py。请设置环境变量 ASHARE_DATA_SCRIPT=/path/to/ashare_data.py"
    )


def _find_grid_script():
    """自动发现 grid_trading.py 路径。查找优先级同 _find_script()。"""
    skill_dir = os.path.dirname(os.path.abspath(__file__))
    # 方式1: 同目录下的嵌入副本
    local = os.path.join(skill_dir, "grid_trading.py")
    if os.path.exists(local):
        return local
    # 方式2: 项目 tools/ 目录
    project_dir = os.path.normpath(os.path.join(skill_dir, "../../.."))
    script = os.path.join(project_dir, "tools", "grid_trading.py")
    if os.path.exists(script):
        return script
    # 方式3: 常见项目路径
    candidates = [
        os.path.expanduser("~/ai-berkshire/tools/grid_trading.py"),
        os.path.expanduser("~/IdeaProjects/public/ai-berkshire/tools/grid_trading.py"),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    if os.environ.get("GRID_TRADING_SCRIPT"):
        return os.environ["GRID_TRADING_SCRIPT"]
    raise FileNotFoundError(
        "无法找到 grid_trading.py。请设置环境变量 GRID_TRADING_SCRIPT=/path/to/grid_trading.py"
    )


SCRIPT = _find_script()
GRID_SCRIPT = _find_grid_script()


def _run(cmd, *args, use_json=True):
    """调用 ashare_data.py，返回解析后的 dict。

    use_json=False 时，返回 {"text_output": "..."} 格式。
    """
    try:
        cmd_args = ["python3", SCRIPT]
        if use_json:
            cmd_args.append("--json")
        cmd_args.extend([cmd])
        cmd_args.extend(args)
        result = subprocess.run(
            cmd_args,
            capture_output=True, text=True, timeout=60)
        output = result.stdout.strip()
        if not output and result.stderr:
            return {"error": result.stderr[:200]}
        if result.returncode != 0:
            return {"error": f"exit={result.returncode}", "stderr": result.stderr[:200], "output": output[:200]}
        # 尝试 JSON 解析
        try:
            return json.loads(output)
        except json.JSONDecodeError:
            return {"text_output": output}
    except Exception as e:
        return {"error": str(e)}


def _run_grid(cmd, *args):
    """调用 grid_trading.py，返回文本输出。"""
    try:
        cmd_args = ["python3", GRID_SCRIPT, cmd]
        cmd_args.extend(args)
        result = subprocess.run(
            cmd_args,
            capture_output=True, text=True, timeout=60)
        return {"text_output": result.stdout, "stderr": result.stderr}
    except Exception as e:
        return {"error": str(e)}


# ─── A股数据（ashare_data.py）────────────────────────────

def fetch_etf(code, market="cn"):
    if market == "cn":
        return _run("etf", code)
    return _run_fallback_etf(code, market)


def fetch_stock(code, market="cn"):
    if market == "cn":
        data = _run("quote", code)
        fins = _run("financials", code)
        if isinstance(fins, dict) and "error" not in str(fins):
            data["financials"] = fins
        # 自动附加 K线数据（200日均线判断）
        kline = _run("kline", code, "--count", "250")
        if isinstance(kline, dict) and "error" not in str(kline):
            data["kline"] = kline
        return data
    return _run_fallback_stock(code, market)


def fetch_fund(code):
    return _run("fund", code)


def fetch_index(code):
    return _run("index", code)


def fetch_market():
    return _run("market")


def fetch_fx():
    return _run("fx")


def fetch_kline(code, count=250, adjust="qfq"):
    return _run("kline", code, "--count", str(count), "--adjust", adjust)


def fetch_dragon_tiger(date_str=None):
    args = []
    if date_str:
        args.extend(["--date", date_str])
    return _run("dragon_tiger", *args)


def fetch_north_flow(days=20):
    return _run("north_flow", "--days", str(days))


def fetch_news(code, limit=10):
    return _run("news", code, "--limit", str(limit))


def fetch_fund_flow(code, days=120):
    """个股资金流向 + 筹码集中度（双因子交叉验证）。"""
    return _run("fund_flow", code, "--days", str(days))


# ─── 网格交易（grid_trading.py）───────────────────────────

def grid_status(code):
    """查看网格状态。"""
    return _run_grid("status", code)


def grid_perf(code):
    """网格绩效分析（Sharpe/Sortino/MaxDD/胜率）。"""
    return _run_grid("perf", code)


def grid_tune(code):
    """网格参数优化（Grid Search）。"""
    return _run_grid("tune", code)


def grid_trend(code):
    """趋势过滤器（MA均线+布林带+ATR）。"""
    return _run_grid("trend", code)


def grid_table(code):
    """生成网格价格表。"""
    return _run_grid("table", code)


def grid_signal(code):
    """量价信号。"""
    return _run_grid("signal", code)


def grid_risk(code):
    """风险检查。"""
    return _run_grid("risk", code)


# ─── 港股/美股 fallback（yfinance）───────────────────────

def _run_fallback_etf(code, market):
    """yfinance 后备"""
    try:
        import yfinance as yf
        if market == "hk" and not code.endswith(".HK"):
            code += ".HK"
        i = yf.Ticker(code).info
        h = yf.Ticker(code).history(period="1y")
        r = {
            "code": code, "type": "ETF", "market": market.upper(),
            "name": i.get("longName"), "price": i.get("currentPrice"),
            "aum": i.get("totalAssets"),
            "expense_ratio": i.get("annualReportExpenseRatio"),
        }
        if not h.empty and len(h) >= 200:
            ma = float(h["Close"].iloc[-200:].mean())
            r["ma200"] = round(ma, 2)
        return r
    except ImportError:
        return {"error": "yfinance not installed"}
    except Exception as e:
        return {"error": f"yfinance: {e}"}


def _run_fallback_stock(code, market):
    try:
        import yfinance as yf
        i = yf.Ticker(code).info
        return {
            "code": code, "name": i.get("longName"), "market": market.upper(),
            "price": i.get("currentPrice"), "pe": i.get("trailingPE"),
            "pb": i.get("priceToBook"), "sector": i.get("sector"),
        }
    except ImportError:
        return {"error": "yfinance not installed"}
    except Exception as e:
        return {"error": f"yfinance: {e}"}


# ─── CLI ────────────────────────────────────────────

import argparse


def main():
    p = argparse.ArgumentParser(description="投资数据获取工具（自包含，零依赖）")
    p.add_argument("command",
                   choices=["etf", "stock", "fund", "index", "market", "fx",
                            "kline", "dragon_tiger", "north_flow", "news", "fund_flow",
                            "grid_status", "grid_perf", "grid_tune", "grid_trend",
                            "grid_table", "grid_signal", "grid_risk"])
    p.add_argument("ticker", nargs="?", default="")
    p.add_argument("--market", choices=["cn", "hk", "us"], default="cn")
    p.add_argument("--count", type=int, default=250, help="K线数量")
    p.add_argument("--days", type=int, default=20, help="北向资金天数")
    p.add_argument("--date", help="龙虎榜日期 YYYY-MM-DD")
    a = p.parse_args()

    cmds = {
        "etf": lambda: fetch_etf(a.ticker, a.market),
        "stock": lambda: fetch_stock(a.ticker, a.market),
        "fund": lambda: fetch_fund(a.ticker),
        "index": lambda: fetch_index(a.ticker),
        "market": fetch_market,
        "fx": fetch_fx,
        "kline": lambda: fetch_kline(a.ticker, a.count),
        "dragon_tiger": lambda: fetch_dragon_tiger(a.date),
        "north_flow": lambda: fetch_north_flow(a.days),
        "news": lambda: fetch_news(a.ticker),
        "fund_flow": lambda: fetch_fund_flow(a.ticker, a.days),
        "grid_status": lambda: grid_status(a.ticker),
        "grid_perf": lambda: grid_perf(a.ticker),
        "grid_tune": lambda: grid_tune(a.ticker),
        "grid_trend": lambda: grid_trend(a.ticker),
        "grid_table": lambda: grid_table(a.ticker),
        "grid_signal": lambda: grid_signal(a.ticker),
        "grid_risk": lambda: grid_risk(a.ticker),
    }
    data = cmds[a.command]()
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
