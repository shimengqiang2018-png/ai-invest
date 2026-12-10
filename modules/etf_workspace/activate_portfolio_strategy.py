"""Activate the selected deterministic signal policy in the database facade."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

import argparse
from datetime import date, datetime, time, timedelta
import uuid
import json

from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace import daily_plan_data as data
from modules.etf_workspace import portfolio_signal_policy as portfolio
from modules.etf_workspace.trading_workspace import PlanStore


def activate(store,effective=None,now=None):
    now=now or datetime.now(monitor.CN)
    day=effective or now.date()
    if effective is None:
        if now.time()>=time(9,10):day+=timedelta(days=1)
        while not data.trading_day(day):day+=timedelta(days=1)
    if day<now.date() or not data.trading_day(day) or (day==now.date() and now.time()>=time(9,10)):
        raise ValueError('策略须从未开始生成计划的交易日生效')
    path=store.runtime/'strategy'/'active.json'
    with monitor.locked(store.runtime):
        previous=monitor.storage.read_document(path,{})
        if previous.get('enabled') and previous.get('version')==portfolio.VERSION and previous.get('effective_date')==str(day):
            return previous
        policy={'version':portfolio.VERSION,'enabled':True,'effective_date':str(day),'activated_at':now.isoformat(),
                'revision':previous.get('revision',0)+1,'model':'A_equal_four_weekly',
                'target_weights':{symbol:'0.2' for symbol in portfolio.SYMBOLS},'cash_target':'0.2',
                'execution':'weekly_first_session_sell_then_next_common_session_buy',
                'commission_rate':'0.00005','minimum_commission':'0.2',
                'evidence':'docs/etf-strategy-validation-round2-20261113.md',
                'selection':'历史风险收益比较后由用户授权选用，未来表现持续留档',
                'previous_policy':previous}
        revision=store.runtime/'strategy'/'revisions'/f'{uuid.uuid4().hex}.json'
        store.db.save_workspace(store._read(),{path:policy,revision:policy})
        return policy


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime',default=str(monitor.DEFAULT_RUNTIME))
    parser.add_argument('--config',default=str(monitor.DEFAULT_CONFIG))
    parser.add_argument('--effective',type=date.fromisoformat)
    args=parser.parse_args()
    policy=activate(PlanStore(args.runtime,args.config),args.effective)
    print(json.dumps({'version':policy['version'],'effective_date':policy['effective_date'],'revision':policy['revision']},ensure_ascii=False))


if __name__=='__main__':
    main()
