"""内置合成样例：3 户各 100 建池；两笔核销（含同余数按户号升序补单位）；一笔回款待领。"""
from __future__ import annotations

import sqlite3

from . import services

SAMPLE_ACCOUNTS = ["Alice", "Bob", "Carol"]


def seed_sample(db: sqlite3.Connection) -> None:
    if db.execute("SELECT COUNT(*) AS c FROM accounts").fetchone()["c"] > 0:
        return
    # 建池：3 户各 100，空池每单位资产一份 -> 各 100 份，NAV=300
    for name in SAMPLE_ACCOUNTS:
        services.subscribe(db, name, 100)
    # L-1001 核销 100：各户 1/3，floor=33，同余数 1/3，按户号升序各补一单位
    services.writeoff(db, "L-1001", 100)
    # L-1002 核销 50：各户 16、17、17（余数同为 1/3，户号升序补单位）
    services.writeoff(db, "L-1002", 50)
    # L-1001 首笔回款 20：可领 floor(20/3)=6/户，尾差 2 留案
    services.add_recovery(db, "L-1001", "R-001", 20)
