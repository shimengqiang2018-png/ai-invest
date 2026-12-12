"""Format ETF notifications without changing delivery or account state."""
from modules.etf_workspace.strategy_presentation import rebalance_note


def build_notification(event, report, cfg, now):
    head = f"{now:%m-%d %H:%M:%S} | {event['kind']}\n{event['message']}\n"
    subject = f"{cfg.get('name', cfg['symbol'])} {cfg['symbol']}｜计划 {cfg['plan_date']}\n"
    if cfg.get('portfolio_policy'):
        limit = event.get('price_limit', report.get('price', '未知'))
        return (head + subject +
                f"参考限价={limit}，份额={event['quantity']}\n"
                f"{rebalance_note(cfg)}；请核对最新盘口，成交后登记核心调仓。")
    return (head + subject +
            f"价格={report.get('price', '未知')}，份额={event['quantity']}，联动评分={report.get('score')}\n"
            f"参照={report.get('directions')}；仅提醒，成交后请登记。")
