#!/usr/bin/env python3
"""Initialize/migrate, verify, inspect comments, backup or export the trading database."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

import argparse,json
from modules.etf_workspace.trading_workspace import PlanStore

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['init','status','comments','backup','export']);p.add_argument('--runtime',required=True);p.add_argument('--config',required=True);p.add_argument('--destination');a=p.parse_args()
    store=PlanStore(a.runtime,a.config)
    if a.action in ('init','status'):result=store.db.status()
    elif a.action=='comments':result=store.db.comments()
    elif a.action=='backup':
        if not a.destination:raise ValueError('备份需要--destination')
        result={'backup':store.db.backup(a.destination)}
    else:store.db.export_legacy();result={'exported':True,'warning':'仅用于离线回滚；导出不改变数据库权威状态'}
    print(json.dumps(result,ensure_ascii=False,indent=2))
if __name__=='__main__':main()
