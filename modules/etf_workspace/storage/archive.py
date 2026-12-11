"""SQLite 月度历史归档：停写维护窗口内的不可变月库与在线目录。

设计约束（详见 docs/sqlite-capacity-archive-plan.md 第二阶段）：
- 只搬运 evaluations/market_snapshots/event_journal/market_quotes 四张流水表；
  账户、账本、成交、持仓、状态文档、plans、signals 永不删除。
- 在线业务写入始终留在 trading.sqlite3 原有单事务；归档自身在 BEGIN IMMEDIATE
  下用 fetchmany 流式复制。整月主键/摘要集合放在 SQLite TEMP 磁盘表中，
  Python 内存按 batch_size 有界；不构造全月 hashmap，不 fetchall 整月。
- 报价按 evaluation_id 与 TEMP 索引表 JOIN 选取归属记录，不逐条重建集合。
- 月库是不可变版本文件 archives/YYYY-MM-<唯一标识>.sqlite3；主库 db_metadata
  的 history_archive:YYYY-MM 键保存 JSON 清单（month/path/sha256/counts/...）。
- 维护锁直接复用 .backup.maintenance_lock（同一文件、非阻塞、同线程可重入），
  与备份/清理真正互斥。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .repository import StorageError, encode, utcnow
from .schema import SCHEMA_VERSION, TABLES
# 统一维护锁协议：不另造实现，确保与备份/清理互斥（同线程重入由 backup 处理）。
from .backup import maintenance_lock, MaintenanceBusy  # noqa: F401 (re-export)

HISTORY_TABLES = ('evaluations', 'market_snapshots', 'event_journal', 'market_quotes')
ARCHIVE_DIR = 'archives'
CATALOG_PREFIX = 'history_archive:'
DEFAULT_RESERVE_BYTES = 1073741824
DEFAULT_BATCH_SIZE = 256
MAX_BATCH_SIZE = 900          # 远低于现代 SQLite 变量上限，DELETE IN 亦可安全展开
HASH_CACHE_LIMIT = 64         # 模块级有界缓存，绝无上限外的增长
SKIPPED_SAMPLE_CAP = 20       # 报告条目上限；另有 skipped_total 给出真实总数
CHUNK = 1024 * 1024
TEMP_CACHE_KIB = 4096         # temp_store=FILE 时的页面缓存上限 4 MiB
WAL_GROWTH_ALLOWANCE = 16 * 1024 * 1024  # 主库 WAL/临时摘要索引的空间余量
_HASH_CACHE = OrderedDict()
_HASH_LOCK = threading.Lock()

_MONTH_RE = re.compile(r'^\d{4}-\d{2}$')
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_FILENAME_RE = re.compile(r'^\d{4}-\d{2}-[0-9a-f]{8,}\.sqlite3$')
_SHA_RE = re.compile(r'^[0-9a-f]{64}$')

# 每张表四个磁盘 TEMP 表：在线候选 / 旧库内容 / 预期集合 / 实际集合。
CODE = {'evaluations': 'ev', 'market_snapshots': 'sn',
        'event_journal': 'ej', 'market_quotes': 'qt'}
PRIMARY_KEY = {t: TABLES[t][1][0][0] for t in HISTORY_TABLES}
DATE_FIELD = {'evaluations': 'trade_date', 'market_snapshots': 'collected_at',
              'event_journal': 'recorded_at', 'market_quotes': None}


# ---------------------------------------------------------------------------
# 参数与日期校验
# ---------------------------------------------------------------------------

def validate_reserve(value):
    """非负 int，明确拒绝 bool。"""
    if type(value) is bool or not isinstance(value, int) or value < 0:
        raise ValueError('reserve_bytes 必须是非负整数：%r' % (value,))
    return value


def validate_batch(value):
    """1..MAX_BATCH_SIZE 的 int，明确拒绝 bool。"""
    if type(value) is bool or not isinstance(value, int) or not 1 <= value <= MAX_BATCH_SIZE:
        raise ValueError('batch_size 必须是 1..%d 的整数：%r' % (MAX_BATCH_SIZE, value))
    return value


def parse_month(month):
    if not isinstance(month, str) or not _MONTH_RE.fullmatch(month):
        raise StorageError('归档月份必须是 YYYY-MM：' + repr(month))
    year, mon = int(month[:4]), int(month[5:])
    if not 1 <= mon <= 12:
        raise StorageError('归档月份非法：' + month)
    try:
        return date(year, mon, 1)
    except ValueError as exc:
        raise StorageError('归档月份非法：' + month) from exc


def parse_day(value):
    if not isinstance(value, str):
        return None
    prefix = value[:10]
    if not _DATE_RE.fullmatch(prefix):
        return None
    try:
        return date.fromisoformat(prefix)
    except ValueError:
        return None


def month_of(value):
    day = parse_day(value)
    return day.strftime('%Y-%m') if day else None


def _prev_month(month_date):
    return (month_date.replace(day=1) - timedelta(days=1)).replace(day=1)


def month_bounds(month):
    first = parse_month(month)
    nxt = (first.replace(day=1) + timedelta(days=32)).replace(day=1)
    return first.strftime('%Y-%m-%d'), nxt.strftime('%Y-%m-%d')


def shanghai_today(today=None):
    if today is None:
        return datetime.now(timezone(timedelta(hours=8))).date()
    if isinstance(today, datetime):
        return today.date()
    if isinstance(today, date):
        return today
    day = parse_day(today)
    if day is None:
        raise StorageError('today 必须是合法 ISO 日期：' + repr(today))
    return day


def retained_months(today=None, keep_months=2):
    if type(keep_months) is bool or not isinstance(keep_months, int) or keep_months < 1:
        raise StorageError('keep_months 必须是正整数')
    cur = shanghai_today(today)
    cursor = date(cur.year, cur.month, 1)
    months = []
    for _ in range(keep_months):
        months.append(cursor.strftime('%Y-%m'))
        cursor = _prev_month(cursor)
    return set(months)


def assert_archivable(month, today=None, keep_months=2):
    parse_month(month)
    retained = retained_months(today, keep_months)
    oldest = min(retained)
    if month >= oldest:
        raise StorageError('月份 %s 仍在保留期（在线保留 %s），拒绝归档' % (
            month, sorted(retained)))
    return shanghai_today(today)


# ---------------------------------------------------------------------------
# 清单、路径、哈希与只读月库
# ---------------------------------------------------------------------------

def read_catalog(cursor):
    rows = cursor.execute(
        "SELECT key,value FROM db_metadata WHERE substr(key,1,?)=?",
        (len(CATALOG_PREFIX), CATALOG_PREFIX)).fetchall()
    out = {}
    for key, value in rows:
        month = str(key)[len(CATALOG_PREFIX):]
        try:
            parse_month(month)
        except StorageError as exc:
            raise StorageError('归档清单月份键非法：' + key) from exc
        try:
            entry = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise StorageError('归档清单 JSON 损坏：' + key) from exc
        if not isinstance(entry, dict) or entry.get('month') != month:
            raise StorageError('归档清单月份不一致：' + key)
        path = entry.get('path')
        if not isinstance(path, str) or not path:
            raise StorageError('归档清单缺少 path：' + key)
        sha = entry.get('sha256')
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise StorageError('归档清单 sha256 非法：' + key)
        counts = entry.get('counts')
        if not isinstance(counts, dict) or any(
                not isinstance(counts.get(t), int) or counts[t] < 0 for t in HISTORY_TABLES):
            raise StorageError('归档清单 counts 非法：' + key)
        out[month] = entry
    return out


def archive_abs_path(repo, entry):
    rel = entry.get('path')
    if not isinstance(rel, str) or not rel or '\\' in rel or '\x00' in rel:
        raise StorageError('归档清单 path 非法：%r' % (rel,))
    rel_path = Path(rel)
    if rel_path.is_absolute() or any(p in ('', '.', '..') for p in rel_path.parts):
        raise StorageError('归档路径越界：' + rel)
    if len(rel_path.parts) != 2 or rel_path.parent != Path(ARCHIVE_DIR):
        raise StorageError('归档路径必须位于 archives/ 下一层：' + rel)
    if not _FILENAME_RE.fullmatch(rel_path.name) or not rel_path.name.startswith(
            entry['month'] + '-'):
        raise StorageError('归档文件名非法：' + rel)
    base = Path(repo.runtime)
    if not base.is_dir():
        raise StorageError('运行目录不存在：' + str(base))
    if (base / ARCHIVE_DIR).is_symlink():
        raise StorageError('archives/ 为符号链接，拒绝读取')
    cursor = base
    for part in rel_path.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise StorageError('归档路径包含符号链接：' + rel)
    if not cursor.is_file():
        raise StorageError('归档文件缺失：' + rel)
    for suffix in ('-wal', '-shm', '-journal'):
        if os.path.lexists(str(cursor) + suffix):
            raise StorageError('归档存在 SQLite 附属文件，拒绝视为不可变：' + rel)
    return cursor.resolve()


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b''):
            digest.update(chunk)
    return digest.hexdigest()


def verify_hash(repo, entry, abs_path, refresh=False):
    """模块级有界线程安全缓存；key 含真实路径/设备/inode/大小/时间/预期 sha。

    storage.database_for 每次可能新建 repo，缓存不能再挂在实例上，否则页面读历史
    会对同一不可变月库反复全量哈希。refresh=True 强制重算（深度校验）。
    """
    st = abs_path.stat()
    key = (str(abs_path), st.st_dev, st.st_ino, st.st_size,
           st.st_mtime_ns, st.st_ctime_ns, entry['sha256'])
    with _HASH_LOCK:
        actual = _HASH_CACHE.get(key) if not refresh else None
        if actual is None:
            actual = _file_sha256(abs_path)
            _HASH_CACHE[key] = actual
            _HASH_CACHE.move_to_end(key)
            while len(_HASH_CACHE) > HASH_CACHE_LIMIT:
                _HASH_CACHE.popitem(last=False)
    if actual != entry['sha256']:
        raise StorageError('归档 sha256 不符：' + entry['path'])
    return actual


@contextmanager
def open_archive(repo, entry, refresh=False):
    abs_path = archive_abs_path(repo, entry)
    verify_hash(repo, entry, abs_path, refresh=refresh)
    try:
        conn = sqlite3.connect(abs_path.as_uri() + '?mode=ro&immutable=1',
                               uri=True, timeout=30, isolation_level=None)
    except sqlite3.Error as exc:
        raise StorageError('归档库不可打开：' + entry['path']) from exc
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    except sqlite3.Error as exc:
        raise StorageError('归档库读取失败：' + entry['path']) from exc
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 行级工具与磁盘 TEMP 表
# ---------------------------------------------------------------------------

def table_columns(table):
    if table not in HISTORY_TABLES:
        raise StorageError('未知归档表：' + table)
    return [c[0] for c in TABLES[table][1]]


def row_digest(values):
    return hashlib.sha256(encode(list(values)).encode('utf-8')).hexdigest()


def pairs_digest(pairs):
    """按主键顺序聚合 (pk, digest) 为单摘要；流式，常数内存。"""
    h = hashlib.sha256()
    for pk, dg in pairs:
        h.update(encode([pk, dg]).encode('utf-8'))
    return h.hexdigest()


def _tmp_names(table):
    code = CODE[table]
    return ('tmp_on_' + code, 'tmp_ar_' + code, 'tmp_ex_' + code, 'tmp_ac_' + code)


def prepare_sqlite_session(c):
    """BEGIN 之后、创建任何 TEMP 表之前调用：强制 TEMP 落盘并安装日期校验函数。"""
    for option in (str(r[0]).upper() for r in c.execute('PRAGMA compile_options')):
        if option.startswith('TEMP_STORE=') and option.split('=', 1)[1] == '3':
            raise StorageError('SQLite 编译时强制 TEMP_STORE=3（TEMP 只能在内存），拒绝归档')
    c.execute('PRAGMA temp_store=FILE')
    c.execute('PRAGMA cache_size=%d' % (-TEMP_CACHE_KIB,))
    c.execute('PRAGMA temp.cache_size=%d' % (-TEMP_CACHE_KIB,))
    if c.execute('PRAGMA temp_store').fetchone()[0] != 1:
        raise StorageError('无法强制 SQLite temp_store=FILE，拒绝归档')
    # 纯 SQLite 函数用于 SQL 层排除 2026-09-31 这类非法日历日期。
    c.create_function('archive_valid_day', 1,
                      lambda value: 1 if parse_day(value) is not None else 0)


def _ensure_temp(c, name, schema='pk TEXT PRIMARY KEY, digest TEXT'):
    c.execute('CREATE TEMP TABLE IF NOT EXISTS %s (%s)' % (name, schema))
    c.execute('DELETE FROM %s' % name)


def _batched(cursor, columns, batch_size):
    """有界批量：内存里最多 batch_size 行。"""
    while True:
        rows = cursor.fetchmany(batch_size)
        if not rows:
            return
        yield [tuple(row[name] for name in columns) for row in rows]


def insert_rows(conn, table, columns, rows):
    conn.executemany(
        'INSERT INTO %s (%s) VALUES (%s)' % (
            table, ','.join(columns), ','.join('?' for _ in columns)),
        [list(r) for r in rows])


def archive_schema_sql():
    blocks = []
    for table in HISTORY_TABLES:
        comment, columns = TABLES[table]
        lines = ['-- %s' % comment, 'CREATE TABLE %s (' % table]
        for i, (name, definition, _note) in enumerate(columns):
            lines.append('  %s %s%s' % (name, definition, ',' if i < len(columns) - 1 else ''))
        lines.append(');')
        blocks.append('\n'.join(lines))
    blocks.append('CREATE INDEX ix_archive_eval_day ON evaluations(context_key,trade_date,evaluated_at);')
    blocks.append('CREATE INDEX ix_archive_event_time ON event_journal(context_key,recorded_at);')
    return '\n'.join(blocks) + '\n'


def estimate_bytes(cursor, month):
    """基于已收集的候选 TEMP 表估算：与实际归档集合一致，并计入索引/WAL 开销。"""
    payload = 0
    rows = 0
    for table in HISTORY_TABLES:
        on = _tmp_names(table)[0]
        row = cursor.execute(
            'SELECT COALESCE(SUM(LENGTH(t.payload_json)),0), COUNT(*) '
            'FROM %s t JOIN %s o ON o.pk=t.%s' % (
                table, on, PRIMARY_KEY[table])).fetchone()
        payload += row[0] or 0
        rows += row[1] or 0
    # 小 payload、长 ID 的场景下 4x 可能不足：按行追加 512B 的键/摘要/TEMP 索引开销，
    # 再预留主库 WAL 增长空间；不做全月内容哈希的乐观估计。
    return max(4 * 1024 * 1024,
               int(payload) * 4 + rows * 512 + WAL_GROWTH_ALLOWANCE)


def preflight_space(c, repo, month, catalog, reserve):
    """Budget before allocating temporary indexes or copying an existing month.

    The later candidate-based estimate refines this check. A first check is
    still necessary: building a replacement month must never fill the disk
    before discovering that there was insufficient space for the operation.
    """
    lo, hi = month_bounds(month)
    payload_bytes = 0
    rows = 0
    for table in ('evaluations', 'market_snapshots', 'event_journal'):
        field = DATE_FIELD[table]
        size, count = c.execute(
            'SELECT COALESCE(SUM(LENGTH(CAST(payload_json AS BLOB))),0),COUNT(*) '
            'FROM %s WHERE %s>=? AND %s<? AND archive_valid_day(%s)=1' % (
                table, field, field, field), (lo, hi)).fetchone()
        payload_bytes += size
        rows += count
    # Include all online quotes as a conservative bound for late quotes whose
    # evaluation already resides in the existing archive.
    size, count = c.execute(
        'SELECT COALESCE(SUM(LENGTH(CAST(payload_json AS BLOB))),0),COUNT(*) FROM market_quotes'
    ).fetchone()
    payload_bytes += size
    rows += count
    entry = catalog.get(month)
    old_bytes = archive_abs_path(repo, entry).stat().st_size if entry else 0
    old_rows = sum(entry['counts'].values()) if entry else 0
    known_evaluations = (c.execute('SELECT COUNT(*) FROM evaluations').fetchone()[0] +
                         sum(item['counts']['evaluations'] for item in catalog.values()))
    page_size = c.execute('PRAGMA page_size').fetchone()[0]
    page_count = c.execute('PRAGMA page_count').fetchone()[0]
    wal_growth = page_count * (page_size + 24) + 32 + WAL_GROWTH_ALLOWANCE
    required = (payload_bytes * 4 + old_bytes * 2 +
                (rows + old_rows + known_evaluations) * 1024 + wal_growth)
    free = shutil.disk_usage(repo.runtime).free
    if free < required + reserve:
        raise StorageError('磁盘空间不足：归档前置预算需要 %d 字节（含预留 %d），可用 %d' % (
            required + reserve, reserve, free))
    return required


# ---------------------------------------------------------------------------
# 候选收集：TEMP 磁盘表 + 按 evaluation_id JOIN，不逐条重建集合
# ---------------------------------------------------------------------------

def _ensure_candidate_temps(c):
    for table in HISTORY_TABLES:
        on, ar, ex, ac = _tmp_names(table)
        _ensure_temp(c, on)
        _ensure_temp(c, ar)
        _ensure_temp(c, ex)
        _ensure_temp(c, ac)
    _ensure_temp(c, 'tmp_arch_eval_ids', 'pk TEXT PRIMARY KEY')


def _stream_archive(c, repo, entry, target, batch_size):
    """流式读取旧月库：写入新库（若提供）并把 pk+摘要落到 TEMP 表。"""
    if not entry:
        return
    with open_archive(repo, entry) as ac:
        for table in HISTORY_TABLES:
            cols = table_columns(table)
            pk = PRIMARY_KEY[table]
            idx = cols.index(pk)
            _on, ar, _ex, _ac = _tmp_names(table)
            query = 'SELECT %s FROM %s ORDER BY %s' % (','.join(cols), table, pk)
            for rows in _batched(ac.execute(query), cols, batch_size):
                if target is not None:
                    insert_rows(target, table, cols, rows)
                c.executemany('INSERT OR IGNORE INTO %s VALUES (?,?)' % ar,
                              [(r[idx], row_digest(r)) for r in rows])
                if table == 'evaluations':
                    c.executemany('INSERT OR IGNORE INTO tmp_arch_eval_ids VALUES (?)',
                                  [(r[idx],) for r in rows])


def _collect_online(c, month, batch_size):
    """按日期区间取样三表；报价用 TEMP 索引 JOIN，不扫描无关报价。"""
    lo, hi = month_bounds(month)
    for table in ('evaluations', 'market_snapshots', 'event_journal'):
        cols = table_columns(table)
        pk = PRIMARY_KEY[table]
        idx = cols.index(pk)
        field = DATE_FIELD[table]
        date_idx = cols.index(field)
        on, _ar, _ex, _ac = _tmp_names(table)
        query = ('SELECT %s FROM %s WHERE %s>=? AND %s<? AND archive_valid_day(%s)=1' % (
            ','.join(cols), table, field, field, field))
        for rows in _batched(c.execute(query, (lo, hi)), cols, batch_size):
            # SQL 注册函数与 Python 双重校验：字符串区间无法排除 2026-09-31 这类
            # 非法日历日期，必须在此处再次用 month_of 确认月份归属后才允许候选。
            valid = [r for r in rows if month_of(r[date_idx]) == month]
            c.executemany('INSERT OR IGNORE INTO %s VALUES (?,?)' % on,
                          [(r[idx], row_digest(r)) for r in valid])

    table = 'market_quotes'
    cols = table_columns(table)
    pk = PRIMARY_KEY[table]
    idx = cols.index(pk)
    on, _ar, _ex, _ac = _tmp_names(table)
    query = (
        'SELECT q.%s FROM market_quotes q JOIN ('
        ' SELECT pk FROM tmp_on_ev UNION SELECT pk FROM tmp_arch_eval_ids) k '
        'ON k.pk=q.evaluation_id' % ',q.'.join(cols))
    for rows in _batched(c.execute(query), cols, batch_size):
        c.executemany('INSERT OR IGNORE INTO %s VALUES (?,?)' % on,
                      [(r[idx], row_digest(r)) for r in rows])


def _reject_conflicts(c, month):
    for table in HISTORY_TABLES:
        on, ar, _ex, _ac = _tmp_names(table)
        row = c.execute(
            'SELECT o.pk FROM %s o JOIN %s a ON a.pk=o.pk '
            'WHERE o.digest<>a.digest LIMIT 1' % (on, ar)).fetchone()
        if row:
            raise StorageError('月份 %s 表 %s 存在同主键不同内容，拒绝覆盖证据：%s' % (
                month, table, row[0]))


def _build_expected(c):
    for table in HISTORY_TABLES:
        _on, ar, ex, _ac = _tmp_names(table)
        c.execute('INSERT INTO %s SELECT pk,digest FROM %s' % (ex, ar))
        c.execute('INSERT OR IGNORE INTO %s SELECT pk,digest FROM %s' % (
            ex, _tmp_names(table)[0]))


def _new_counts(c):
    out = {}
    for table in HISTORY_TABLES:
        on, ar, _ex, _ac = _tmp_names(table)
        out[table] = c.execute(
            'SELECT COUNT(*) FROM %s o LEFT JOIN %s a ON a.pk=o.pk '
            'WHERE a.pk IS NULL' % (on, ar)).fetchone()[0]
    return out


def _copy_online_to_target(c, target, has_existing, batch_size):
    for table in HISTORY_TABLES:
        cols = table_columns(table)
        on, ar, _ex, _ac = _tmp_names(table)
        query = 'SELECT t.%s FROM %s t JOIN %s o ON o.pk=t.%s' % (
            ',t.'.join(cols), table, on, PRIMARY_KEY[table])
        if has_existing:
            query += ' LEFT JOIN %s a ON a.pk=o.pk WHERE a.pk IS NULL' % ar
        for rows in _batched(c.execute(query), cols, batch_size):
            insert_rows(target, table, cols, rows)


def _target_digest(conn, table, batch_size):
    cols = table_columns(table)
    idx = cols.index(PRIMARY_KEY[table])
    return pairs_digest(
        (r[idx], row_digest(r))
        for rows in _batched(conn.execute('SELECT %s FROM %s ORDER BY %s' % (
            ','.join(cols), table, PRIMARY_KEY[table])), cols, batch_size)
        for r in rows)


def _verify_target(c, target, batch_size):
    for table in HISTORY_TABLES:
        _on, _ar, ex, _ac = _tmp_names(table)
        expected_count = c.execute('SELECT COUNT(*) FROM %s' % ex).fetchone()[0]
        actual_count = target.execute('SELECT COUNT(*) FROM %s' % table).fetchone()[0]
        if expected_count != actual_count:
            raise StorageError('归档内容校验失败：%s 计数 %d!=%d' % (
                table, actual_count, expected_count))
        expected_digest = pairs_digest(c.execute('SELECT pk,digest FROM %s ORDER BY pk' % ex))
        actual_digest = _target_digest(target, table, batch_size)
        if expected_digest != actual_digest:
            raise StorageError('归档内容校验失败：%s 摘要不符' % table)
    fk = target.execute('PRAGMA foreign_key_check').fetchall()
    if fk:
        raise StorageError('归档外键校验失败：%r' % (fk[:5],))
    quick = target.execute('PRAGMA quick_check').fetchone()[0]
    if quick != 'ok':
        raise StorageError('归档 quick_check 失败：' + quick)


# ---------------------------------------------------------------------------
# 不可归属报告：只报非法日期与真正孤立报价，条目有上限并有总数
# ---------------------------------------------------------------------------

def _report_skipped(c, repo, catalog, batch_size):
    skipped = []
    total = [0]

    def add(item):
        total[0] += 1
        if len(skipped) < SKIPPED_SAMPLE_CAP:
            skipped.append(item)

    for table in ('evaluations', 'market_snapshots', 'event_journal'):
        pk = PRIMARY_KEY[table]
        field = DATE_FIELD[table]
        cur = c.execute('SELECT %s,%s FROM %s' % (pk, field, table))
        while True:
            rows = cur.fetchmany(batch_size)
            if not rows:
                break
            for row in rows:
                if parse_day(row[1]) is None:
                    add({'table': table, 'id': row[0],
                         'reason': '非法 %s：%r' % (field, row[1])})

    _ensure_temp(c, 'tmp_known_eval', 'pk TEXT PRIMARY KEY')
    c.execute('INSERT OR IGNORE INTO tmp_known_eval SELECT evaluation_id FROM evaluations')
    for entry in catalog.values():
        with open_archive(repo, entry) as ac:
            cur = ac.execute('SELECT evaluation_id FROM evaluations')
            while True:
                rows = cur.fetchmany(batch_size)
                if not rows:
                    break
                c.executemany('INSERT OR IGNORE INTO tmp_known_eval VALUES (?)',
                              [(r[0],) for r in rows])
    cur = c.execute(
        'SELECT q.quote_id FROM market_quotes q '
        'LEFT JOIN tmp_known_eval k ON k.pk=q.evaluation_id WHERE k.pk IS NULL')
    while True:
        rows = cur.fetchmany(batch_size)
        if not rows:
            break
        for row in rows:
            add({'table': 'market_quotes', 'id': row[0],
                 'reason': '孤立报价：所属评估不存在'})
    return skipped, total[0]


# ---------------------------------------------------------------------------
# 月库文件：mkstemp 创建即 0600，目录 0700，synchronous=FULL
# ---------------------------------------------------------------------------

def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _create_temp_archive(runtime, month):
    if not runtime.is_dir():
        raise StorageError('运行目录不存在，归档拒绝创建：%s' % runtime)
    archives = runtime / ARCHIVE_DIR
    if archives.is_symlink():
        raise StorageError('archives/ 为符号链接，拒绝写入')
    if not archives.exists():
        archives.mkdir(mode=0o700)
        os.chmod(archives, 0o700)
    if not archives.is_dir():
        raise StorageError('archives/ 不是目录')
    fd, name = tempfile.mkstemp(prefix='.%s-' % month, suffix='.tmp', dir=str(archives))
    os.close(fd)
    os.chmod(name, 0o600)
    conn = sqlite3.connect(name, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=DELETE')
    conn.execute('PRAGMA synchronous=FULL')
    return Path(name), conn


def _publish(conn, temp, final):
    conn.commit()
    conn.close()
    fd = os.open(temp, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    sha = _file_sha256(temp)
    os.replace(temp, final)
    _fsync_dir(final.parent)
    return sha


def _delete_online(c):
    for table in ('market_quotes', 'evaluations', 'market_snapshots', 'event_journal'):
        on, _ar, _ex, _ac = _tmp_names(table)
        c.execute('DELETE FROM %s WHERE %s IN (SELECT pk FROM %s)' % (
            table, PRIMARY_KEY[table], on))


# ---------------------------------------------------------------------------
# 公开 API：preview / archive
# ---------------------------------------------------------------------------

def preview_archive(repo, month, today=None, reserve_bytes=DEFAULT_RESERVE_BYTES,
                    keep_months=2, batch_size=DEFAULT_BATCH_SIZE):
    reserve = validate_reserve(reserve_bytes)
    batch_size = validate_batch(batch_size)
    assert_archivable(month, today, keep_months)
    if not Path(repo.runtime).is_dir():
        raise StorageError('运行目录不存在：%s' % repo.runtime)
    with repo.backend.transaction() as c:
        prepare_sqlite_session(c)
        catalog = read_catalog(c)
        entry = catalog.get(month)
        early_budget = preflight_space(c, repo, month, catalog, reserve)
        _ensure_candidate_temps(c)
        _stream_archive(c, repo, entry, None, batch_size)
        _collect_online(c, month, batch_size)
        _reject_conflicts(c, month)
        _build_expected(c)
        online_counts = {t: c.execute('SELECT COUNT(*) FROM %s' % _tmp_names(t)[0]).fetchone()[0]
                         for t in HISTORY_TABLES}
        new_counts = _new_counts(c)
        expected_counts = {t: c.execute('SELECT COUNT(*) FROM %s' % _tmp_names(t)[2]).fetchone()[0]
                           for t in HISTORY_TABLES}
        estimate = estimate_bytes(c, month)
        if entry:
            estimate += archive_abs_path(repo, entry).stat().st_size
        estimate = max(estimate, early_budget)
        skipped, skipped_total = _report_skipped(c, repo, catalog, batch_size)
    free = shutil.disk_usage(repo.runtime).free
    return {
        'month': month,
        'today': shanghai_today(today).isoformat(),
        'retained': sorted(retained_months(today, keep_months)),
        'catalog_key': CATALOG_PREFIX + month,
        'existing': entry,
        'online_counts': online_counts,
        'new_counts': new_counts,
        'expected_counts': expected_counts,
        'skipped': skipped,
        'skipped_total': skipped_total,
        'skipped_truncated': skipped_total > len(skipped),
        'merged': bool(entry),
        'would_archive': any(new_counts.values()),
        'estimate_bytes': estimate,
        'reserve_bytes': reserve,
        'free_bytes': free,
        'space_ok': free >= estimate + reserve,
    }


def archive_month(repo, month, today=None, reserve_bytes=DEFAULT_RESERVE_BYTES,
                  keep_months=2, batch_size=DEFAULT_BATCH_SIZE, _fail_after_publish=None):
    """归档单月份；无新增内容时幂等，不发布无意义新文件。

    _fail_after_publish 仅供故障注入测试：月库发布后、主库写清单前调用；
    抛错则主库回滚，已发布月库成为可核查的孤立文件。
    """
    reserve = validate_reserve(reserve_bytes)
    batch_size = validate_batch(batch_size)
    assert_archivable(month, today, keep_months)
    runtime = Path(repo.runtime)
    if not runtime.is_dir():
        raise StorageError('运行目录不存在，归档拒绝创建：%s' % runtime)

    with maintenance_lock(runtime):
        with repo.backend.transaction(write=True) as c:
            prepare_sqlite_session(c)
            catalog = read_catalog(c)
            entry = catalog.get(month)
            preflight_space(c, repo, month, catalog, reserve)
            temp, target = _create_temp_archive(runtime, month)
            try:
                target.executescript(archive_schema_sql())
                target.execute('PRAGMA foreign_keys=ON')
                _ensure_candidate_temps(c)
                _stream_archive(c, repo, entry, target, batch_size)
                _collect_online(c, month, batch_size)
                # 预算基于已收集候选（与实际归档集合一致），覆盖索引/WAL 增长。
                estimate = estimate_bytes(c, month)
                if entry:
                    estimate += archive_abs_path(repo, entry).stat().st_size
                free = shutil.disk_usage(runtime).free
                if free < estimate + reserve:
                    raise StorageError('磁盘空间不足：需要 %d 字节（含预留 %d），可用 %d' % (
                        estimate + reserve, reserve, free))
                _reject_conflicts(c, month)
                _build_expected(c)
                new_counts = _new_counts(c)
                skipped, skipped_total = _report_skipped(c, repo, catalog, batch_size)

                if not any(new_counts.values()):
                    _delete_online(c)
                    counts = (dict(entry['counts']) if entry else
                              {t: c.execute('SELECT COUNT(*) FROM %s' % _tmp_names(t)[2]).fetchone()[0]
                               for t in HISTORY_TABLES})
                    return {
                        'month': month, 'created': False, 'unchanged': True,
                        'merged': bool(entry),
                        'path': entry['path'] if entry else None,
                        'sha256': entry['sha256'] if entry else None,
                        'counts': counts, 'archived': new_counts,
                        'skipped': skipped, 'skipped_total': skipped_total,
                        'catalog_key': CATALOG_PREFIX + month,
                    }

                _copy_online_to_target(c, target, bool(entry), batch_size)
                _verify_target(c, target, batch_size)
                final = temp.parent / ('%s-%s.sqlite3' % (month, uuid.uuid4().hex))
                sha = _publish(target, temp, final)
                temp = None

                if _fail_after_publish is not None:
                    _fail_after_publish(final)

                counts = {t: c.execute('SELECT COUNT(*) FROM %s' % _tmp_names(t)[2]).fetchone()[0]
                          for t in HISTORY_TABLES}
                digests = {
                    t: pairs_digest(c.execute('SELECT pk,digest FROM %s ORDER BY pk' % _tmp_names(t)[2]))
                    for t in HISTORY_TABLES}
                manifest = {
                    'month': month, 'path': repo.key(final), 'sha256': sha, 'counts': counts,
                    'content_digests': digests, 'created_at': utcnow(),
                    'schema_version': SCHEMA_VERSION,
                }
                c.execute('INSERT OR REPLACE INTO db_metadata VALUES (?,?)',
                          (CATALOG_PREFIX + month, encode(manifest)))
                _delete_online(c)
                return {
                    'month': month, 'created': True, 'unchanged': False,
                    'merged': bool(entry), 'path': manifest['path'], 'sha256': sha,
                    'counts': counts, 'archived': new_counts,
                    'skipped': skipped, 'skipped_total': skipped_total,
                    'catalog_key': CATALOG_PREFIX + month,
                }
            finally:
                if temp is not None:
                    try:
                        target.close()
                    finally:
                        try:
                            os.unlink(temp)
                        except FileNotFoundError:
                            pass


# ---------------------------------------------------------------------------
# journal 合并：全字段去重、按源取 N、逐源裁剪、返回前复查冲突
# ---------------------------------------------------------------------------

class JournalMerger:
    """跨在线/归档合并流水；内存中最多保留 limit 条全字段行。"""

    def __init__(self, columns, id_key, time_key, payload_key='payload_json', limit=None):
        self.columns = list(columns)
        self.id_idx = self.columns.index(id_key)
        self.time_idx = self.columns.index(time_key)
        self.payload_idx = self.columns.index(payload_key)
        self.limit = limit
        self.best = {}

    def _canonical(self, row):
        return encode(list(row))

    def add(self, rows):
        for row in rows:
            row = tuple(row)
            rid = row[self.id_idx]
            canon = self._canonical(row)
            if rid in self.best:
                if self._canonical(self.best[rid]) != canon:
                    raise StorageError('归档与在线主键内容冲突：%s' % (rid,))
            else:
                self.best[rid] = row
        self.trim()

    def trim(self):
        if self.limit and len(self.best) > self.limit:
            items = sorted(self.best.items(),
                           key=lambda kv: (kv[1][self.time_idx] or '', kv[0]))
            self.best = dict(items[-self.limit:])

    def ids(self):
        return list(self.best)

    def check_conflicts(self, sources, table, where_sql, base_args):
        """对最终返回的主键逐源回查所有副本，防止 LIMIT 截断漏检冲突。"""
        ids = self.ids()
        if not ids:
            return
        cols = ','.join(self.columns)
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            marks = ','.join('?' for _ in chunk)
            query = 'SELECT %s FROM %s WHERE (%s) AND %s IN (%s)' % (
                cols, table, where_sql, self.columns[self.id_idx], marks)
            for source in sources:
                for row in source.execute(query, list(base_args) + chunk):
                    rid = row[self.id_idx]
                    if rid in self.best and self._canonical(row) != self._canonical(self.best[rid]):
                        raise StorageError('归档与在线主键内容冲突（全字段）：%s' % (rid,))

    def result(self):
        items = sorted(self.best.items(), key=lambda kv: (kv[1][self.time_idx] or '', kv[0]))
        if self.limit:
            items = items[-self.limit:]
        return [json.loads(row[self.payload_idx]) for _rid, row in items]


def journal_sources_query(table, columns, where_sql, args, id_key, time_key, limit, desc=True):
    order = '%s %s, %s %s' % (
        time_key, 'DESC' if desc else 'ASC', id_key, 'DESC' if desc else 'ASC')
    query = 'SELECT %s FROM %s WHERE %s ORDER BY %s' % (','.join(columns), table, where_sql, order)
    if limit:
        return query + ' LIMIT ?', list(args) + [limit]
    return query, list(args)


# ---------------------------------------------------------------------------
# archive_status / verify / evidence
# ---------------------------------------------------------------------------

def archive_status(repo):
    with repo.backend.transaction() as c:
        catalog = read_catalog(c)
        online_counts = {t: c.execute('SELECT COUNT(*) FROM ' + t).fetchone()[0]
                         for t in HISTORY_TABLES}
    entries, total = [], 0
    for month in sorted(catalog):
        entry = catalog[month]
        abs_path = archive_abs_path(repo, entry)
        size = abs_path.stat().st_size
        total += size
        entries.append({'month': month, 'path': entry['path'], 'sha256': entry['sha256'],
                        'counts': entry['counts'], 'size_bytes': size})
    return {'online_counts': online_counts, 'archives': entries, 'archives_bytes': total,
            'free_bytes': shutil.disk_usage(repo.runtime).free,
            'reserve_bytes': DEFAULT_RESERVE_BYTES}


def verify_archive(repo, month, refresh=True, batch_size=DEFAULT_BATCH_SIZE):
    batch_size = validate_batch(batch_size)
    with repo.backend.transaction() as c:
        catalog = read_catalog(c)
    entry = catalog.get(month)
    if not entry:
        raise StorageError('月份未归档：' + month)
    with open_archive(repo, entry, refresh=refresh) as ac:
        quick = ac.execute('PRAGMA quick_check').fetchone()[0]
        if quick != 'ok':
            raise StorageError('归档 quick_check 失败：' + quick)
        fk = ac.execute('PRAGMA foreign_key_check').fetchall()
        if fk:
            raise StorageError('归档外键校验失败：%r' % (fk[:5],))
        counts = {t: ac.execute('SELECT COUNT(*) FROM ' + t).fetchone()[0]
                  for t in HISTORY_TABLES}
        if counts != entry['counts']:
            raise StorageError('归档计数与清单不符：' + month)
        stored = entry.get('content_digests')
        if isinstance(stored, dict):
            for table in HISTORY_TABLES:
                if stored.get(table) is None:
                    continue
                actual = _target_digest(ac, table, batch_size)
                if actual != stored[table]:
                    raise StorageError('归档内容摘要不符：%s/%s' % (month, table))
    return {'month': month, 'path': entry['path'], 'sha256': entry['sha256'],
            'counts': counts, 'quick_check': quick, 'foreign_key_errors': []}


def verify_archives(repo, refresh=True, batch_size=DEFAULT_BATCH_SIZE):
    """CLI 用：核对 catalog 引用的全部月库，返回每库报告。"""
    with repo.backend.transaction() as c:
        months = sorted(read_catalog(c))
    return [verify_archive(repo, month, refresh=refresh, batch_size=batch_size)
            for month in months]


def evaluation_evidence(repo, evaluation_id):
    """同一主库读事务快照内取在线评估/报价/信号/catalog，再查其引用的不变月库。"""
    if not isinstance(evaluation_id, str) or not evaluation_id:
        raise StorageError('evaluation_id 必须是非空字符串')
    found_eval = []
    found_quotes = []
    signals = []
    with repo.backend.transaction() as c:
        catalog = read_catalog(c)
        for row in c.execute('SELECT * FROM evaluations WHERE evaluation_id=?',
                             (evaluation_id,)):
            found_eval.append(('online', dict(row)))
        for row in c.execute('SELECT * FROM market_quotes WHERE evaluation_id=?',
                             (evaluation_id,)):
            found_quotes.append(('online', dict(row)))
        signals = [dict(r) for r in c.execute(
            'SELECT * FROM signals WHERE evaluation_id=? ORDER BY emitted_at,signal_id',
            (evaluation_id,))]
        for month in sorted(catalog):
            entry = catalog[month]
            with open_archive(repo, entry) as ac:
                row = ac.execute('SELECT * FROM evaluations WHERE evaluation_id=?',
                                 (evaluation_id,)).fetchone()
                if row is not None:
                    found_eval.append((entry['path'], dict(row)))
                    for quote in ac.execute(
                            'SELECT * FROM market_quotes WHERE evaluation_id=? ORDER BY quote_id',
                            (evaluation_id,)):
                        found_quotes.append((entry['path'], dict(quote)))
    if not found_eval:
        raise StorageError('评估不存在：' + evaluation_id)

    def _check(rows, label):
        first = rows[0][1]
        for _source, row in rows[1:]:
            if encode(row) != encode(first):
                raise StorageError('同一 %s 在多处内容冲突：%s' % (label, evaluation_id))

    _check(found_eval, 'evaluation_id')
    quotes_by_id = {}
    for _source, quote in found_quotes:
        qid = quote['quote_id']
        if qid in quotes_by_id and encode(quotes_by_id[qid]) != encode(quote):
            raise StorageError('同一 quote_id 内容冲突：' + qid)
        quotes_by_id[qid] = quote
    return {
        'evaluation_id': evaluation_id,
        'source': found_eval[0][0],
        'evaluation': json.loads(found_eval[0][1]['payload_json']),
        'quotes': [json.loads(quotes_by_id[k]['payload_json']) for k in sorted(quotes_by_id)],
        'signals': [json.loads(s['payload_json']) for s in signals],
    }
