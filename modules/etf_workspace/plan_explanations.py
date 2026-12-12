#!/usr/bin/env python3
"""执行说明的纯展示逻辑。

从 daily_plan_generator 抽离：只读取已冻结的计划配置和分析结果，生成执行
摘要、执行状态与约束拒绝原因，不读写存储、不计算份额或交易价格。组合策略
名称统一由 modules.etf_workspace.strategy_presentation.strategy_name(cfg)
提供，避免不同调仓节奏的策略被写成同一固定文案。
"""

EXPLANATION_VERSION='execution-explanation-v1'
CONSTRAINT_LABELS={
    'base_lot':'底仓按现有比例不足一个100份交易单位',
    'cash':'所需现金超过该标的预留额度',
    'risk':'压力损失超过该标的风险额度',
    'net_reward':'扣费及滑点后的目标净收益不为正',
    'reward_risk':'净收益风险比未达到1.2',
}

def candidate_rejection_reasons(choice):
    return [CONSTRAINT_LABELS[c] for c in choice.get('risk',{}).get('diagnostics',{}).get('rejection_codes',[]) if c in CONSTRAINT_LABELS]

def execution_summary(plans):
    if plans and all(p['config'].get('portfolio_policy') for p in plans):
        # 延迟导入：只有组合摘要需要策略命名，普通T仓与独立测试无需加载该模块。
        from modules.etf_workspace import strategy_presentation
        name=strategy_presentation.strategy_name(plans[0]['config']).rstrip('。')
        names={'buy':'买入','sell':'卖出','hold':'持有'}
        return (f'{name}。' if name else '')+' '.join(
            f"{p['config']['symbol'][2:]} {names[p['config']['allocation']['action']]}，预计{p['config']['allocation']['planned_quantity']}份。"
            for p in plans)
    enabled=sum(bool(p['config'].get('entry_enabled',True)) for p in plans)
    summary=f"最终执行状态：{len(plans)}个标的，{enabled}个允许条件入场，{len(plans)-enabled}个观望。"
    if plans and not enabled:summary+='全部暂停新增T仓；盘中形态满足也不会自行恢复入场许可。'
    labels={'long':'正T','short':'反T'}
    for p in plans:
        cfg=p['config'];a=p.get('analysis',{});symbol=cfg['symbol'][2:]
        if cfg.get('entry_enabled',True):
            sides='／'.join(labels.get(v,v) for v in cfg.get('allowed_entry_sides',[]))
            summary+=f" {symbol}：允许{sides}条件入场，每笔{cfg.get('planned_quantity',cfg['trade_quantity'])}份，仍须实时确认。"
        else:summary+=f" {symbol}：观望（{'；'.join(a.get('disabled_reasons',[])) or '程序未放行'}）。"
    return summary

def apply_execution_explanation(plan):
    cfg=plan['config'];a=plan['analysis'];choice=a.get('chosen_candidate',{})
    if cfg.get('portfolio_policy'):
        allocation=cfg['allocation']
        a['execution_status']={'version':cfg['portfolio_policy'],'entry_enabled':allocation['action']!='hold',
                               'planned_quantity':allocation['planned_quantity'],'action':allocation['action'],
                               'disabled_reasons':allocation['blocked_reasons']}
        return plan
    reasons=a.setdefault('disabled_reasons',[])
    if choice.get('cap')==0 and choice.get('risk',{}).get('diagnostics'):
        reasons[:]=[r for r in reasons if r!='无可用交易份额或模型建议观望']
        for reason in candidate_rejection_reasons(choice):
            if reason not in reasons:reasons.append(reason)
        if a.get('mode')=='observe' and '模型建议观望' not in reasons:reasons.append('模型建议观望')
        if a.get('rationale_source')!='computed_constraints':a['original_model_rationale']=a.get('rationale','')
        a['rationale']='所选候选未通过程序约束：'+'；'.join(candidate_rejection_reasons(choice))+'。这是程序逐项核验的结果，所选候选不可执行。'
        a['rationale_source']='computed_constraints'
    a['enabled']=bool(cfg.get('entry_enabled',True))
    a['execution_status']={'version':EXPLANATION_VERSION,'entry_enabled':a['enabled'],
                           'planned_quantity':cfg.get('planned_quantity',cfg['trade_quantity']) if a['enabled'] else 0,
                           'allowed_entry_sides':cfg.get('allowed_entry_sides',[]) if a['enabled'] else [],
                           'disabled_reasons':list(reasons),'candidate_constraints':choice.get('risk',{}).get('diagnostics')}
    return plan
