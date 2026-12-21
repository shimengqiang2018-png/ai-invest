"""Production plan generation for the user-selected fixed 60% strategy."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from datetime import datetime, time
from concurrent.futures import ThreadPoolExecutor
import uuid

from modules.etf_workspace import us_reference_fixed60 as policy
from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace import daily_plan_data as data


def generate(store, target, now, preview, active):
    try:
        from modules.etf_workspace import daily_plan_generator as generator
    except ModuleNotFoundError:
        import modules.etf_workspace.daily_plan_generator as generator
    folder = store.runtime/'analysis'/str(target)
    state_path = store.runtime/'strategy/us60-state.json'
    analysis_id = uuid.uuid4().hex
    result = dict(status='running',analysis_id=analysis_id,plan_date=str(target),
                  started_at=now.isoformat(),strategy_policy=policy.VERSION,
                  strategy_name=policy.NAME,data_cutoff=str(data.previous_session(target)))
    try:
        account = generator.account_view(store)
        if not account:
            raise ValueError('尚未配置账户')
        confirmation_floor = active.get('activated_at',now.isoformat())[:10]
        if account.get('confirmed_at','')[:10] < confirmation_floor:
            raise ValueError('正式策略已切换；账户最后确认于 '+account.get('confirmed_at','未知')[:10]+'，请更新实际持仓及现金后生成买卖建议')
        if account.get('pending_reconciliation_count',0):
            raise ValueError('存在待核对真实成交，暂停新计划')
        inputs = policy.collect(account,target,now)
        for holding in account['holdings']:
            if holding['quantity'] and any(d > account['confirmed_at'][:10] for d in inputs['daily'][holding['symbol']].get('corporate_action_dates',[])):
                raise ValueError('账户确认后发生分红/折算，请重新核对账户 '+holding['symbol'])
        generator.atomic_json(folder/'runs'/f'{analysis_id}-inputs.json',inputs)
        state = monitor.storage.read_document(state_path,{})
        selected = policy.decision(inputs,account,target,state)
        template = monitor.load_config(store.seed_config)
        records = policy.build_records(account,inputs,template,target,analysis_id,selected,active.get('buy_floor'))
        try:
            from modules.etf_workspace.etf_session_notices import fetch_session_notice
        except ModuleNotFoundError:
            from etf_session_notices import fetch_session_notice
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = {r['config']['symbol']:pool.submit(fetch_session_notice,r['config']['symbol'],target,now)
                    for r in records if r['config']['base_quantity'] or r['config']['allocation']['action'] != 'hold'}
            notices = {}
            for symbol,job in jobs.items():
                try:notices[symbol] = job.result()
                except Exception as exc:notices[symbol] = {'status':'unavailable','error':type(exc).__name__}
        for record in records:
            record['config']['allocation']['account_confirmation_not_before'] = confirmation_floor
            record['config']['session_notice'] = notices.get(record['config']['symbol'],{'status':'unavailable'})
            monitor.validate_config(record['config'])
        finished = datetime.now(monitor.CN)
        if not preview and (target != finished.date() or finished.time() >= time(9,10)):
            raise ValueError('仅在当日09:10前发布正式计划')
        plans = records if preview else generator.publish_batch(store,records,generator.fingerprint(account),analysis_id,finished)
        result.update(status='preview' if preview else 'complete',finished_at=finished.isoformat(),
                      plans=plans,account=account,decision=selected,source_errors={},news={},overnight={},
                      budgets=generator.nav_and_budget(account,{s:d['bars'][-1]['close'] for s,d in inputs['daily'].items()}),
                      summary=f'{policy.NAME}；风险标的{selected["selected"] or "无"}，国债条件'+('满足' if selected['bond_eligible'] else '不满足')+'；先卖后买，成交后登记',
                      model={'model':'overnight_us_fixed60','provider':'local_rules','usage':{}},
                      limitations=['海外复权历史以Yahoo快照为基准，国内收盘续接与局部核对不代表全历史双源验证',
                                   '同类产品按前21日成交额代理择一，未证明历史市值最大',
                                   '追踪止损从本策略确认持仓状态起记录，不虚构历史实盘持有峰值',
                                   '买入只使用确认现金，卖出成交登记后不足部分由下次计划继续核对',
                                   '研究收益回撤比未达到2；未来收益与回撤不保证'])
        if not preview:
            with monitor.locked(store.runtime):
                store.db.save_workspace(store._read(),{state_path:selected['state'],folder/'report.json':result})
    except Exception as exc:
        result.update(status='failed',finished_at=datetime.now(monitor.CN).isoformat(),
                      message=str(exc)[:240] if isinstance(exc,ValueError) else type(exc).__name__)
    generator.atomic_json(folder/'runs'/f'{analysis_id}.json',result)
    generator.atomic_json(folder/('preview.json' if preview else 'report.json'),result)
    if not preview:
        with monitor.locked(store.runtime):
            active_path = store.runtime/'strategy/active.json'
            current = monitor.storage.read_document(active_path,{})
            if current.get('version') == policy.VERSION and current.get('revision') == active.get('revision'):
                current.update(status='ready' if result['status'] == 'complete' else 'blocked',
                               last_analysis_date=str(target),last_analysis_status=result['status'])
                store.db.save_workspace(store._read(),{active_path:current})
    return result
