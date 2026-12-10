"""Deterministic equal-weight core allocation, isolated from intraday T state.

Planning freezes prior-close targets or independent cash budgets. Monitoring
only recommends orders. Confirmed fills are facts recorded in the shared ledger.
"""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

from copy import deepcopy
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_FLOOR

from modules.etf_workspace import daily_plan_data as data
from modules.etf_workspace import intraday_t_monitor as monitor

VERSION = 'portfolio-equal20-weekly-v1'
SYMBOLS = ('sz159941', 'sh513290', 'sh512880', 'sh513310')
NAMES = {'sz159941': '纳指ETF', 'sh513290': '纳指生物', 'sh512880': '证券ETF', 'sh513310': '中韩半导体ETF'}
WEIGHT = Decimal('.2')
PURPOSE = 'portfolio_rebalance'


def number(value, positive=False):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('金额或价格须为有限数') from None
    if not result.is_finite() or result < 0 or (positive and result == 0):
        raise ValueError('金额须非负，价格须为有限正数')
    return result


def lot(value):
    if type(value) is not int or value < 0 or value % 100:
        raise ValueError('份额须为100的非负整数倍')
    return value


def floor_lot(value):
    return max(0, int((value/100).to_integral_value(rounding=ROUND_FLOOR))*100)


def holdings_of(account):
    result = {}
    for holding in account['holdings']:
        symbol = holding['symbol']
        if symbol in result:
            raise ValueError('持仓代码重复')
        lot(holding['quantity'])
        result[symbol] = holding
    return result


def nav_and_floor(account, prices):
    nav = number(account['cash'])+number(account.get('other_assets', 0))
    for symbol, holding in holdings_of(account).items():
        if holding['quantity']:
            nav += number(prices[symbol], positive=True)*holding['quantity']
    capital = number(account['initial_capital'], positive=True)
    loss = number(account['max_loss_fraction'])
    if not 0 < loss < 1:
        raise ValueError('最大亏损比例无效')
    floor = capital*(1-loss)
    return {'nav': str(nav), 'floor': str(floor), 'remaining_loss_budget': str(nav-floor)}


def week_first(day):
    return data.previous_session(day).isocalendar()[:2] != day.isocalendar()[:2]


def phase_for(day, previous_report):
    if week_first(day):
        return 'sell', []
    previous = data.previous_session(day)
    if week_first(previous):
        if (previous_report and previous_report.get('status') == 'complete'
                and previous_report.get('strategy_policy') == VERSION
                and previous_report.get('plan_date') == previous.isoformat()):
            return 'buy', []
        return 'hold', ['前一周首的同策略完整报告待确认，今日不补发买入']
    return 'hold', []


