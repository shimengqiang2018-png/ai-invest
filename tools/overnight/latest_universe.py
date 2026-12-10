"""Current listing membership for manual research; dated price facts stay dated.

No network requests, historical PIT claims, or permanent completeness flag changes.
The existing market-history updater owns the latest stock-basic discovery.
"""
from contextlib import contextmanager
from datetime import datetime
import os
from pathlib import Path
import re
import sqlite3
from zoneinfo import ZoneInfo

try:
    from ..stock_universe import is_current_mainboard
except ImportError:  # intraday_web.py launched directly
    from stock_universe import is_current_mainboard

CN = ZoneInfo('Asia/Shanghai')
SCOPE = re.compile(r'(?:sh\.60[0135]|sz\.00[0123])\d{3}')
NOTE = '股票名单及ST过滤采用最新股票基础信息；历史结果含当前信息偏差，不是严格时点回测。'


def root_path(root=None):
    """市场历史根目录；优先显式参数，其次环境变量，最后生产目录/仓库内目录。"""
    if root is not None:
        return Path(root)
    server = Path('/var/lib/ai-invest-market-history')
    return Path(os.getenv('AI_INVEST_MARKET_HISTORY_ROOT', str(server if server.is_dir() else 'data/market-history')))


def load(root=None, now=None):
    """读取「最新在市主板非 ST」股票清单。

    返回 ``(info, stocks)``：info 包含来源、更新时间、数量与偏差说明；stocks 为
    ``[{'code','name','ipo_date'}]``。任何读取/校验失败都返回 available=False
    并给出 reason，调用方必须据此停止扫描，绝不能退回全市场。
    """
    now = now or datetime.now(CN)
    result = {'mode': 'latest', 'source': 'BaoStock stock_basic / market-history manifest',
              'updated_at': None, 'stocks': 0, 'available': False, 'note': NOTE}
    try:
        uri = (root_path(root) / 'manifest.sqlite').resolve().as_uri() + '?mode=ro'
        with sqlite3.connect(uri, uri=True, timeout=10) as conn:
            conn.execute('BEGIN')  # Read rows and generation/source metadata from one snapshot.
            rows = list(conn.execute('SELECT code,name,type,status,ipo_date,out_date,updated_at FROM securities'))
            try:
                saved=conn.execute("SELECT value FROM meta WHERE key='stock_snapshot_at'").fetchone()
                snapshot_at=saved[0] if saved else None
                origin=conn.execute("SELECT value FROM meta WHERE key='stock_snapshot_source'").fetchone()
                if origin:result['source']=origin[0]+' stock metadata / market-history manifest'
            except sqlite3.Error:snapshot_at=None
        # Keep the last discovery date (a bulk import may span several seconds). Codes
        # retained only in older archive generations must not re-enter today's pool.
        stamp = snapshot_at or max((r[6] for r in rows if r[6]), default=None)
        if not stamp:
            raise ValueError('股票基础信息缺少更新时间')
        result['updated_at'] = stamp
        snapshot_date = datetime.fromisoformat(stamp).date().isoformat()
        stocks = []
        # 一次批量股票发现会写入完全相同的 updated_at；更早世代的代码不能混进今天的池子。
        asof = now.date().isoformat()
        for code, name, kind, state, ipo, out, updated in rows:
            same_snapshot = ((updated == snapshot_at) if snapshot_at
                             else str(updated or '')[:10] == snapshot_date)
            if not same_snapshot or not is_current_mainboard(code, name, kind, state, ipo, out, asof):
                continue
            stocks.append({'code': code, 'name': name, 'ipo_date': ipo})
        if not stocks:
            raise ValueError('最新在市主板非ST股票池为空')
        result.update(available=True, stocks=len(stocks), snapshot_date=snapshot_date)
        return result, sorted(stocks, key=lambda r: r['code'])
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        result['reason'] = '最新股票基础信息尚未就绪：' + str(exc)
        return result, []


@contextmanager
def research_view(conn, stocks, days):
    """Shadow eligibility/name in TEMP tables, retaining each day's price facts.

    Missing historic prices/industry/float shares remain NULL. In particular,
    current quotes are never copied into a historical date to unblock a scan.
    """
    if conn.execute("SELECT 1 FROM sqlite_temp_master WHERE name IN ('universe','sessions')").fetchone():
        raise ValueError('当前连接已存在临时股票池')
    try:
        # 复制两张核心表的空结构/现有日历，确保扫描代码仍按原 SQL 工作。
        conn.execute('CREATE TEMP TABLE universe AS SELECT * FROM main.universe WHERE 0')
        conn.execute('CREATE UNIQUE INDEX temp.latest_universe_key ON universe(day,code)')
        conn.execute('CREATE TEMP TABLE sessions AS SELECT * FROM main.sessions')
        # Work per date to keep memory bounded even for a multi-year replay.
        for day in sorted(set(days)):
            # 只借用当天的价格/涨跌停/流通股本，不用当天旧的资格与名称。
            prior = {r[1]: r for r in conn.execute('SELECT * FROM main.universe WHERE day=?', (day,))}
            rows = []
            for stock in stocks:
                code = stock['code'][3:]
                # Listing dates only prevent using bars before the security existed.
                if stock['ipo_date'] and stock['ipo_date'] > day:
                    continue
                original = prior.get(code)
                pricing = original[5:] if original else (None, None, None, None)
                # 列序：day, code, name, industry, eligible, prev_close, upper, lower, float_shares
                rows.append((day, code, stock['name'], original[3] if original else None, 1, *pricing))
            conn.executemany('INSERT INTO temp.universe VALUES (?,?,?,?,?,?,?,?,?)', rows)
            # 缺少该日的 session 时补一行，但只声明「股票池完整」，不伪造日线/分钟完整性。
            conn.execute('INSERT INTO temp.sessions SELECT ?,0,0,1 WHERE NOT EXISTS '
                         '(SELECT 1 FROM temp.sessions WHERE day=?)', (day, day))
            conn.execute('UPDATE temp.sessions SET universe_complete=1 WHERE day=?', (day,))
        yield
    finally:
        conn.execute('DROP TABLE IF EXISTS temp.universe')
        conn.execute('DROP TABLE IF EXISTS temp.sessions')
