#!/usr/bin/env python3
"""Forward-only policy activation; preserve all prices, permissions and actual fills."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

import argparse
import copy
import json
from datetime import datetime
from modules.etf_workspace import intraday_t_monitor as m
from modules.etf_workspace import entry_setup as setup
from modules.etf_workspace.trading_workspace import PlanStore
from modules.etf_workspace.daily_plan_generator import load_report

def upgrade(store,now,dry_run=False):
    with m.locked(store.runtime):
        registry=store._read();original=copy.deepcopy(registry);changes=[]
        for plan in registry['plans']:
            cfg=plan['config']
            if plan['status']!='published' or cfg['plan_date']!=str(now.date()):continue
            if cfg.get('entry_setup_policy')==setup.VERSION and cfg.get('exit_policy')==setup.EXIT_VERSION:continue
            previous={'revision':plan['revision'],'config':copy.deepcopy(cfg),'analysis':copy.deepcopy(plan.get('analysis')),'updated_at':plan['updated_at'],'change':'trade_logic_upgrade'}
            cfg.update(entry_setup_policy=setup.VERSION,exit_policy=setup.EXIT_VERSION,rule_version=m.policy_rule_version(cfg),trade_logic_effective_at=now.isoformat())
            m.validate_config(cfg)
            plan.update(revision=plan['revision']+1,updated_at=now.isoformat(),previous_versions=(plan.get('previous_versions',[])+[previous])[-10:])
            changes.append({'id':plan['id'],'revision':plan['revision'],'effective_at':now.isoformat()})
        result={'status':'preview' if dry_run else 'upgraded','version':setup.RULE_VERSION,'changes':changes,'prices_quantities_permissions_unchanged':True,'actual_fills_unchanged':True}
        if not dry_run and changes:
            report=load_report(store.runtime,now.date());changed={p['id']:p for p in registry['plans']}
            if report.get('plans'):report['plans']=[copy.deepcopy(changed[p['id']]) for p in report['plans']]
            report['trade_logic_updated_at']=now.isoformat()
            store.db.save_workspace(registry,documents={store.runtime/'analysis'/str(now.date())/'report.json':report,
                store.runtime/'research'/'policy-upgrades'/f'{now.date()}-{setup.RULE_VERSION}.json':{'result':result,'original_workspace':original}})
        return result

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--runtime',required=True);p.add_argument('--config',required=True);p.add_argument('--dry-run',action='store_true');args=p.parse_args()
    print(json.dumps(upgrade(PlanStore(args.runtime,args.config),datetime.now(m.CN),args.dry_run),ensure_ascii=False))