def validate_config(cfg):
    if cfg.get('portfolio_policy') == 'portfolio-us-reference-fixed60-v1':
        try:
            from modules.etf_workspace.us_reference_fixed60 import validate_config as validate_new
        except ModuleNotFoundError:
            from modules.etf_workspace.us_reference_fixed60 import validate_config as validate_new
        return validate_new(cfg)
    if cfg.get('portfolio_policy') != VERSION or cfg.get('rule_version') != VERSION:
        raise ValueError('核心组合策略版本无效')
    if cfg.get('symbol') not in SYMBOLS:
        raise ValueError('核心组合标的不在固定四ETF内')
    target = date.fromisoformat(cfg['plan_date'])
    allocation = cfg.get('allocation')
    if not isinstance(allocation, dict):
        raise ValueError('核心配置缺少allocation')
    phase, action = allocation.get('phase'), allocation.get('action')
    if phase not in ('sell', 'buy', 'hold') or action not in ('sell', 'buy', 'hold'):
        raise ValueError('核心配置阶段或方向无效')
    if action != 'hold' and action != phase:
        raise ValueError('核心配置阶段与方向不一致')
    if date.fromisoformat(allocation['price_cutoff']) != data.previous_session(target):
        raise ValueError('冻结价格必须来自上一交易日')
    if allocation['price_cutoff'] >= cfg['plan_date']:
        raise ValueError('价格截止日必须早于计划日')
    if type(allocation.get('account_revision')) is not int or allocation['account_revision'] < 0:
        raise ValueError('冻结账户版本无效')
    if number(allocation['target_weight']) not in (WEIGHT, Decimal('.1')):
        raise ValueError('核心组合权重必须为10%或20%')
    for key in ('planned_quantity', 'target_quantity'):
        lot(allocation[key])
    for key in ('base_quantity', 'trade_quantity', 'max_trade_quantity', 'planned_quantity'):
        lot(cfg[key])
    if cfg['planned_quantity'] != allocation['planned_quantity']:
        raise ValueError('计划份额与核心配置不一致')
    if cfg['trade_quantity'] != cfg['planned_quantity'] or cfg['max_trade_quantity'] != cfg['planned_quantity']:
        raise ValueError('核心展示份额须与冻结预计份额一致')
    if action == 'hold' and allocation['planned_quantity']:
        raise ValueError('持有方向的预计调仓份额须为零')
    if action == 'sell' and allocation['planned_quantity'] == 0:
        raise ValueError('卖出方向需要待卖份额')
    if phase != 'buy' and number(allocation['cash_budget']) != 0:
        raise ValueError('买入阶段之外不能冻结买入预算')
    number(allocation['cash_budget'])
    number(allocation['reference_close'], positive=True)
    if not isinstance(allocation.get('blocked_reasons'), list) or any(not isinstance(x, str) for x in allocation['blocked_reasons']):
        raise ValueError('阻止原因必须为字符串列表')
    if cfg.get('weights') != {} or cfg.get('reference_ids') != {} or cfg.get('primary_reference') != '':
        raise ValueError('核心组合使用本标的报价，参照配置须为空')
    if cfg.get('entry_enabled') is not False:
        raise ValueError('核心组合须关闭旧T入口')
    if number(cfg['commission_rate']) != Decimal('.00005') or number(cfg['minimum_commission']) != Decimal('.2'):
        raise ValueError('佣金配置与已确认费率不一致')
    for key in ('quote_max_age_seconds', 'poll_seconds', 'notification_cooldown_seconds'):
        number(cfg[key], positive=True)
    if not isinstance(cfg.get('name'), str) or not 1 <= len(cfg['name']) <= 40:
        raise ValueError('核心标的名称无效')
    return cfg


