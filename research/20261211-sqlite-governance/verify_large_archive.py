"""Bounded-memory acceptance check; every database lives in TemporaryDirectory."""
import hashlib
import json
from pathlib import Path
import resource
import sqlite3
import sys
import tempfile
import tracemalloc

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from modules.etf_workspace.storage.archive import archive_month, verify_archives
from modules.etf_workspace.storage.repository import TradingRepository, encode

COUNT = 20_000


def table_digest(connection):
    result = hashlib.sha256()
    for row in connection.execute('SELECT * FROM event_journal ORDER BY event_id'):
        result.update(encode(list(row)).encode())
    return result.hexdigest()


with tempfile.TemporaryDirectory(prefix='sqlite-archive-acceptance-') as folder:
    repo = TradingRepository(Path(folder) / 'runtime')
    repo.initialize({'version': 1, 'plans': []})
    with repo.backend.transaction(write=True) as connection:
        connection.executemany('INSERT INTO event_journal VALUES (?,?,?,?)', (
            (f'event-{number:08d}', 'legacy', '2020-01-15T10:00:00+08:00',
             encode({'at': '2020-01-15T10:00:00+08:00', 'number': number,
                     'cash': '123456.000000000000000001', 'proof': 'x' * 2048}))
            for number in range(COUNT)))
        before = table_digest(connection)
    tracemalloc.start()
    result = archive_month(repo, '2020-01', today='2026-12-11', reserve_bytes=0, batch_size=128)
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert result['counts']['event_journal'] == COUNT
    with sqlite3.connect(repo.runtime / result['path']) as connection:
        assert table_digest(connection) == before
    with repo.backend.transaction() as connection:
        assert connection.execute('SELECT COUNT(*) FROM event_journal').fetchone()[0] == 0
    verify_archives(repo)
    assert peak < 16 * 1024**2, f'Unexpected Python memory growth: {peak}'
    maximum_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform != 'darwin':
        maximum_rss *= 1024
    assert maximum_rss < 192 * 1024**2, f'Unexpected process memory growth: {maximum_rss}'
    print(json.dumps({'rows': COUNT, 'payload_bytes_per_row': 2048, 'batch_size': 128,
                      'python_peak_bytes': peak, 'process_peak_rss_bytes': maximum_rss,
                      'content_preserved': True, 'archive_verified': True}))
