"""SQLite 连接与建表（所有金额、份额均以精确分数/整数存 TEXT/INTEGER）。"""
from __future__ import annotations

import sqlite3

from flask import current_app, g

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS pool_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    nav INTEGER NOT NULL,                -- 池净资产（入账即扣减，整数）
    total_shares TEXT NOT NULL           -- 总份额，Fraction 精确分数
);
INSERT OR IGNORE INTO pool_state (id, nav, total_shares) VALUES (1, 0, '0');

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS share_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    delta TEXT NOT NULL,                 -- 申购为正、赎回为负，精确分数
    balance_after TEXT NOT NULL,         -- 该户变动后份额
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS loans (
    loan_no TEXT PRIMARY KEY,
    writeoff_amount INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS loss_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL REFERENCES loans(loan_no),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    loss INTEGER NOT NULL,               -- 实际分摊损失（整数）
    share_ratio TEXT NOT NULL,           -- 核销时持份比例 Fraction
    UNIQUE (loan_no, account_id)
);

CREATE TABLE IF NOT EXISTS recoveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL REFERENCES loans(loan_no),
    serial_no TEXT NOT NULL,             -- 流水号
    amount INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (loan_no, serial_no)          -- 同一贷款同一流水只入一次
);

CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL REFERENCES loans(loan_no),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    amount INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (loan_no, account_id)         -- 每案每户一条累计领款记录
);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                  -- subscribe/redeem/writeoff/recovery/claim/reject
    ref TEXT NOT NULL,                   -- 业务引用（贷款号/流水号/户号）
    amount INTEGER,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(
            current_app.config["DATABASE"],
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


def close_db(exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    get_db().executescript(SCHEMA)