def build_records(account, inputs, template, target, analysis_id, previous_report=None, target_weights=None, buy_floor=None):
    weight = WEIGHT
    if target_weights is not None:
        if set(target_weights) != set(SYMBOLS):
            raise ValueError('目标权重须覆盖四只ETF')
        values = {number(value) for value in target_weights.values()}
        if values not in ({WEIGHT}, {Decimal('.1')}):
            raise ValueError('仅支持每只10%或每只20%的等权组合')
        weight = values.pop()
    target = date.fromisoformat(target) if isinstance(target, str) else target
    if not data.trading_day(target):
        raise ValueError('当日为非交易日')
    cutoff = data.previous_session(target).isoformat()
    holdings = holdings_of(account)
    required = set(SYMBOLS) | {s for s,p in holdings.items() if p['quantity']}
    prices = {}
    for symbol in required:
        document = inputs.get('daily', {}).get(symbol)
        if not document or not document.get('bars'):
            raise ValueError('缺少标的上一交易日日线 ' + symbol)
        for key in ('bars', 'verification_bars'):
            if key not in document:
                continue
            bars = document[key]
            if not bars or max(row['date'] for row in bars) != cutoff or any(row['date'] > cutoff for row in bars):
                raise ValueError('日线截止日不一致或包含未来数据 ' + symbol)
            if len({row['date'] for row in bars}) != len(bars):
                raise ValueError('日线日期重复 ' + symbol)
        last = max(document['bars'], key=lambda row: row['date'])
        prices[symbol] = number(last['close'], positive=True)
    risk = nav_and_floor(account, prices)
    nav = number(risk['nav'])
    buy_floor = max(number(risk['floor']), number(buy_floor or 0))
    phase, phase_reasons = phase_for(target, previous_report)
    cash = number(account['cash'])
    targets = {s: floor_lot(nav*weight/prices[s]) for s in SYMBOLS}
    deficits = {s: max(Decimal(0), nav*weight-holdings.get(s, {}).get('quantity', 0)*prices[s]) for s in SYMBOLS}
    total = sum(deficits.values(), Decimal(0))
    scale = min(Decimal(1), cash/total) if total else Decimal(0)
    budgets = {s: deficits[s]*scale for s in SYMBOLS}
    # Protect against finite-context proportional-allocation rounding.
    if sum(budgets.values(), Decimal(0)) > cash:
        last_symbol = SYMBOLS[-1]
        budgets[last_symbol] -= sum(budgets.values(), Decimal(0))-cash
    records = []
    obsolete = {'buy_zone', 'sell_zone', 'sell_floor', 'take_profit', 'stop_loss', 'reverse_stop',
                'breakout', 'gap_limit', 'score_threshold', 'exit_policy', 'execution_quality_gate'}
    prefixes = ('entry_', 'wyckoff', 'weekly_', 'reference_', 'background_', 'signal_engine_',
                'allowed_entry', 'plan_methodology', 'premium_', 'intraday_replan')
    for symbol in SYMBOLS:
        holding = holdings.get(symbol, {})
        quantity = holding.get('quantity', 0)
        reasons = list(phase_reasons)
        budget = budgets[symbol] if phase == 'buy' else Decimal(0)
        planned = max(0, quantity-targets[symbol]) if phase == 'sell' else floor_lot(budget/prices[symbol]) if phase == 'buy' else 0
        if phase == 'buy' and nav <= buy_floor:
            reasons.append('账户权益达到初始本金亏损底线，禁止新增买入')
        action = phase if phase != 'hold' and not reasons and (planned or budget > 0) else 'hold'
        if action == 'hold':
            planned = 0
        allocation = {'phase': phase, 'action': action, 'planned_quantity': planned,
                      'cash_budget': str(budget), 'target_quantity': targets[symbol],
                      'reference_close': str(prices[symbol]), 'price_cutoff': cutoff, 'buy_floor': str(buy_floor),
                      'account_revision': account.get('revision', 0), 'target_weight': str(weight),
                      'target_notional': str(nav*weight), 'baseline_quantity': quantity,
                      'baseline_notional': str(prices[symbol]*quantity),
                      'blocked_reasons': reasons, 'portfolio_risk': risk,
                      'sell_session': data.previous_session(target).isoformat() if phase == 'buy' else target.isoformat() if phase == 'sell' else None}
        cfg = deepcopy(template)
        for key in list(cfg):
            if key in obsolete or key.startswith(prefixes):
                cfg.pop(key)
        cfg.update(portfolio_policy=VERSION, rule_version=VERSION, plan_date=target.isoformat(),
                   symbol=symbol, name=holding.get('name', NAMES[symbol]), base_quantity=quantity,
                   trade_quantity=planned, max_trade_quantity=planned, planned_quantity=planned,
                   weights={}, reference_ids={}, primary_reference='', entry_enabled=False,
                   allocation=allocation, auto_generated=True, analysis_id=str(analysis_id),
                   commission_rate=.00005, minimum_commission=.2)
        cfg.setdefault('quote_max_age_seconds', 120)
        cfg.setdefault('poll_seconds', 30)
        cfg['rebalance_reminder_once'] = weight == Decimal('.1')
        cfg.setdefault('notification_cooldown_seconds', 900)
        validate_config(cfg)
        daily = inputs['daily'][symbol]
        history = sorted(daily['bars'], key=lambda row: row['date'])
        weekly = {}
        for row in history:
            weekly[date.fromisoformat(row['date']).isocalendar()[:2]] = row
        prior_weeks = [row for week,row in weekly.items() if week < target.isocalendar()[:2]]
        news = inputs.get('news', {}).get(symbol, {}).get('items', [])
        rationale = f'固定每ETF{weight:.0%}目标；阶段{phase}，前收盘{prices[symbol]}，目标{targets[symbol]}份，预计{planned}份；实时数量按独立预算和真实成交重算'
        research = {'strategy_policy': VERSION, 'rationale': rationale, 'enabled': action != 'hold',
                    'disabled_reasons': reasons, 'allocation': deepcopy(allocation),
                    'daily_summary': {'cutoff': cutoff, 'close': str(prices[symbol]), 'bars': len(history)},
                    'weekly_summary': {'completed_week_count': len(prior_weeks),
                                       'last_completed_week_close': str(prior_weeks[-1]['close']) if prior_weeks else None,
                                       'direction_role': '固定权重再平衡，周线与消息用于说明，不修改份额'},
                    'news_summary': [{'id': item.get('id'), 'title': item.get('title', '')} for item in news],
                    'source_errors': inputs.get('errors', {}), 'portfolio_risk': risk,
                    'technical': rationale, 'news': '；'.join(item.get('title', '') for item in news) or '本次没有取得标的新闻摘要',
                    'fundamental': '固定四ETF等权核心组合，研究结果为价格口径，现金与持仓以确认账本为准',
                    'risks': ['未来收益与最大回撤存在不确定性', '日线开盘研究成交需以实时盘口和实际成交核验']}
        records.append({'config': cfg, 'analysis': research})
    return records


