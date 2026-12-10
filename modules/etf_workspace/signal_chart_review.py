"""After-close, per-instrument chart/decision reconciliation. Never emits orders.

The fixed local-turn benchmark uses future bars, solely for visual diagnosis.
Every causal gate and rule replay uses only the evidence saved at that poll.
"""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
import math
from modules.etf_workspace import intraday_t_monitor as m

BUY_KINDS={'BUY_T','SHORT_FAILURE','SHORT_TIME_EXIT','SHORT_BUYBACK'}
SELL_KINDS={'SELL_T','LONG_STOP','LONG_TIME_EXIT','LONG_TAKE_PROFIT','LONG_EARLY_EXIT'}
RISK_EXITS={'LONG_STOP','SHORT_FAILURE','LONG_TIME_EXIT','SHORT_TIME_EXIT','LONG_EARLY_EXIT'}
POLICY={'version':'chart-alignment-v1','resolution':'5m','pivot_neighbor_bars':2,
        'minimum_swing_fraction':.0035,'minimum_swing_ticks':4,'tick_size':.001,
        'require_positive_volume':True,'observe_reference_quantity_cap':1000,
        'swing_allows_scheduled_lunch':True,
        'matching_window_minutes':10,'automatic_rule_changes':False,
        'note':'固定参数的事后局部转折对照，使用左右各2根闭合线；不是盘中可提前知道的最佳点，不计入交易胜率。缺口不连线；转折确认不跨午休，同日波段可持有经过正常午休，不跨异常缺口，不用单日结果自动改参数。'}


def stamp(value):
    return datetime.fromisoformat(value).astimezone(m.CN)


def continuous(bars):
    return all(stamp(b['at'])-stamp(a['at'])==timedelta(minutes=5) for a,b in zip(bars,bars[1:]))


def trading_sequence(bars):
    return continuous(bars) and all(isinstance(b.get('volume'),(int,float)) and math.isfinite(b['volume']) and b['volume']>0 for b in bars)


def holding_sequence(bars):
    """A T may span the scheduled lunch closure; never bridge an unexpected gap."""
    return all(m.reference_step(stamp(a['at']),stamp(b['at']),lunch=True) for a,b in zip(bars,bars[1:])) and all(isinstance(b.get('volume'),(int,float)) and math.isfinite(b['volume']) and b['volume']>0 for b in bars)


def chart_bars(bars):
    valid={}
    for b in bars:
        if all(isinstance(b.get(k),(int,float)) and math.isfinite(b[k]) and b[k]>0 for k in ('low','high','close')) and b['low']<=b['close']<=b['high']:
            valid[b['at']]=b
    return sorted(valid.values(),key=lambda b:stamp(b['at']))


def retrospective_turns(bars,cfg):
    """Local extrema of closes; no crossing missing bars or session breaks."""
    candidates=[];n=POLICY['pivot_neighbor_bars'];segments=[0]*len(bars)
    for i in range(1,len(bars)):segments[i]=segments[i-1]+int(not trading_sequence(bars[i-1:i+1]))
    for i in range(n,len(bars)-n):
        window=bars[i-n:i+n+1]
        if not trading_sequence(window):continue
        values=[b['close'] for b in window];value=bars[i]['close']
        action='buy' if value==min(values) and values.index(value)==n and min(values)<max(values) else 'sell' if value==max(values) and values.index(value)==n and min(values)<max(values) else None
        if action:
            point={'id':f"turn-{action}-{bars[i]['at']}",'at':bars[i]['at'],'price':value,'action':action,
                   'confirmed_after':bars[i+n]['at'],'bar_index':i,'segment':segments[i],'hindsight_only':True}
            if candidates and candidates[-1]['action']==action and candidates[-1]['segment']==segments[i]:
                prior=candidates[-1]
                if (value<prior['price'] if action=='buy' else value>prior['price']):candidates[-1]=point
            else:candidates.append(point)
    selected={};swings=[]
    # Disabled plans use a 100-lot config placeholder, not an executable T size.
    quantity=(min(POLICY['observe_reference_quantity_cap'],cfg.get('base_quantity',1000)) if cfg.get('entry_enabled') is False else
              cfg.get('planned_quantity') or cfg.get('trade_quantity',100))
    for start,end in zip(candidates,candidates[1:]):
        if not holding_sequence(bars[start['bar_index']:end['bar_index']+1]):continue
        move=abs(end['price']-start['price'])
        threshold=max(POLICY['minimum_swing_ticks']*POLICY['tick_size'],start['price']*POLICY['minimum_swing_fraction'])
        if move<threshold:continue
        net=(abs(Decimal(str(end['price']))-Decimal(str(start['price'])))-Decimal('.002'))*quantity-m.commission(start['price'],quantity,cfg)-m.commission(end['price'],quantity,cfg)
        if net<=0:continue
        selected[start['id']]=start;selected[end['id']]=end
        swings.append({'start_turn':start['id'],'end_turn':end['id'],'side':'long' if start['action']=='buy' else 'short',
                       'start_at':start['at'],'end_at':end['at'],'start_price':start['price'],'end_price':end['price'],
                       'gross_fraction':move/start['price'],'reference_quantity':quantity,'diagnostic_net':str(net),'hindsight_only':True})
    return sorted(selected.values(),key=lambda p:stamp(p['at'])),swings


