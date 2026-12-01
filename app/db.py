"""SQLite 连接与建表。

金额（净资产、核销额、损失、回款、领款、流水金额）一律以十进制 TEXT 存任意精度整数，
避免有符号 64 位上溢；份额/比例仍以 ``n/d`` 文本存 Fraction 精确分数。
旧库（金额列声明为 INTEGER）在启动时于单个事务内原地迁移，数据卷可直接续用。
"""
from __future__ import annotations

import sqlite3

from flask import current_app, g

# 最新结构版本：金额列改为 TEXT（任意精度十进制整数）
SCHEMA_VERSION = 2

# 按顺序逐条执行；不用 executescript，便于把迁移包进一个原子事务
DDL_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS pool_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        nav TEXT NOT NULL,               -- 池净资产（入账即扣减，任意精度十进制整数）
        total_shares TEXT NOT NULL       -- 总份额，Fraction 精确分数
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS share_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id INTEGER NOT NULL REFERENCES accounts(id),
        delta TEXT NOT NULL,             -- 申购为正、赎回为负，精确分数
        balance_after TEXT NOT NULL,     -- 该户变动后份额
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS loans (
        loan_no TEXT PRIMARY KEY,
        writeoff_amount TEXT NOT NULL,   -- 任意精度十进制整数
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS loss_allocations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        loan_no TEXT NOT NULL REFERENCES loans(loan_no),
        account_id INTEGER NOT NULL REFERENCES accounts(id),
        loss TEXT NOT NULL,              -- 实际分摊损失（任意精度十进制整数）
        share_ratio TEXT NOT NULL,       -- 核销时持份比例 Fraction
        UNIQUE (loan_no, account_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS recoveries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        loan_no TEXT NOT NULL REFERENCES loans(loan_no),
        serial_no TEXT NOT NULL,         -- 流水号
        amount TEXT NOT NULL,            -- 任意精度十进制整数
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE (loan_no, serial_no)      -- 同一贷款同一流水只入一次
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS claims (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        loan_no TEXT NOT NULL REFERENCES loans(loan_no),
        account_id INTEGER NOT NULL REFERENCES accounts(id),
        amount TEXT NOT NULL,            -- 任意精度十进制整数
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE (loan_no, account_id)     -- 每案每户一条累计领款记录
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,              -- subscribe/redeem/writeoff/recovery/claim/reject
        ref TEXT NOT NULL,               -- 业务引用（贷款号/流水号/户号）
        amount TEXT,                     -- 任意精度十进制整数
        detail TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
)

# 金额列清单：用于识别旧版 INTEGER 声明并按 TEXT 重建
MONEY_COLUMNS = {
    "pool_state": ("nav",),
    "loans": ("writeoff_amount",),
    "loss_allocations": ("loss",),
    "recoveries": ("amount",),
    "claims": ("amount",),
    "ledger": ("amount",),
}

# 迁移时逐表原样搬移的列（新表结构下的列名）
COPY_COLUMNS = {
    "pool_state": ("id", "nav", "total_shares"),
    "loans": ("loan_no", "writeoff_amount", "created_at"),
    "loss_allocations": ("id", "loan_no", "account_id", "loss", "share_ratio"),
    "recoveries": ("id", "loan_no", "serial_no", "amount", "created_at"),
    "claims": ("id", "loan_no", "account_id", "amount", "created_at"),
    "ledger": ("id", "kind", "ref", "amount", "detail", "created_at"),
}


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(
            current_app.config["DATABASE"],
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        g.db = conn
    return g.db


def close_db(exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _table_exists(db: sqlite3.Connection, table: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def _column_types(db: sqlite3.Connection, table: str) -> dict[str, str]:
    rows = db.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {row["name"]: (row["type"] or "").upper() for row in rows}


def _has_legacy_money_columns(db: sqlite3.Connection, table: str) -> bool:
    """该表存在且金额列不在 TEXT 亲和性下 -> 需要迁移。"""
    if not _table_exists(db, table):
        return False
    types = _column_types(db, table)
    for column in MONEY_COLUMNS[table]:
        declared = types.get(column)
        if declared is not None and "TEXT" not in declared and "CLOB" not in declared:
            return True
    return False


def _needs_migration(db: sqlite3.Connection) -> bool:
    return any(
        _has_legacy_money_columns(db, table)
        or _table_exists(db, f"{table}__legacy")
        for table in MONEY_COLUMNS
    )


def _create_schema(db: sqlite3.Connection) -> None:
    for statement in DDL_STATEMENTS:
        db.execute(statement)


def _migrate_money_columns(db: sqlite3.Connection) -> None:
    """把旧版 INTEGER 金额列原地重建为 TEXT，逐列搬移，保留全部旧账。

    整个过程（改名 -> 建新表 -> 搬移 -> 删旧表）在单个事务内完成：
    任一环节中断都会由 SQLite 整体回滚，不会出现半迁移或丢账。
    """
    db.execute("BEGIN IMMEDIATE")
    try:
        renamed = []
        for table in MONEY_COLUMNS:
            legacy = f"{table}__legacy"
            if _table_exists(db, legacy):
                if not _table_exists(db, table):
                    # 旧表已改名但新表尚未建立：legacy 是唯一数据源，续做迁移
                    renamed.append(table)
                    continue
                # 在线表还在：legacy 是残留副本，以在线表为准
                db.execute(f'DROP TABLE "{legacy}"')
            if _has_legacy_money_columns(db, table):
                db.execute(f'ALTER TABLE "{table}" RENAME TO "{legacy}"')
                renamed.append(table)

        _create_schema(db)

        for table in renamed:
            legacy = f"{table}__legacy"
            columns = ", ".join(f'"{c}"' for c in COPY_COLUMNS[table])
            # 目标列的 TEXT 亲和性把旧 INTEGER 精确转成十进制文本
            db.execute(
                f'INSERT INTO "{table}" ({columns}) '
                f'SELECT {columns} FROM "{legacy}"'
            )
            db.execute(f'DROP TABLE "{legacy}"')
        db.commit()
    except Exception:
        db.rollback()
        raise


def init_db() -> None:
    db = get_db()
    db.execute("PRAGMA journal_mode = WAL")
    try:
        db.execute("PRAGMA foreign_keys = OFF")
        if _needs_migration(db):
            db.execute("PRAGMA legacy_alter_table = ON")
            try:
                _migrate_money_columns(db)
            finally:
                db.execute("PRAGMA legacy_alter_table = OFF")
        else:
            db.execute("BEGIN IMMEDIATE")
            try:
                _create_schema(db)
                db.commit()
            except Exception:
                db.rollback()
                raise
    finally:
        db.execute("PRAGMA foreign_keys = ON")

    db.execute("BEGIN IMMEDIATE")
    try:
        # 空库初始化池状态；已有账目则保留原值
        db.execute(
            "INSERT OR IGNORE INTO pool_state (id, nav, total_shares) VALUES (1, '0', '0')"
        )
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        db.commit()
    except Exception:
        db.rollback()
        raise