def matching_fills(state, cfg):
    return [row for row in state.get('history', []) if row.get('purpose') == PURPOSE
            and row.get('rule_version') == cfg['portfolio_policy'] and row.get('symbol', cfg['symbol']) == cfg['symbol']
            and row.get('at', '')[:10] == cfg['plan_date']
            and row.get('analysis_id') in (None, cfg.get('analysis_id'))]


def remaining_allocation(cfg, state):
    allocation = deepcopy(cfg['allocation'])
    action = allocation['action']
    fills = matching_fills(state, cfg)
    completed = sum(row['quantity'] for row in fills if row.get('action') == action)
    spent = sum((number(row['price'])*row['quantity']+number(row.get('fee', 0))
                 for row in fills if row.get('action') == 'buy'), Decimal(0))
    allocation.update(completed_quantity=completed, spent_cash=str(spent),
                      remaining_cash_budget=str(max(Decimal(0), number(allocation['cash_budget'])-spent)),
                      forecast_remaining_quantity=max(0, allocation['planned_quantity']-completed),
                      remaining_quantity=max(0, allocation['planned_quantity']-completed))
    return allocation


def quote_price(feed, now, cfg):
    if feed is None or not monitor.fresh_quote(feed, now, cfg):
        raise ValueError('标的报价缺失或过期')
    number(feed.delay_seconds)
    return number(feed.price, positive=True)


def quote_book(feed):
    bid = number(feed.bid, positive=True)
    ask = number(feed.ask, positive=True)
    if ask < bid:
        raise ValueError('买一卖一价格顺序无效')
    return bid, ask


