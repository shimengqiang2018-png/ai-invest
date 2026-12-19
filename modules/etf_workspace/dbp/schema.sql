CREATE TABLE IF NOT EXISTS daily_plans (
  plan_date TEXT PRIMARY KEY,
  strategy_version TEXT NOT NULL,
  status TEXT NOT NULL,
  weights_json TEXT NOT NULL,
  bond_pick TEXT,
  diagnostics_json TEXT,
  data_asof TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  plan_date TEXT NOT NULL,
  window TEXT NOT NULL CHECK(window IN ('auction','continuous','followup')),
  symbol TEXT NOT NULL,
  side TEXT NOT NULL CHECK(side IN ('buy','sell')),
  shares INTEGER NOT NULL,
  limit_price TEXT NOT NULL,
  reason TEXT,
  status TEXT NOT NULL DEFAULT 'suggested' CHECK(status IN ('suggested','executed','skipped','expired')),
  created_at TEXT NOT NULL,
  UNIQUE(plan_date, window, symbol, side)
);
CREATE TABLE IF NOT EXISTS fills (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key TEXT UNIQUE,
  trade_date TEXT NOT NULL,
  trade_time TEXT NOT NULL,
  symbol TEXT NOT NULL,
  side TEXT NOT NULL CHECK(side IN ('buy','sell')),
  shares INTEGER NOT NULL,
  price TEXT NOT NULL,
  fee TEXT NOT NULL,
  order_id INTEGER,
  note TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_fills (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trade_date TEXT NOT NULL,
  trade_time TEXT NOT NULL,
  symbol TEXT NOT NULL,
  side TEXT NOT NULL CHECK(side IN ('buy','sell')),
  shares INTEGER NOT NULL,
  price TEXT NOT NULL,
  fee TEXT NOT NULL,
  note TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS account_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_kind TEXT NOT NULL CHECK(account_kind IN ('manual','paper')),
  snapshot_date TEXT NOT NULL,
  cash TEXT NOT NULL,
  holdings_json TEXT NOT NULL,
  nav TEXT NOT NULL,
  drawdown TEXT NOT NULL,
  repo_interest TEXT NOT NULL DEFAULT '0',
  created_at TEXT NOT NULL,
  UNIQUE(account_kind, snapshot_date)
);
CREATE TABLE IF NOT EXISTS risk_state (
  id INTEGER PRIMARY KEY CHECK(id=1),
  paused INTEGER NOT NULL DEFAULT 0,
  manual_paused INTEGER NOT NULL DEFAULT 0,
  peak_nav TEXT NOT NULL DEFAULT '60000',
  last_drawdown TEXT NOT NULL DEFAULT '0',
  breaker_active INTEGER NOT NULL DEFAULT 0,
  pending_reconcile INTEGER NOT NULL DEFAULT 0,
  pending_reconcile_day TEXT,
  pending_reconcile_reason TEXT,
  pending_reconcile_window TEXT,
  breaker_day TEXT,
  breaker_phase TEXT,
  breaker_reason TEXT,
  breaker_peak TEXT,
  breaker_nav TEXT,
  breaker_worst TEXT,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  event_type TEXT NOT NULL,
  plan_date TEXT,
  detail_json TEXT
);
CREATE TABLE IF NOT EXISTS data_snapshots (
  snapshot_key TEXT PRIMARY KEY,
  fetched_at TEXT NOT NULL,
  source TEXT,
  payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS corporate_actions (
 account_kind TEXT NOT NULL, ex_date TEXT NOT NULL, symbol TEXT NOT NULL,
 share_factor TEXT NOT NULL, cash_per_share TEXT NOT NULL, pay_date TEXT NOT NULL,
 PRIMARY KEY(account_kind,ex_date,symbol)
);
CREATE TABLE IF NOT EXISTS paper_windows (
  day TEXT NOT NULL, phase TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY(day,phase)
);
CREATE TABLE IF NOT EXISTS paper_sessions (
  day TEXT PRIMARY KEY, peak TEXT NOT NULL, worst_drawdown TEXT NOT NULL, minute_nav TEXT NOT NULL,
  complete INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_alerts (
  day TEXT NOT NULL, slot TEXT NOT NULL, state TEXT NOT NULL,
  attempts INTEGER NOT NULL, updated_at TEXT NOT NULL, payload TEXT NOT NULL,
  PRIMARY KEY(day,slot)
);
CREATE TABLE IF NOT EXISTS revoked_sessions (
  csrf_hash TEXT PRIMARY KEY,
  expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_checks (
  day TEXT NOT NULL,
  slot TEXT NOT NULL,
  checked_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'legacy',
  recovered_at TEXT,
  PRIMARY KEY(day,slot)
);
CREATE TABLE IF NOT EXISTS signal_checkpoints (
  day TEXT PRIMARY KEY REFERENCES daily_plans(plan_date),
  document BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_obligations (
  day TEXT PRIMARY KEY,
  reason TEXT NOT NULL,
  phase TEXT NOT NULL,
  created_at TEXT NOT NULL,
  resolved_at TEXT,
  resolution TEXT
);
