"""Shared idempotent fill registration for the web dashboard and the CLI.

The operation is a single locked read-modify-write of the plan state:

* the fill fact (or pending candidate state change) and the idempotency record
  are saved atomically by ``monitor.save_state`` (DB transaction when a
  repository is configured);
* the append-only audit copy is best effort: once the state is committed a
  failed audit write must never be reported as a failed registration, or the
  caller would retry and duplicate the fill;
* a repeated request id with identical canonical parameters returns the
  already-saved record; different parameters are rejected;
* without a request id the operation keeps the legacy non-idempotent behaviour
  (callers are told to supply ``--request-id`` when retry safety is required).
  Identical price/quantity facts are deliberately never auto-deduplicated.

No network threads, HTTP or broker access live here.
"""

# Allow the documented direct-script CLI as well as python -m.
if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path
    _module_repository = _Path(__file__).resolve().parents[2]
    _sys.path[:0] = [str(_module_repository), str(_module_repository / "tools")]

import json
from contextlib import nullcontext
from datetime import datetime
import sys

from modules.etf_workspace import intraday_t_monitor as monitor
from modules.etf_workspace.trading_account import account_view


def request_id_of(payload):
    """Validate an optional idempotency key; ``None`` means legacy mode."""
    value = payload.get('request_id')
    if value is None:
        return None
    if not isinstance(value, str) or not 16 <= len(value) <= 80:
        raise ValueError('缺少有效操作编号（需16—80字符）')
    return value


def canonical_payload(payload):
    """Canonical facts compared when the same request id is retried.

    ``plan_id`` is intentionally excluded: idempotency records are stored per
    plan state, and existing web records already used this exact shape.
    """
    values = {key: payload.get(key) for key in ('action', 'quantity', 'price')}
    if payload.get('purpose') is not None:
        values['purpose'] = payload['purpose']
    return json.dumps(values, sort_keys=True)


def saved_result(state, payload):
    """Return the already-saved result for a request id, if any.

    Raises when the same id was used with different canonical facts.
    """
    request_id = request_id_of(payload)
    if request_id is None:
        return None
    canonical = canonical_payload(payload)
    prior_fill = next((row for row in state.get('history', []) if row.get('request_id') == request_id), None)
    if prior_fill:
        if prior_fill.get('request_payload') != canonical:
            raise ValueError('操作编号已用于不同成交')
        return prior_fill
    prior = state.get('web_requests', {}).get(request_id)
    if prior:
        if prior['payload'] != canonical:
            raise ValueError('操作编号已用于不同成交，请勿重复提交')
        return prior['result']
    return None


def warn_audit_failure(exc):
    """The fact is committed; tell the operator without faking a failed write."""
    print(f"成交已保存，但审计副本写入失败（{type(exc).__name__}）。请检查审计日志存储。", file=sys.stderr)


def register(state, cfg, payload, now, core_account=None):
    """Apply one fill fact to in-memory state, idempotently when keyed.

    The caller owns the lock and the atomic save. ``core_account`` is required
    for core portfolio plans because their fills are projected through the
    confirmed account snapshot.
    """
    prior = saved_result(state, payload)
    if prior is not None:
        return prior
    request_id = request_id_of(payload)
    canonical = canonical_payload(payload) if request_id is not None else None
    action = payload.get('action')
    if action == 'keep_reduction':
        result = monitor.keep_reduction(state, now)
    elif action in {'buy', 'sell'}:
        quantity = payload.get('quantity')
        if type(quantity) is not int:
            raise ValueError('份额必须是整数')
        core = bool(cfg.get('portfolio_policy') and not state.get('position'))
        if core:
            if core_account is None:
                raise ValueError('核心组合成交须通过账户登记入口保存')
            try:
                from modules.etf_workspace import portfolio_signal_policy as portfolio
            except ModuleNotFoundError:
                import modules.etf_workspace.portfolio_signal_policy as portfolio
            result = portfolio.record_fill(state, action, quantity, payload.get('price'), cfg, now, core_account)
        else:
            result = monitor.record_fill(state, action, quantity, payload.get('price'), cfg, now)
    else:
        raise ValueError('不支持的操作')
    if request_id is not None:
        result.update(request_id=request_id, request_payload=canonical)
        requests = state.setdefault('web_requests', {})
        requests[request_id] = {'payload': canonical, 'result': result}
        while len(requests) > 500:
            requests.pop(next(iter(requests)))
    return result


def apply_fill(store, payload, now=None):
    """Register one confirmed fill fact or reduction, idempotently when keyed."""
    request_id = request_id_of(payload)
    action = payload.get('action')
    selected = store.get(payload.get('plan_id'))
    runtime = store.context(selected)
    now = now or datetime.now(monitor.CN)
    with monitor.locked(store.runtime), (monitor.locked(runtime) if runtime != store.runtime else nullcontext()):
        selected = next(p for p in store._read()['plans'] if p['id'] == selected['id'])
        cfg = selected['config']
        state = monitor.load_state(runtime)
        prior = saved_result(state, payload)
        if prior is not None:
            return prior
        if payload.get('plan_revision') is not None and payload['plan_revision'] != selected['revision']:
            raise ValueError('计划已更新，请刷新并重新核对成交登记')
        if action in {'buy', 'sell'} and not state.get('position') and selected['status'] != 'published':
            raise ValueError('草稿或归档计划不能登记新的T仓，请先发布计划')
        core_account = account_view(store, store._read()) if cfg.get('portfolio_policy') and not state.get('position') else None
        result = register(state, cfg, payload, now, core_account)
        # Fact and idempotency result are committed atomically; JSONL is an audit copy only.
        monitor.save_state(runtime, state)
        try:
            monitor.log_record(runtime, {'at': now.isoformat(), 'manual': result,
                                         'source': 'cli' if payload.get('_source') == 'cli' else 'web',
                                         'request_id': request_id, 'plan_id': selected['id']})
        except OSError as exc:
            warn_audit_failure(exc)  # State already committed; never report a false failure.
        return result
