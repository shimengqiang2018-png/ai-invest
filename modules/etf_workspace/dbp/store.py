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
        from .strategy import deadlines
        timeout = deadlines.left(1) if deadlines.active() else 10
        conn = sqlite3.connect(self.path, timeout=timeout)
        conn.row_factory = sqlite3.Row
        return conn

    def initialize(self):
        schema = (MODULE_ROOT / "schema.sql").read_text()
        with self.connect() as conn:
            conn.executescript(schema)
            conn.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(risk_state)")}
            if "manual_paused" not in columns:
                conn.execute("ALTER TABLE risk_state ADD COLUMN manual_paused INTEGER NOT NULL DEFAULT 0")
                conn.execute("UPDATE risk_state SET manual_paused=paused")
            checks = {row[1] for row in conn.execute("PRAGMA table_info(alert_checks)")}
            if "status" not in checks:
                conn.execute("ALTER TABLE alert_checks ADD COLUMN status TEXT NOT NULL DEFAULT 'legacy'")
            if "recovered_at" not in checks:
                conn.execute("ALTER TABLE alert_checks ADD COLUMN recovered_at TEXT")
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
            conn.execute(
                """INSERT OR IGNORE INTO paper_obligations(day,reason,phase,created_at)
                   SELECT pending_reconcile_day,coalesce(pending_reconcile_reason,'旧版待补账'),
                          coalesce(pending_reconcile_window,'legacy'),updated_at
                   FROM risk_state WHERE pending_reconcile=1 AND pending_reconcile_day IS NOT NULL"""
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
        if "paused" in fields:
            fields["manual_paused"] = int(bool(fields["paused"]))
            allowed.add("manual_paused")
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
                if plans:
                    from . import settlement

                    now = now_iso()
                    conn.executemany(
                        """INSERT INTO events(created_at,event_type,plan_date,detail_json)
                           VALUES(?,'plan_cancelled',?,?)""",
                        [(now, day, '{"reason":"manual_pause"}') for day in plans],
                    )
                    debts = settlement.unsettled(conn, max(plans), include_today=True)
                    settlement.remember(conn, debts, "manual_pause", now)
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
