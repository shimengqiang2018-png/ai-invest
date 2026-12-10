"""Explicit price validity basis for original and causally rebuilt plans."""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[2]), str(_Path(__file__).resolve().parents[2] / "tools")]

from datetime import datetime
from decimal import Decimal

VERSION='intraday-gap-replan-v1'

def validate(cfg):
    basis=cfg.get('intraday_replan')
    if basis is None:return
    if not isinstance(basis,dict) or basis.get('version')!=VERSION or basis.get('sources_verified') is not True:
        raise ValueError('日内重规划必须有双源验证证据')
    if not basis.get('id') or not basis.get('evidence_sha256') or basis.get('basis_kind')!='verified_closed_bar_close':raise ValueError('日内价格基准档案无效')
    value=Decimal(str(basis['basis_price']))
    if not value.is_finite() or value<=0:raise ValueError('日内基准价格无效')
    cutoff=datetime.fromisoformat(basis['cutoff']);published=datetime.fromisoformat(basis['published_at'])
    if not cutoff.tzinfo or not published.tzinfo or cutoff>published or cutoff.date().isoformat()!=cfg['plan_date'] or published.date()!=cutoff.date():raise ValueError('日内重规划时间证据无效')
    if (published-cutoff).total_seconds()>cfg['bar_max_age_seconds']:raise ValueError('日内重规划基准在发布前已过期')
    if cfg.get('policy_effective_at')!=basis['published_at'] or cfg.get('signal_engine_policy')!='common-closed-v1':raise ValueError('日内重规划需明确生效时刻及共同闭合线策略')

def evaluate(feed,cfg,now,common_end=None):
    limit=Decimal(str(cfg['gap_limit']))
    if not feed or not feed.open or not feed.previous:
        return {'passed':False,'status':'gap_invalidated','basis':'opening','reason':'开盘价或前收盘价缺失，旧静态价位不可用；等待完整数据，不能自动豁免'}
    daily=Decimal(str(feed.open))/Decimal(str(feed.previous))-1
    basis=cfg.get('intraday_replan')
    if not basis:
        ok=abs(daily)<=limit
        return {'passed':ok,'status':'ready' if ok else 'gap_invalidated','basis':'opening',
                'opening':feed.open,'previous':feed.previous,'opening_gap_fraction':str(daily),'limit':str(limit),
                'reason':'原开盘价格基准有效' if ok else f"开盘{feed.open}／前收{feed.previous}，跳空{daily*100:.2f}%超过{limit*100:.2f}%；旧计划失效，进入自动重规划等待"}
    published=datetime.fromisoformat(basis['published_at'])
    anchor=Decimal(str(basis['basis_price']));drift=Decimal(str(feed.price))/anchor-1
    result={'basis':'intraday_closed_bar','basis_price':str(anchor),'cutoff':basis['cutoff'],'published_at':basis['published_at'],
            'opening_gap_fraction':str(daily),'price_drift_fraction':str(drift),'limit':str(limit),'replan_id':basis['id']}
    if now<published or common_end is None or common_end<=published:
        return {**result,'passed':False,'status':'replan_waiting_confirmation','reason':'新计划已发布，等待生效后第一根共同闭合5分钟线；不补发发布前的形态信号'}
    ok=now.date().isoformat()==cfg['plan_date'] and abs(drift)<=limit
    return {**result,'passed':ok,'status':'ready' if ok else 'gap_invalidated',
            'reason':'日内重规划基准与发布后闭合线有效' if ok else f"最新价格相对已验证日内基准偏离{drift*100:.2f}%，超过{limit*100:.2f}%；新版本也停止新增入场，不循环追价重建"}