def assess(cfg, state, account, quotes, now, analysis_ready=True, open_t=False, sellable=None,
           opening_halts=None):
    validate_config(cfg)
    allocation = remaining_allocation(cfg, state)
    allocation['remaining_quantity'] = 0
    report = {'status': 'portfolio_hold', 'events': [], 'reasons': [], 'allocation': allocation,
              'portfolio_risk': {}, 'rule_version': cfg['portfolio_policy'], 'score': None}
    opening_halts = opening_halts or {}
    prices, missing, indicative = {}, [], {}
    for symbol,holding in holdings_of(account).items():
        if not holding['quantity']:continue
        feed = quotes.get(symbol)
        halt = opening_halts.get(symbol)
        try:
            price = quote_price(feed,now,cfg)
            if halt:
                price = number(feed.previous, positive=True)
        except (ValueError,AttributeError,TypeError):
            missing.append(symbol)
            continue
        prices[symbol] = price
        if halt:
            indicative[symbol] = {'basis':'previous_close', 'price':str(price),
                                  'source':feed.source, 'quote_at':feed.quote_at.isoformat(),
                                  'resume_at':halt['verified_session_start'],
                                  'notice_url':halt['verified_session_source']}
        else:
            try:
                quote_book(feed)
            except (ValueError,AttributeError,TypeError):
                indicative[symbol] = {'basis':'last_price_without_valid_book', 'price':str(price),
                                      'source':feed.source, 'quote_at':feed.quote_at.isoformat()}
    if missing:
        report['portfolio_risk']={'status':'unavailable','missing_symbols':missing,'indicative_marks':indicative}
    else:
        report['portfolio_risk']={'status':'indicative' if indicative else 'ready',
                                  'indicative_marks':indicative,**nav_and_floor(account,prices)}
        if monitor.market_open(now) and number(report['portfolio_risk']['nav'])<=number(report['portfolio_risk']['floor']):
            label = '估算账户权益' if indicative else '账户权益'
            report['events'].append(monitor.event('PORTFOLIO_RISK_REVIEW',f'{label}触及亏损底线，核对账户与持仓风险',0))
    reasons = report['reasons']
    if now.date().isoformat() != cfg['plan_date']:
        reasons.append('计划已经过期或尚未生效')
    if not analysis_ready:
        reasons.append('当日完整组合分析待确认')
    if open_t or state.get('position'):
        reasons.append('旧T仓待完成或核对')
    if account.get('revision', 0) != allocation['account_revision']:
        reasons.append('账户确认版本已变化，须重新生成组合计划')
    if not data.trading_day(now.date()) or not monitor.market_open(now):
        report['status'] = 'closed'
        return report
    reasons.extend(allocation['blocked_reasons'])
    if cfg['portfolio_policy'] == VERSION and allocation['phase'] == 'sell' and not week_first(now.date()):
        reasons.append('当前日期不属于周首卖出阶段')
    if cfg['portfolio_policy'] == VERSION and allocation['phase'] == 'buy' and (week_first(now.date()) or not week_first(data.previous_session(now.date()))):
        reasons.append('当前日期不属于周首次交易日后的买入阶段')
    action = allocation['action']
    if action == 'buy' and account.get('pending_reconciliation_count', 0):
        reasons.append('存在待核对的真实成交，暂停新增核心买入')
    if cfg['portfolio_policy'] == 'portfolio-us-reference-fixed60-v1':
        confirmed = account.get('confirmed_at', '')[:10]
        if confirmed < allocation.get('account_confirmation_not_before',allocation['price_cutoff']):
            reasons.append('账户持仓及现金尚未按最新交易日确认，暂停新买卖建议')
        if action == 'buy':
            held = holdings_of(account)
            if any(held.get(s, {}).get('quantity', 0) > q for s,q in allocation.get('required_sales', {}).items()):
                reasons.append('先登记待减仓标的的真实卖出成交，再执行买入')
    if reasons:
        report['status'] = 'portfolio_blocked'
        return report
    if cfg['symbol'] in opening_halts:
        start = opening_halts[cfg['symbol']]['verified_session_start']
        report.update(status='portfolio_blocked',reasons=[f'公告确认开盘停牌，等待 {start} 复牌及有效盘口'])
        return report
    feed = quotes.get(cfg['symbol'])
    try:
        price = quote_price(feed, now, cfg)
        bid, ask = quote_book(feed)
    except (ValueError, AttributeError, TypeError):
        report.update(status='portfolio_blocked', reasons=['标的实时价格或买一卖一缺失、无效、过期'])
        return report
    report.update(price=float(price), quote_at=feed.quote_at.isoformat())
    holdings = holdings_of(account)
    if action == 'hold':
        if missing:
            report.update(status='portfolio_blocked',reasons=['持仓实时价格不完整，账户净值待确认'])
            return report
        risk=report['portfolio_risk']
        if number(risk['nav'])<=number(risk['floor']):
            report.update(status='portfolio_blocked',reasons=[report['events'][0]['message']])
        elif indicative:
            report['reasons']=['持有阶段，部分持仓按参考价估值，组合实时权益待确认']
        else:report['reasons']=['持有阶段，实时账户权益与亏损底线已核验']
        return report
    limit = ask if action == 'buy' else bid
    current_quantity = holdings.get(cfg['symbol'], {}).get('quantity', 0)
    if action == 'sell':
        raw = current_quantity if sellable is None else sellable.get(cfg['symbol'], 0)
        if raw is None:
            # Confirmed today without available_quantity: unknown, not zero.
            # Keep the protective pause and surface the missing-data reason.
            allocation.update(remaining_quantity=0, sellable_quantity=None, sellable_status='missing')
            report.update(status='portfolio_blocked',
                          reasons=['当日可卖份额数据缺失（账户已当日确认但未登记available_quantity）。待确认。保护性暂停卖出'])
            return report
        available = lot(raw)
        allocation.update(sellable_quantity=available,
                          sellable_status='zero' if available == 0 else 'available')
        quantity = min(allocation['forecast_remaining_quantity'], current_quantity, available)
        quantity = floor_lot(number(quantity))
    else:
        if missing or indicative:
            report.update(status='portfolio_blocked', reasons=['持仓实时价格或盘口不完整，无法核验账户净值与买入底线'])
            return report
        risk = report['portfolio_risk']
        buy_floor = max(number(risk['floor']), number(allocation.get('buy_floor', 0)))
        if number(risk['nav']) <= buy_floor:
            report.update(status='portfolio_blocked', reasons=['账户权益达到初始本金亏损底线，禁止新增买入'])
            return report
        budget = min(number(allocation['remaining_cash_budget']), number(account['cash']))
        quantity = floor_lot(budget/limit)
        if cfg['portfolio_policy'] == 'portfolio-us-reference-fixed60-v1':
            quantity = min(quantity, allocation['forecast_remaining_quantity'])
        while quantity >= 100:
            fee = monitor.commission(limit, quantity, cfg)
            cost = limit*quantity+fee
            marked_cost = max(Decimal(0), limit-price)*quantity+fee
            if cost <= budget and number(risk['nav'])-marked_cost >= buy_floor:
                break
            quantity -= 100
    allocation['remaining_quantity'] = quantity
    if not quantity:
        if allocation['forecast_remaining_quantity'] == 0:
            report.update(status='portfolio_completed', reasons=['已完成本计划冻结数量的调仓'])
        elif action == 'sell' and allocation.get('sellable_status') == 'zero':
            report.update(status='portfolio_hold',
                          reasons=['当日可卖份额为0（T+1限制或已全部卖出），计划剩余尚未完成。不按已完成处理'])
        else:
            report.update(status='portfolio_hold', reasons=['剩余预算不足一手或可卖份额不足，计划尚未完成'])
        return report
    report['status'] = 'portfolio_ready'
    weight = number(allocation['target_weight'])
    message = f'{cfg.get("strategy_name", "核心仓周度调仓")}，目标{weight:.0%}，本次{action}建议{quantity}份，限价{limit}；根据真实成交更新剩余预算与份额'
    report['events'].append(monitor.event('PORTFOLIO_BUY' if action == 'buy' else 'PORTFOLIO_SELL', message, quantity,
                                      action=action, price_limit=str(limit), purpose=PURPOSE,
                                      rule_version=cfg['portfolio_policy'], portfolio_policy=cfg['portfolio_policy'],
                                      analysis_id=cfg.get('analysis_id'), account_revision=allocation['account_revision']))
    report['reasons'] = [message]
    return report


