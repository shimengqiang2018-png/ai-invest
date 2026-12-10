"""Activate the explicitly selected policy; preserve account, cash and risk floor."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from datetime import datetime, time, timedelta, date
import argparse
import json
import uuid
from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace import daily_plan_data as data
from modules.etf_workspace import us_reference_fixed60 as policy
from modules.etf_workspace.trading_workspace import PlanStore


def activate(store, effective=None, now=None):
    now = now or datetime.now(monitor.CN)
    day = effective or now.date()
    if effective is None:
        if now.time() >= time(9,10):day += timedelta(days=1)
        while not data.trading_day(day):day += timedelta(days=1)
    if day < now.date() or not data.trading_day(day) or (day == now.date() and now.time() >= time(9,10)):
        raise ValueError('只能从尚未开始发布计划的交易日生效')
    path = store.runtime/'strategy/active.json'
    with monitor.locked(store.runtime):
        old = monitor.storage.read_document(path,{})
        if old.get('version') == policy.VERSION and old.get('effective_date') == str(day) and old.get('enabled'):
            return old
        active = {'version':policy.VERSION,'name':policy.NAME,'enabled':True,'effective_date':str(day),
                  'activated_at':now.isoformat(),'updated_at':now.isoformat(),'revision':old.get('revision',0)+1,
                  'model':'overnight_us_fixed60','risk_target':'.60','maximum_total_target':'.95',
                  'execution':'daily_prior_close_momentum_sell_first_confirmed_cash_buy',
                  'commission_rate':'0.00005','minimum_commission':'0.2','buy_floor':old.get('buy_floor','0'),
                  'intraday_observer_enabled':False,'intraday_mode':'disabled',
                  'evidence':'research/20261203-overnight-reference/protocol.json',
                  'selection':'用户明确要求切换原版海外参考动量＋固定60%仓位；不使用换仓缓冲优化版',
                  'status':'awaiting_fresh_account_and_preopen_data','previous_policy':old}
        revision = store.runtime/'strategy/revisions'/f'{uuid.uuid4().hex}.json'
        store.db.save_workspace(store._read(),{path:active,revision:active,
            store.runtime/'strategy/us60-state.json':{'activated_at':now.isoformat()}})
    return active


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--runtime',default=str(monitor.DEFAULT_RUNTIME))
    p.add_argument('--config',default=str(monitor.DEFAULT_CONFIG))
    p.add_argument('--effective',type=date.fromisoformat)
    args = p.parse_args()
    result = activate(PlanStore(args.runtime,args.config),args.effective)
    print(json.dumps({k:result[k] for k in ('version','name','effective_date','revision','status')},ensure_ascii=False))
