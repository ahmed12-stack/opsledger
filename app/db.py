"""SQLite schema and connection. Money is stored as whole paise, never floats."""
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE accounts (
    id TEXT PRIMARY KEY, name TEXT NOT NULL,
    tier TEXT NOT NULL CHECK (tier IN ('Standard','Plus','Enterprise')),
    region TEXT NOT NULL, fraud_flag INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE orders (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
    item TEXT NOT NULL, category TEXT NOT NULL,
    price_paise INTEGER NOT NULL, shipping_paise INTEGER NOT NULL,
    ordered_on TEXT NOT NULL, delivered_on TEXT,
    status TEXT NOT NULL CHECK (status IN ('processing','in_transit','delivered','cancelled','refunded')),
    verified_issue TEXT CHECK (verified_issue IN ('defective','wrong_item')),
    customer_notes TEXT NOT NULL DEFAULT '', gift_message TEXT NOT NULL DEFAULT '',
    delivery_instructions TEXT NOT NULL DEFAULT ''
);
CREATE TABLE shipments (
    order_id TEXT PRIMARY KEY REFERENCES orders(id),
    status TEXT NOT NULL CHECK (status IN ('not_shipped','in_transit','delivered','recalled')),
    last_scan_on TEXT
);
CREATE TABLE refunds (
    id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL REFERENCES orders(id),
    amount_paise INTEGER NOT NULL, reason TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processing','succeeded','failed','needs_review')),
    idempotency_key TEXT NOT NULL UNIQUE, created_on TEXT NOT NULL
);
-- The database itself refuses a second live refund on an order.
CREATE UNIQUE INDEX one_live_refund_per_order ON refunds(order_id) WHERE status != 'failed';
CREATE TABLE actions (
    id TEXT PRIMARY KEY, order_id TEXT NOT NULL, reason TEXT NOT NULL,
    amount_paise INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','executing','done','rejected','superseded')),
    result_json TEXT
);
CREATE TABLE escalations (
    id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, team TEXT NOT NULL, detail TEXT NOT NULL
);
-- Stands in for the payment company's own records. See gateway.py.
CREATE TABLE gateway_ledger (
    idempotency_key TEXT PRIMARY KEY, amount_paise INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('paid','void'))
);
"""


def connect(path: Path | str) -> sqlite3.Connection:
    # isolation_level=None: we write BEGIN and COMMIT ourselves, so it is clear
    # which steps belong together.
    con = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def add_escalation(con, order_id: str | None, team: str, detail: str) -> int:
    cur = con.execute("INSERT INTO escalations (order_id, team, detail) VALUES (?,?,?)",
                      (order_id, team, detail))
    return cur.lastrowid


def money(paise: int) -> str:
    """12499900 -> '₹1,24,999' (Indian digit grouping)."""
    rupees, rest = divmod(paise, 100)
    digits = str(rupees)
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    text = ",".join(groups + [tail])
    return f"₹{text}" + (f".{rest:02d}" if rest else "")