def record_fill(state, action, quantity, price, cfg, now, account):
    validate_config(cfg)
    if action not in ('buy', 'sell') or lot(quantity) == 0:
        raise ValueError('真实成交方向与份额无效')
    price = number(price, positive=True)
    fee = monitor.commission(price, quantity, cfg)
    remaining = remaining_allocation(cfg, state)
    violations = []
    if action != cfg['allocation']['action']:
        violations.append('actual_action_differs_from_suggested_action')
    if action == 'sell' and quantity > remaining['forecast_remaining_quantity']:
        violations.append('actual_sell_exceeds_frozen_suggestion')
    if action == 'buy' and price*quantity+fee > number(remaining['remaining_cash_budget']):
        violations.append('actual_buy_exceeds_frozen_cash_budget')
    expired = now.date().isoformat() != cfg['plan_date']
    if expired:
        violations.append('fill_registered_outside_plan_date')
    if account.get('revision', 0) != cfg['allocation']['account_revision']:
        violations.append('account_revision_changed')
    if state.get('position'):
        violations.append('old_T_position_pending_reconciliation')
    record = {'action': action, 'quantity': quantity, 'price': str(price), 'fee': str(fee),
              'purpose': PURPOSE, 'symbol': cfg['symbol'], 'name': cfg['name'],
              'rule_version': cfg['portfolio_policy'], 'portfolio_policy': cfg['portfolio_policy'], 'analysis_id': cfg.get('analysis_id'),
              'plan_date': cfg['plan_date'], 'account_revision': account.get('revision', 0),
              'policy_violations': violations, 'pending_reconciliation': bool(violations),
              'meaning': '核心组合真实买卖成交事实，非T回转收益'}
    return monitor.remember_manual(state, record, now)