def restore(row):
    return {k:m.Feed([m.Bar(stamp(b['at']),b['high'],b['low'],b['close'],b['volume'],b.get('open')) for b in f.get('bars',[])],
                     f['price'],stamp(f['quote_at']),f.get('open'),f.get('previous'),delay_seconds=f.get('delay_seconds',0),source=f.get('source','unknown'),bid=f.get('bid'),ask=f.get('ask'),vwap=f.get('vwap'),valuation=f.get('valuation'))
            for k,f in row.get('feeds',{}).items()}


def replay(row):
    state={'position':row['report'].get('position'),'completed':{}}
    if row['report'].get('status')=='daily_round_complete':state['completed']={row['at'][:10]:1}
    return m.assess(restore(row),state,row['config'],stamp(row['at']))


def match_turns(points,turns):
    """Maximize one-to-one matches, then minimize timing distance; fixed policy."""
    result=[];limit=POLICY['matching_window_minutes']*60
    for action in ('buy','sell'):
        indices=[i for i,p in enumerate(points) if p['action']==action and p['kind'] not in RISK_EXITS and p.get('price_chart_consistent') is True]
        targets=[j for j,t in enumerate(turns) if t['action']==action]
        dp=[[ (0,0,[]) for _ in range(len(targets)+1)] for _ in range(len(indices)+1)]
        for a,i in enumerate(indices,1):
            for b,j in enumerate(targets,1):
                choices=[dp[a-1][b],dp[a][b-1]];p=points[i];t=turns[j]
                distance=abs((stamp(p['at'])-stamp(t['at'])).total_seconds())
                if distance<=limit and p.get('chart_segment')==t.get('segment'):
                    count,cost,pairs=dp[a-1][b-1];choices.append((count+1,cost-distance,pairs+[(i,j)]))
                dp[a][b]=max(choices,key=lambda x:(x[0],x[1]))
        result.extend(dp[-1][-1][2])
    return result


