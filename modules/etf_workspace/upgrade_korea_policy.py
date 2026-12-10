#!/usr/bin/env python3
"""Activate optional Korean reference handling without changing prices or fills."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

import copy
from datetime import datetime
from modules.etf_workspace import intraday_t_monitor as m
from modules.etf_workspace.daily_plan_generator import load_report

def upgrade(store,now):
    with m.locked(store.runtime):
        registry=store._read();original=copy.deepcopy(registry);changes=[]
        for plan in registry['plans']:
            cfg=plan['config']
            if plan['status']!='published' or cfg['plan_date']!=str(now.date()):continue
            if cfg.get('reference_availability_policy')==m.KOREA_AVAILABILITY_POLICY:continue
            if not any(s['source']=='korea' for s in m.reference_specs(cfg).values()):continue
            previous={'revision':plan['revision'],'config':copy.deepcopy(cfg),'analysis':copy.deepcopy(plan.get('analysis')),'updated_at':plan['updated_at'],'change':'korea_advisory_upgrade'}
            cfg.update(reference_availability_policy=m.KOREA_AVAILABILITY_POLICY,trade_logic_effective_at=now.isoformat())
            cfg['rule_version']=m.policy_rule_version(cfg);m.validate_config(cfg)
            plan.update(revision=plan['revision']+1,updated_at=now.isoformat(),previous_versions=(plan.get('previous_versions',[])+[previous])[-10:])
            changes.append({'id':plan['id'],'revision':plan['revision']})
        if changes:
            report=load_report(store.runtime,now.date());by_id={p['id']:p for p in registry['plans']}
            report['plans']=[copy.deepcopy(by_id[p['id']]) for p in report.get('plans',[])]
            report['reference_availability_updated_at']=now.isoformat()
            store.db.save_workspace(registry,documents={store.runtime/'analysis'/str(now.date())/'report.json':report,
                store.runtime/'research'/'policy-upgrades'/f'{now.date()}-korea-advisory-v1.json':{'effective_at':now.isoformat(),'original_workspace':original,'changes':changes}})
        return {'changes':changes,'policy':m.KOREA_AVAILABILITY_POLICY,'effective_at':now.isoformat()}
