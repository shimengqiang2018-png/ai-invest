"""SQLite storage for the DBP strategy module (independent from existing trading DBs)."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

CN = ZoneInfo("Asia/Shanghai")
MODULE_ROOT = Path(__file__).resolve().parent


def default_runtime() -> Path:
    return Path(os.getenv("ETF_DBP_RUNTIME", "/var/lib/ai-invest-dbp"))


def now_cn() -> datetime:
    return datetime.now(CN)


def now_iso() -> str:
    return now_cn().isoformat(timespec="seconds")


class Store:
    def __init__(self, runtime=None):
        self.runtime = Path(runtime) if runtime else default_runtime()
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.path = self.runtime / "dbp.sqlite3"

    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def initialize(self):
        schema = (MODULE_ROOT / "schema.sql").read_text()
        with self.connect() as conn:
            conn.executescript(schema)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(risk_state)")}
            for name, ddl in (
                ("breaker_active", "INTEGER NOT NULL DEFAULT 0"),
                ("pending_reconcile", "INTEGER NOT NULL DEFAULT 0"),
                ("pending_reconcile_day", "TEXT"),
                ("pending_reconcile_reason", "TEXT"),
                ("pending_reconcile_window", "TEXT"),
                ("breaker_day", "TEXT"),
                ("breaker_phase", "TEXT"),
                ("breaker_reason", "TEXT"),
                ("breaker_peak", "TEXT"),
                ("breaker_nav", "TEXT"),
                ("breaker_worst", "TEXT"),
            ):
                if name in columns:
                    continue
                try:
                    conn.execute(f"ALTER TABLE risk_state ADD COLUMN {name} {ddl}")
                except sqlite3.OperationalError as error:
                    if "duplicate column" not in str(error).lower():
                        raise
            conn.execute(
                "INSERT OR IGNORE INTO risk_state(id, paused, peak_nav, last_drawdown, updated_at) "
                "VALUES (1, 0, '60000', '0', ?)",
                (now_iso(),),
            )
            conn.commit()

    @contextmanager
    def tx(self):
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def event(self, event_type, detail=None, plan_date=None):
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO events(created_at, event_type, plan_date, detail_json) VALUES(?,?,?,?)",
                (now_iso(), event_type, plan_date, json.dumps(detail or {}, ensure_ascii=False)),
            )

    def get_risk(self):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM risk_state WHERE id=1").fetchone()
            return dict(row) if row else {"paused": 0, "peak_nav": "60000", "last_drawdown": "0"}

    def update_risk(self, **fields):
        allowed = {
            "paused", "peak_nav", "last_drawdown", "breaker_active",
            "pending_reconcile", "pending_reconcile_day", "pending_reconcile_reason",
            "pending_reconcile_window", "breaker_day", "breaker_phase",
            "breaker_reason", "breaker_peak", "breaker_nav", "breaker_worst",
        }
        sets = []
        args = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            sets.append(f"{key}=?")
            args.append(value)
        if not sets:
            return
        sets.append("updated_at=?")
        args.append(now_iso())
        with self.tx() as conn:
            if fields.get("paused"):
                plans = [
                    row["plan_date"]
                    for row in conn.execute(
                        "SELECT plan_date FROM daily_plans WHERE status IN ('paper','published')"
                    ).fetchall()
                ]
                conn.execute(
                    "UPDATE daily_plans SET status='cancelled' WHERE status IN ('paper','published')"
                )
                conn.execute("UPDATE orders SET status='expired' WHERE status='suggested'")
                exposed = []
                for plan_day in plans:
                    if conn.execute(
                        "SELECT 1 FROM paper_sessions WHERE day=?", (plan_day,)
                    ).fetchone():
                        continue
                    if conn.execute(
                        "SELECT 1 FROM paper_fills WHERE trade_date=? LIMIT 1", (plan_day,)
                    ).fetchone():
                        exposed.append(plan_day)
                        continue
                    preopen = conn.execute(
                        "SELECT payload FROM paper_windows WHERE day=? AND phase='preopen'",
                        (plan_day,),
                    ).fetchone()
                    if preopen:
                        try:
                            opening = json.loads(preopen[0]).get("plan", {}).get("opening", {})
                        except (ValueError, TypeError):
                            opening = {}
                        if opening:
                            exposed.append(plan_day)
                if exposed:
                    conn.execute(
                        """UPDATE risk_state SET pending_reconcile=1,pending_reconcile_day=?,
                           pending_reconcile_reason=?,pending_reconcile_window=? WHERE id=1""",
                        (exposed[-1], "人工暂停取消存在暴露的计划", "manual_pause"),
                    )
            conn.execute(f"UPDATE risk_state SET {', '.join(sets)} WHERE id=1", args)

    def snapshot_get(self, key):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM data_snapshots WHERE snapshot_key=?", (key,)).fetchone()
            return dict(row) if row else None

    def snapshot_put(self, key, payload, source="local", fetched_at=None):
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO data_snapshots(snapshot_key, fetched_at, source, payload_json) VALUES(?,?,?,?) "
                "ON CONFLICT(snapshot_key) DO UPDATE SET fetched_at=excluded.fetched_at, source=excluded.source, payload_json=excluded.payload_json",
                (key, fetched_at or now_iso(), source, json.dumps(payload, ensure_ascii=False)),
            )