def sample_blockers(row,action,assessment):
    cfg=row['config'];report=row['report'];now=stamp(row['at']);feeds=restore(row);etf=feeds.get('etf');side='long' if action=='buy' else 'short'
    blockers=[]
    def add(code,reason):blockers.append({'code':code,'reason':reason})
    position=report.get('position')
    if position and action==('sell' if position['side']=='long' else 'buy'):
        if etf is None or not m.fresh_quote(etf,now,cfg):return [{'code':'data_quality','reason':'已有T仓待退出，但当时ETF报价无效，不能核实退出价格'}]
        exits=SELL_KINDS-{'SELL_T'} if position['side']=='long' else BUY_KINDS-{'BUY_T'}
        if any(e['kind'] in exits for e in report.get('events',[])):return [{'code':'delivery_or_matching','reason':'当时已有退出判断，但对照窗口无对应通知；核对退出通知发送及去重'}]
        text=(f"已有正T仓，当时报价{etf.price:.3f}，原止盈{cfg['take_profit']:.3f}、止损{cfg['stop_loss']:.3f}，未触发原退出规则" if position['side']=='long' else
              f"已有反T仓，当时报价{etf.price:.3f}，原回补买区{cfg['buy_zone'][0]:.3f}–{cfg['buy_zone'][1]:.3f}、硬性回补线{cfg['reverse_stop']:.3f}，未触发原回补规则")
        return [{'code':'exit_policy','reason':text+'；此处核对退出条件，不套用新增入场的方向/资金限制'}]
    if cfg.get('entry_enabled') is False:add('plan_observe','盘前观望，未允许新增T仓')
    if side not in cfg.get('allowed_entry_sides',['long','short']):add('plan_direction','盘前未允许'+('正T买入' if side=='long' else '反T卖出'))
    if cfg.get('weekly_direction') is not None and side not in cfg['weekly_direction']['allowed_entry_sides']:
        add('weekly_direction','已完成周线量价方向未允许该方向；未完成周没有替代完整周方向')
    if cfg.get('wyckoff_policy')==m.wyckoff.VERSION and not assessment.get('wyckoff',{}).get('entry_allowed',{}).get(side,False):
        add('own_price_volume','标的自身量价背景、推进或测试尚未允许该方向')
    risk=report.get('portfolio_risk',{})
    if risk.get('allowed') is False and risk.get('category')!='analysis_observe':add('portfolio_risk',risk.get('reason','组合风控未通过'))
    elif risk.get('allowed') and side not in risk.get('allowed_sides',['long','short']):add('portfolio_risk','实时资金或底仓未允许该方向')
    if not '09:45'<=now.strftime('%H:%M')<'14:20':add('entry_window','不在09:45–14:20新增入场时段')
    if report.get('position') or report.get('status') in ('tracking_fill','daily_round_complete','older_position_open'):add('position_limit','已有T仓、当日轮次已完成或旧仓待处理')
    if etf is None or not m.fresh_quote(etf,now,cfg):add('data_quality','ETF当时无有效新鲜报价，不能核实买卖点')
    else:
        zone=cfg['buy_zone'] if side=='long' else [cfg['sell_floor'],cfg['sell_zone'][1]]
        setup=assessment.get('entry_setup',{}).get(side)
        if setup and not setup.get('price_accepted'):add('entry_setup',setup['reason'])
        if not setup and not zone[0]<=etf.price<=zone[1]:add('plan_price',f"当时报价{etf.price:.3f}未在计划区间{zone[0]:.3f}–{zone[1]:.3f}")
        if cfg.get('intraday_replan'):
            price_basis=assessment.get('gap_check') or report.get('gap_check',{})
            if not price_basis.get('passed'):add('price_basis',price_basis.get('reason','日内重规划价格基准证据缺失或未确认'))
        elif not etf.open or not etf.previous or abs(etf.open/etf.previous-1)>cfg['gap_limit']:add('opening_gap','开盘价缺失或跳空超过计划限制')
        bars=etf.bars
        if assessment.get('aligned_bar_at'):bars=[b for b in bars if b.end<=stamp(assessment['aligned_bar_at'])]
        if len(bars)<4 or not bars or (now-bars[-1].end).total_seconds()>cfg['bar_max_age_seconds']:add('data_quality','当时ETF闭合K线不足或过期')
        elif not assessment.get('entry_checks',{}).get(side,{}).get('checks',{}).get('closed_pattern',m.bottom_confirmed(bars) if side=='long' else m.top_failed(bars)):
            add('closed_pattern','当时闭合5分钟结构未确认；新结构影子观察不等于允许入场')
        if side=='short' and assessment.get('entry_checks',{}).get('short',{}).get('checks',{}).get('zone_touched') is False:add('zone_touch','当时没有触及计划卖区')
        elif side=='short' and cfg.get('signal_engine_policy')!='common-closed-v1' and not any(cfg['sell_zone'][0]<=b.high<=cfg['sell_zone'][1] for b in bars[-8:]):add('legacy_zone_touch','旧规则要求闭合线最高价落在卖区内，即使价格穿过卖区也可能被挡住')
        if cfg.get('execution_quality_gate'):
            quality=m.execution_quality(etf,cfg,side,(setup or {}).get('entry_limit'))
            if not quality['passed']:add('execution_cost',quality['reason'])
    if assessment.get('score') is None:add('data_quality',assessment.get('entry_rejection','参照报价/闭合窗口当时不能形成有效联动评分'))
    elif (assessment['score']<cfg['score_threshold'] if side=='long' else assessment['score']>-cfg['score_threshold']):add('reference_score',f"当时联动评分{assessment['score']}未达到该方向阈值")
    if assessment.get('live_primary_veto',{}).get(side):add('primary_veto','主参照当时反向突破最近15分钟极值')
    expected='BUY_T' if side=='long' else 'SELL_T'
    if not blockers and any(e['kind']==expected for e in report.get('events',[])):add('delivery_or_matching','判断记录曾有该方向候选，但窗口内没有对应通知；需核对推送失败、冷却去重或匹配窗口')
    if not blockers:add('evidence_gap','现有记录无法完整解释未发信号，需要检查当时状态及通知日志')
    unique={}
    for b in blockers:
        if b['code'] in unique:
            if b['reason'] not in unique[b['code']]['reason']:unique[b['code']]['reason']+='；'+b['reason']
        else:unique[b['code']]=dict(b)
    return list(unique.values())


