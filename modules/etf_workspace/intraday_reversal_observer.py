"""Record closed 5-minute reversal setups without creating trading events."""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from dataclasses import replace
import math

from modules.etf_workspace import daily_plan_data
from modules.etf_workspace import entry_setup
from modules.etf_workspace import intraday_t_monitor as monitor


VERSION = 'wm-reversal-observation-v1'
SYMBOL = 'sh513310'
WEIGHTS = {'chinext': 60, 'hynix': 20, 'samsung': 20}


def preopen(target, daily, zone_candidates):
    cutoff = daily_plan_data.previous_session(target).isoformat()
    rows = sorted((row for row in daily['bars'] if row['date'] <= cutoff), key=lambda row: row['date'])
    if len(rows) < 15 or rows[-1]['date'] != cutoff:
        return None
    zones = zone_candidates(daily_plan_data.indicators(rows))
    if not zones:
        return None
    zone = zones[0]
    return {'version': VERSION, 'date': str(target), 'cutoff': cutoff,
            'buy_zone': zone['buy_zone'], 'sell_zone': zone['sell_zone'],
            'sell_floor': zone['sell_floor'], 'zone_method': zone['label']}


def enabled(cfg):
    return (cfg['symbol'] == SYMBOL and cfg.get('portfolio_policy')
            and (cfg.get('reversal_observer') or {}).get('version') == VERSION
            and cfg['reversal_observer'].get('date') == cfg['plan_date'])


def reference_bindings(cfg):
    return {role: monitor.REFERENCE_CATALOG[role] for role in WEIGHTS} if enabled(cfg) else {}


def assess(cfg, feeds, now):
    result = {'version': VERSION, 'status': 'waiting_data', 'actionable': False, 'candidates': []}
    if not enabled(cfg) or cfg['plan_date'] != now.date().isoformat() or not monitor.market_open(now):
        result['status'] = 'inactive'
        return result
    etf = feeds.get('etf')
    if (etf is None or not math.isfinite(etf.price) or etf.price <= 0
            or etf.delay_seconds < 0 or etf.quote_at > now or not monitor.fresh_quote(etf, now, cfg)):
        return result
    bars = monitor.completed_today(etf.bars, now)
    if len(bars) < 4 or (now - bars[-1].end).total_seconds() > cfg['bar_max_age_seconds']:
        return result
    end = bars[-1].end
    if end.hour < 12 <= now.hour:
        return result
    result['status'] = 'observing'
    # Closure is sufficient to preserve the setup. Reference and price checks are recorded
    # separately so data outages and rejected confirmations remain distinguishable in research.
    params = {**cfg, **cfg['reversal_observer'], 'weights': WEIGHTS,
              'reference_ids': monitor.DEFAULT_REFERENCE_IDS}
    setups = [entry_setup.evaluate(bars, params, etf.price, side) for side in ('long', 'short')]
    setups = [setup for setup in setups if setup.get('pattern_confirmed')]
    if not setups:
        return result
    clean, health, common_end = monitor.aligned_feeds({**feeds, 'etf': replace(etf, bars=bars)}, now, params)
    directions = {}
    synchronized = common_end == end and all(monitor.reference_ready(item) for item in health.values())
    if synchronized:
        directions = {role: monitor.direction(clean[role], now, params, lunch=role == 'chinext')
                      for role in WEIGHTS}
    score = sum(WEIGHTS[role]*value for role, value in directions.items()) if directions else None
    primary = clean['chinext'] if synchronized else None
    for setup in setups:
        side = setup['side']
        is_buy = side == 'long'
        quote = etf.ask if is_buy else etf.bid
        quote_valid = quote is not None and math.isfinite(quote) and quote > 0
        primary_ok = (primary.price >= min(bar.low for bar in primary.bars[-3:]) if is_buy
                      else primary.price <= max(bar.high for bar in primary.bars[-3:])) if primary else None
        gates = {
            'entry_window': '09:45' <= now.strftime('%H:%M') < '14:20',
            'zone_and_confirmation_price': setup['price_accepted'],
            'sell_floor': is_buy or etf.price >= params['sell_floor'],
            'reference_score': score is not None and (score >= 60 if is_buy else score <= -60),
            'primary_reference': primary_ok,
        }
        result['candidates'].append({**setup, 'kind': 'BUY_T' if is_buy else 'SELL_T',
                                     'observed_at': now.isoformat(), 'quote_at': etf.quote_at.isoformat(),
                                     'price': etf.price, 'bid': etf.bid, 'ask': etf.ask,
                                     'zone': params['buy_zone'] if is_buy else params['sell_zone'],
                                     'price_cutoff': params['cutoff'],
                                     'execution_reference_price': quote if quote_valid else None,
                                     'confirmation_close': bars[-1].close, 'score': score,
                                     'reference_directions': directions, 'reference_health': health,
                                     'gates': gates, 'matched': all(gates.values()), 'actionable': False})
    result['status'] = 'matched' if any(row['matched'] for row in result['candidates']) else 'candidate'
    return result


def attach(runtime, cfg, report, feeds, now):
    if not enabled(cfg) or cfg['plan_date'] != now.date().isoformat():
        return {}
    result = assess(cfg, feeds, now)
    path = runtime/'intraday-reversal'/f'{now.date()}.json'
    ledger = monitor.storage.read_document(path, {'version': VERSION, 'symbol': SYMBOL, 'date': str(now.date()),
                                                  'candidates': {}})
    changed = False
    for row in result['candidates']:
        record = ledger['candidates'].get(row['id'])
        if record is None:
            record = {'first_observation': row}
            ledger['candidates'][row['id']] = record
            changed = True
        if row['matched'] and 'first_match' not in record:
            record['first_match'] = row
            changed = True
    report['intraday_reversal'] = result
    if changed:
        ledger['observation_plan'] = cfg['reversal_observer']
        return {path: ledger}
    return {}
