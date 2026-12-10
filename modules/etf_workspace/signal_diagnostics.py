"""Summarize decisions actually observed at the time; never create trade signals."""

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[:0] = [str(_Path(__file__).resolve().parents[2]), str(_Path(__file__).resolve().parents[2] / "tools")]

from collections import Counter


def gate_summary(rows):
    prices=[r['report']['price'] for r in rows if r['report'].get('price') is not None]
    checks=Counter();failures=Counter();directions=Counter();candidates=0
    for row in rows:
        report=row['report']
        directions['/'.join(row['config'].get('allowed_entry_sides',['long','short']))]+=1
        for key,value in report.get('checks',{}).items():
            if value is True:checks[key]+=1
        for item in report.get('reference_health',{}).values():
            if item['code']!='ready':failures[item['name']+'：'+item['reason']]+=1
        candidates+=len(report.get('blocked_candidates',[]))
    return {'observed_price_range':[min(prices),max(prices)] if prices else None,
            'condition_pass_counts':dict(checks),'allowed_side_sample_counts':dict(directions),
            'reference_failure_counts':dict(failures),'blocked_candidate_samples':candidates,
            'note':'计数为轮询采样次数，同一形态可能出现多次；不是独立交易机会数。没有真实入场信号不计算策略胜率；历史记录不补造信号。'}