def review_alignment(rows,bars,cfg,signals=None):
    bars=chart_bars(bars);rows=sorted(rows,key=lambda r:stamp(r['at']));assessments={};replay_errors={}
    for row in rows:
        try:assessments[row['at']]=replay(row)
        except (ValueError,KeyError,TypeError,IndexError) as exc:replay_errors[row['at']]=type(exc).__name__
    turns,swings=retrospective_turns(bars,cfg)
    segments={};segment=0
    for i,b in enumerate(bars):
        if i and not trading_sequence(bars[i-1:i+1]):segment+=1
        segments[b['at']]=segment
    # None is useful for isolated tests; production supplies the accepted-notification ledger.
    events=signals if signals is not None else [{**e,'at':r['at'],'price':r['report'].get('price')} for r in rows for e in r['report'].get('events',[])]
    points=[];seen=set()
    for e in sorted(events,key=lambda e:stamp(e['at'])):
        if e.get('kind') not in BUY_KINDS|SELL_KINDS or not e.get('quantity'):continue
        if e['at'][:10]!=cfg['plan_date']:continue
        row=next((r for r in reversed(rows) if stamp(r['at'])<=stamp(e['at']) and (stamp(e['at'])-stamp(r['at'])).total_seconds()<=60),None)
        report=row['report'] if row else {};window=report.get('aligned_bar_at') or report.get('bar_ends',{}).get('etf') or e['at']
        key=(e['kind'],window)
        if key in seen:continue
        seen.add(key);action='buy' if e['kind'] in BUY_KINDS else 'sell';price=e.get('price')
        quote_at=report.get('quote_at') or (row or {}).get('feeds',{}).get('etf',{}).get('quote_at') or e['at']
        candle=next((b for b in bars if stamp(b['at'])-timedelta(minutes=5)<stamp(quote_at)<=stamp(b['at'])),None)
        price_ok=None if candle is None or price is None else candle['low']-.001<=price<=candle['high']+.001
        reproduced=None
        if row and row['at'] in assessments:
            reproduced=any(x['kind']==e['kind'] for x in assessments[row['at']]['events'])
            if e['kind'] not in ('BUY_T','SELL_T') and not report.get('position'):reproduced=None
            risk=report.get('portfolio_risk',{})
            if e['kind'] in ('BUY_T','SELL_T') and (risk.get('allowed') is False or (risk.get('allowed') and ('long' if action=='buy' else 'short') not in risk.get('allowed_sides',[]))):reproduced=False
        causes=[]
        if price_ok is False:causes.append({'code':'price_chart_mismatch','reason':f"信号价格{price}不在报价所属{candle['at']}分时范围{candle['low']}–{candle['high']}（允许1个最小价位误差）；核对报价时间及行情源"})
        if reproduced is False:
            if row and e['kind'] in ('BUY_T','SELL_T'):causes.extend(sample_blockers(row,action,assessments[row['at']]))
            else:causes.append({'code':'rule_replay_mismatch','reason':'原始状态和行情复算未产生该退出类型，需检查实际状态和配置版本'})
        if reproduced is None:causes.append({'code':'evidence_gap','reason':'缺少对应原始采样、仓位状态或复算失败，不能确认规则一致性'})
        first_trigger=next((r['at'] for r in rows if stamp(r['at'])<=stamp(e['at']) and
                            (r['report'].get('aligned_bar_at') or r['report'].get('bar_ends',{}).get('etf'))==window and
                            any(x['kind']==e['kind'] for x in r['report'].get('events',[]))),None)
        latency={'quote_age_seconds':round((stamp(e['at'])-stamp(quote_at)).total_seconds(),1),
                 'closed_bar_age_seconds':round((stamp(e['at'])-stamp(window)).total_seconds(),1),
                 'first_recorded_trigger_at':first_trigger,
                 'trigger_to_notification_seconds':round((stamp(e['at'])-stamp(first_trigger)).total_seconds(),1) if first_trigger else None,
                 'note':'通知账本时间为发送被通道接受的本轮时间，不是手机实际接收时间；不能据此断言网络推送延迟。'}
        points.append({'id':f"signal-{len(points)+1}",'at':e['at'],'quote_at':quote_at,'price':price,'kind':e['kind'],'action':action,
                       'rule_version':(row or {}).get('config',{}).get('rule_version','unknown'),
                       'chart_bar_at':candle['at'] if candle else None,'chart_segment':segments[candle['at']] if candle else None,'price_chart_consistent':price_ok,'original_rule_reproduced':reproduced,
                       'sample_at':row['at'] if row else None,'causes':causes,'latency_evidence':latency,
                       'source':'accepted_notification' if signals is not None else 'recorded_decision'})
    used_signals=set();used_turns=set()
    for i,j in match_turns(points,turns):
        used_signals.add(i);used_turns.add(j);p=points[i];t=turns[j]
        p.update(matched_turn=t['id'],timing_delta_minutes=round((stamp(p['at'])-stamp(t['at'])).total_seconds()/60,2));t['matched_signal']=p['id']
    for p in points:
        near=[t for t in turns if t['action']==p['action'] and t['segment']==p['chart_segment']]
        closest=min(near,key=lambda t:abs((stamp(p['at'])-stamp(t['at'])).total_seconds())) if near else None
        if p['price_chart_consistent'] is False:p['classification']='price_chart_mismatch'
        elif p['original_rule_reproduced'] is False:p['classification']='rule_replay_mismatch'
        elif p['price_chart_consistent'] is None or p['original_rule_reproduced'] is None:p['classification']='insufficient_evidence'
        elif p['kind'] in RISK_EXITS:p['classification']='risk_exit_not_turn_target'
        elif p.get('matched_turn'):p['classification']='near_retrospective_turn'
        elif closest:
            p.update(nearest_turn=closest['id'],timing_delta_minutes=round((stamp(p['at'])-stamp(closest['at'])).total_seconds()/60,2))
            if abs(p['timing_delta_minutes'])<=POLICY['matching_window_minutes']:p['classification']='additional_signal_same_turn'
            else:p['classification']='early_vs_retrospective_turn' if stamp(p['at'])<stamp(closest['at']) else 'late_vs_retrospective_turn'
        else:p['classification']='no_retrospective_benchmark'
    missed=[];causes=Counter()
    for j,t in enumerate(turns):
        if j in used_turns:continue
        candidates=[r for r in rows if abs((stamp(r['at'])-stamp(t['at'])).total_seconds())<=POLICY['matching_window_minutes']*60]
        samples=[]
        for row in candidates:
            if row['at'] in replay_errors:blocks=[{'code':'evidence_gap','reason':'原始规则无法复算：'+replay_errors[row['at']]}]
            else:blocks=sample_blockers(row,t['action'],assessments[row['at']])
            samples.append({'at':row['at'],'price':row['report'].get('price'),'blockers':blocks})
        best=min(samples,key=lambda s:(len(s['blockers']),abs((stamp(s['at'])-stamp(t['at'])).total_seconds()))) if samples else {'at':None,'blockers':[{'code':'missing_sampling','reason':'转折对照窗口内没有判断采样，不能倒推当时应发信号'}]}
        for b in best['blockers']:causes[b['code']]+=1
        missed.append({'turn_id':t['id'],'at':t['at'],'price':t['price'],'action':t['action'],'best_observed_sample':best,
                       'sample_count':len(samples),'classification':'unmatched_hindsight_turn','note':'图形有转折但没有对应通知，不自动认定漏报错误；先核对当时限制和证据。'})
    suggestions={
        'weekly_direction':('P2','核对完整周与本周未完成数据、双源方向及日线分歧；保留周线方向限制，不按事后极值解除'),
        'own_price_volume':('P2','逐标的核对新版背景、量价、测试及跟随证据；阈值继续使用独立交易日验证'),
        'data_quality':('P1','检查报价时效、K线缺口及交易时段同步，维持缺失数据禁止入场'),
        'legacy_zone_touch':('P1','核验已修复的区间触及规则，使用后续交易日样本验证'),
        'plan_price':('P2','逐标的检查盘前价位距前收盘、ATR及实际日内波动；验证候选区间覆盖，保留原风险预算'),
        'plan_direction':('P2','检查盘前单向判断是否遗漏反向场景；次日重新分析双向适用性，不直接解除方向限制'),
        'closed_pattern':('P2','比较闭合形态确认延迟与净价差损耗，提出独立候选规则并进行后续样本验证'),
        'reference_score':('P2','逐标的检验参照及其领先/滞后，分离实时相关与隔夜背景，不套用其他ETF权重'),
        'execution_cost':('P3','检查盘口、双边佣金、滑点及目标/止损盈亏比，保留不满足成本的拒绝记录'),
        'exit_policy':('P2','检查已有T仓的目标、止损、回补条件与形态退出延迟，单独验证退出改进，不套用新入场限制'),
        'portfolio_risk':('P2','核对组合净值、持仓报价和可用资金；合理风控拒绝不算错误信号'),
        'delivery_or_matching':('P1','核对通知返回码、冷却去重及窗口匹配；将判断触发与通知送达分开检查'),
        'missing_sampling':('P1','检查监控覆盖与采样缺口；不可补造历史信号'),
        'evidence_gap':('P1','补齐原始配置、状态、行情和通知证据，先解决不可复算问题')}
    improvements=[{'code':k,'priority':suggestions[k][0],'action':suggestions[k][1],'unmatched_turn_count':v,'status':'pending_validation','auto_apply':False} for k,v in causes.items() if k in suggestions]
    classifications=Counter(p['classification'] for p in points)
    for k,action in [('price_chart_mismatch','核对信号报价时间、分时K线归属和行情来源差异'),('rule_replay_mismatch','检查当时配置/状态和信号生成逻辑，复现后修复'),('early_vs_retrospective_turn','检查提前入场后的不利波动及原确认条件'),('late_vs_retrospective_turn','检查行情、通知及形态确认延迟，并用后续样本验证'),('additional_signal_same_turn','检查同一波段的重复提醒、通知去重与实际成交登记')]:
        if classifications[k]:improvements.append({'code':k,'priority':'P1' if 'mismatch' in k else 'P2','action':action,'signal_count':classifications[k],'status':'pending_validation','auto_apply':False})
    return {'policy':POLICY,'signal_source':'accepted_notification_ledger' if signals is not None else 'recorded_decision_events',
            'signals':points,'retrospective_turns':turns,'retrospective_swings':swings,'unmatched_turns':missed,
            'summary':{'signal_count':len(points),'signal_classifications':dict(classifications),'retrospective_turn_count':len(turns),'matched_turn_count':len(used_turns),
                       'unmatched_turn_count':len(missed),'blocker_counts':dict(causes),'replay_error_samples':len(replay_errors)},
            'improvements':improvements,'conclusion':'已逐点核对原始通知、当时规则与事后分时转折；转折匹配是几何诊断，不代表预测准确率或盈利胜率。' if points else '当日没有已发送的买卖信号；逐一解释分时转折附近为何没有信号，不把事后转折当作应当成交。'}
