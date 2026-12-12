"""Display labels for frozen ETF plans. No market or account dependencies."""

WEEKLY = "portfolio-equal20-weekly-v1"
FIXED60 = "portfolio-us-reference-fixed60-v1"
FIXED60_NAME = "海外参考动量＋固定60%仓位"


def strategy_name(cfg):
    return cfg.get("strategy_name") or {
        WEEKLY: "四ETF等权周再平衡",
        FIXED60: FIXED60_NAME,
    }.get(cfg.get("portfolio_policy"), "组合调仓")


def rebalance_note(cfg):
    return {
        WEEKLY: "按周调整仓位",
        FIXED60: "每日盘前评估，调仓时先卖后买",
    }.get(cfg.get("portfolio_policy"), "按当日计划调仓")
