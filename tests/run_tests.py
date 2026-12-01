"""端到端核对脚本：服务层断言 + Flask HTTP 冒烟。

运行：python3 tests/run_tests.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app import services  # noqa: E402
from app.db import get_db  # noqa: E402
from app.sample import seed_sample  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
        print(f"  ✓ {name}: {got}")
    else:
        FAIL += 1
        print(f"  ✗ {name}: got={got!r}, want={want!r}")


def expect_error(name: str, fn, needle: str = ""):
    global PASS, FAIL
    try:
        fn()
    except services.ServiceError as exc:
        if needle and needle not in str(exc):
            FAIL += 1
            print(f"  ✗ {name}: 报错但不含 {needle!r}，实际：{exc}")
        else:
            PASS += 1
            print(f"  ✓ {name}: 正确拒绝（{exc}）")
        return
    FAIL += 1
    print(f"  ✗ {name}: 未拒绝")


def fresh_app():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    app = create_app(database=tmp.name)
    return app, tmp.name


LEGACY_SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE pool_state (id INTEGER PRIMARY KEY CHECK (id = 1),
    nav INTEGER NOT NULL, total_shares TEXT NOT NULL);
CREATE TABLE accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE share_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id), delta TEXT NOT NULL,
    balance_after TEXT NOT NULL, reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE loans (loan_no TEXT PRIMARY KEY, writeoff_amount INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE loss_allocations (id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL REFERENCES loans(loan_no),
    account_id INTEGER NOT NULL REFERENCES accounts(id), loss INTEGER NOT NULL,
    share_ratio TEXT NOT NULL, UNIQUE (loan_no, account_id));
CREATE TABLE recoveries (id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL REFERENCES loans(loan_no), serial_no TEXT NOT NULL,
    amount INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (loan_no, serial_no));
CREATE TABLE claims (id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL REFERENCES loans(loan_no),
    account_id INTEGER NOT NULL REFERENCES accounts(id), amount INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')), UNIQUE (loan_no, account_id));
CREATE TABLE ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
    ref TEXT NOT NULL, amount INTEGER, detail TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')));
"""


def make_legacy_db() -> str:
    """构造旧版（金额列 INTEGER）库：样例初始账 + 一笔已领 5 的旧账。"""
    import sqlite3

    path = os.path.join(tempfile.mkdtemp(), "pool.db")
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.execute("INSERT INTO pool_state VALUES (1, 150, '300')")
    for name in ("Alice", "Bob", "Carol"):
        conn.execute("INSERT INTO accounts (name) VALUES (?)", (name,))
    for account_id in (1, 2, 3):
        conn.execute(
            "INSERT INTO share_ledger (account_id, delta, balance_after, reason) "
            "VALUES (?, '100', '100', 'subscribe')", (account_id,),
        )
    conn.execute("INSERT INTO loans VALUES ('L-1001', 100, datetime('now'))")
    conn.execute("INSERT INTO loans VALUES ('L-1002', 50, datetime('now'))")
    for account_id, loss, ratio in ((1, 34, "1/3"), (2, 33, "1/3"), (3, 33, "1/3")):
        conn.execute(
            "INSERT INTO loss_allocations (loan_no, account_id, loss, share_ratio) "
            "VALUES ('L-1001', ?, ?, ?)", (account_id, loss, ratio),
        )
    for account_id, loss, ratio in ((1, 17, "1/3"), (2, 17, "1/3"), (3, 16, "1/3")):
        conn.execute(
            "INSERT INTO loss_allocations (loan_no, account_id, loss, share_ratio) "
            "VALUES ('L-1002', ?, ?, ?)", (account_id, loss, ratio),
        )
    conn.execute(
        "INSERT INTO recoveries (loan_no, serial_no, amount) VALUES ('L-1001', 'R-001', 20)"
    )
    conn.execute(
        "INSERT INTO claims (loan_no, account_id, amount) VALUES ('L-1001', 1, 5)"
    )
    conn.execute(
        "INSERT INTO ledger (kind, ref, amount, detail) "
        "VALUES ('writeoff', 'L-1001', 100, '旧流水')"
    )
    conn.commit()
    conn.close()
    return path


def main() -> int:
    global PASS
    app, db_path = fresh_app()
    with app.app_context():
        db = get_db()
        seed_sample(db)

        print("== 1. 合成样例初始状态 ==")
        state = services.get_state(db)
        check("样例 NAV = 300-100-50 = 150", state["nav"], 150)
        check("样例总份额 300", state["total_shares"], Fraction(300))
        nps = services.nav_per_share(state)
        check("每份净值 1/2", nps, Fraction(1, 2))
        for acc_id, expected in [(1, 34), (2, 33), (3, 33)]:
            info = services.entitlement(db, "L-1001", acc_id)
            check(f"L-1001 户{acc_id} 首次应领 floor(20/3)=6 扣已领0",
                  info["claimable"], 6)
            check(f"L-1001 户{acc_id} 原损失", info["loss"], expected)

        print("== 2. 分次回款之间做申赎（题目指定场景） ==")
        # 回款之间：新户按当前净值 1/2 申购 100 -> 份额 200
        msg = services.subscribe(db, "Dave", 100)
        check("Dave 申购获 200 份", "200" in msg, True)
        state = services.get_state(db)
        check("申购后 NAV", state["nav"], 250)
        check("申购后总份额", state["total_shares"], Fraction(500))
        check("申购后净值仍为 1/2", services.nav_per_share(state), Fraction(1, 2))
        dave_shares = services.share_balance(db, 1) if False else services.share_balance(db, 4)
        check("Dave 份额", dave_shares, Fraction(200))

        # Alice 按当前净值赎回 50 -> 注销 100 份
        services.redeem(db, 1, 50)
        state = services.get_state(db)
        check("赎回后 NAV", state["nav"], 200)
        check("Alice 剩余份额", services.share_balance(db, 1), Fraction(0))
        check("赎回后总份额", state["total_shares"], Fraction(400))
        check("赎回后净值仍 1/2", services.nav_per_share(state), Fraction(1, 2))

        print("== 3. 领款：尾差留案，退池照领，新户不分旧款 ==")
        check("Dave(新户) 对 L-1001 无资格", services.entitlement(db, "L-1001", 4), None)
        expect_error("Dave 领旧款被拒", lambda: services.claim(db, "L-1001", 4), "无分摊损失")
        # Alice 已退池仍可领
        services.claim(db, "L-1001", 1)
        info = services.entitlement(db, "L-1001", 1)
        check("Alice 领后应领清零", info["claimable"], 0)
        check("Alice 累计已领", info["claimed"], 6)
        expect_error("重复领款被拒（尾差留案）", lambda: services.claim(db, "L-1001", 1),
                     "暂无可领")

        print("== 4. 第二次回款后尾差释放 ==")
        ok, msg = services.add_recovery(db, "L-1001", "R-002", 40)
        check("R-002 入账", ok, True)
        # 累计 60：Alice 原损 34 -> floor(20.4)=20，已领 6，应补 14；
        # Bob/Carol 原损 33 -> floor(19.8)=19，尾差留案
        check("Alice 应领 20-6=14", services.entitlement(db, "L-1001", 1)["claimable"], 14)
        check("Bob 应领 floor(19.8)=19", services.entitlement(db, "L-1001", 2)["claimable"], 19)
        check("Carol 应领 floor(19.8)=19", services.entitlement(db, "L-1001", 3)["claimable"], 19)
        loan = next(x for x in services.loan_rows(db) if x["loan_no"] == "L-1001")
        # 代管未领 = 累计 60 - Alice 已领 6 = 54（含 floor 尾差 2 + 未领 46）
        check("代管未领 = 60-6 = 54", loan["custody_left"], 54)
        # 池净值不受回款影响
        check("回款后 NAV 不变", services.get_state(db)["nav"], 200)

        print("== 5. 回款幂等与退回规则 ==")
        # 同流水同内容重送：幂等，不二次入账
        ok2, msg2 = services.add_recovery(db, "L-1001", "R-002", 40)
        check("同流水重送返回幂等提示", "只入一次" in msg2, True)
        recovered = db.execute(
            "SELECT SUM(amount) AS s FROM recoveries WHERE loan_no='L-1001'"
        ).fetchone()["s"]
        check("累计回款仍为 60", recovered, 60)
        # 同流水改金额：退回
        expect_error("同流水改金额退回",
                     lambda: services.add_recovery(db, "L-1001", "R-002", 41),
                     "内容变更")
        # 累计超核销额：退回（再送 41 -> 60+41=101 > 100）
        expect_error("累计超核销额退回",
                     lambda: services.add_recovery(db, "L-1001", "R-003", 41),
                     "超过核销额")
        # 边界：送 40 恰好补齐 100，可入账
        ok3, _ = services.add_recovery(db, "L-1001", "R-003", 40)
        check("累计恰好等于核销额可入账", ok3, True)
        expect_error("此后任意回款退回",
                     lambda: services.add_recovery(db, "L-1001", "R-004", 1),
                     "超过核销额")
        # 未核销贷款回款被拒
        expect_error("未核销贷款回款被拒",
                     lambda: services.add_recovery(db, "L-9999", "R-1", 1),
                     "尚未核销")
        # 服务层直调的拒单经 HTTP 路由才会留 reject 账，留到第 11 节统一核对

        print("== 6. 核销规则 ==")
        expect_error("重复核销被拒", lambda: services.writeoff(db, "L-1001", 1), "只能核销一次")
        expect_error("非正整数被拒", lambda: services.writeoff(db, "L-2001", 0), "正整数")
        expect_error("非数字被拒", lambda: services.writeoff(db, "L-2001", "abc"), "正整数")
        expect_error("金额 >= NAV 被拒", lambda: services.writeoff(db, "L-2001", 200),
                     "小于池净资产")
        # 正常新核销 100：当前持份 Bob100/Carol100/Dave200，总 400
        services.writeoff(db, "L-2001", 100)
        check("核销后 NAV 扣减", services.get_state(db)["nav"], 100)
        loan = next(x for x in services.loan_rows(db) if x["loan_no"] == "L-2001")
        losses = {a["account_id"]: a["loss"] for a in loan["allocations"]}
        # Bob/Carol 各 25，Dave 50（整除无尾差）
        check("Bob 摊 25", losses.get(2), 25)
        check("Carol 摊 25", losses.get(3), 25)
        check("Dave 摊 50", losses.get(4), 50)

        print("== 7. 分摊余数排序（同余数按户号升序） ==")
        # 构造同余数场景：3 户等额持份、核销 100（用全新空库，避免样例数据干扰）
        app2, path2 = fresh_app()
        with app2.app_context():
            db2 = get_db()
            db2.execute("DELETE FROM claims")
            db2.execute("DELETE FROM recoveries")
            db2.execute("DELETE FROM loss_allocations")
            db2.execute("DELETE FROM loans")
            db2.execute("DELETE FROM share_ledger")
            db2.execute("DELETE FROM ledger")
            db2.execute("DELETE FROM accounts")
            db2.execute("UPDATE pool_state SET nav = 0, total_shares = '0' WHERE id = 1")
            db2.commit()
            for name in ("X", "Y", "Z"):
                services.subscribe(db2, name, 100)
            services.writeoff(db2, "W-1", 100)
            loan2 = next(x for x in services.loan_rows(db2) if x["loan_no"] == "W-1")
            got = [(a["account_id"], a["loss"]) for a in loan2["allocations"]]
            check("33/34 尾差按户号升序补给前一户",
                  [(a["account_id"], a["loss"]) for a in loan2["allocations"]],
                  [(4, 34), (5, 33), (6, 33)])
            services.writeoff(db2, "W-2", 50)
            loan2 = next(x for x in services.loan_rows(db2) if x["loan_no"] == "W-2")
            check("16/17 同余数按户号升序",
                  [(a["account_id"], a["loss"]) for a in loan2["allocations"]],
                  [(4, 17), (5, 17), (6, 16)])
            # 不等份 + 余数不同的排序（直接用纯函数验证余数大者优先）
            alloc = services._allocate(10, [(1, Fraction(1)), (2, Fraction(2)),
                                            (3, Fraction(3))], Fraction(6))
            got = [(a["account_id"], a["loss"]) for a in alloc]
            # 精确 10/6=1.67, 20/6=3.33, 30/6=5；floor 1,3,5 和 9，余 1 给余数最大的户1(.67)
            check("余数大者优先补单位", got, [(1, 2), (2, 3), (3, 5)])

        print("== 8. 一键领取与尾差守恒 ==")
        before = services.loan_rows(db)
        total_claimable = sum(a["claimable"] for l in before for a in l["allocations"])
        services.claim_all(db, 2)  # Bob
        bob_left = sum(
            a["claimable"] for l in services.loan_rows(db)
            for a in l["allocations"] if a["account_id"] == 2
        )
        check("Bob 一键领取后应领清零", bob_left, 0)
        check("Bob 本次领走总额 > 0", total_claimable > 0, True)
        # 尾差守恒：各案 floor 之和 <= 累计回款
        for loan in services.loan_rows(db):
            gross_sum = sum(a["claimed"] for a in loan["allocations"])
            assert gross_sum <= loan["recovered"], loan["loan_no"]
        print("  ✓ 各案已领合计不超过累计回款（尾差留案守恒）")
        PASS += 1

        print("== 9. 赎回边界 ==")
        expect_error("超持份赎回被拒", lambda: services.redeem(db, 3, 10**9), "上限")
        expect_error("非正整数赎回被拒", lambda: services.redeem(db, 3, 0), "正整数")
        expect_error("不存在户被拒", lambda: services.redeem(db, 999, 1), "不存在")

        print("== 10. 空池规则：每单位资产换一份 ==")
        app3, path3 = fresh_app()
        with app3.app_context():
            db3 = get_db()
            for table in ("claims", "recoveries", "loss_allocations", "loans",
                          "share_ledger", "ledger", "accounts"):
                db3.execute(f"DELETE FROM {table}")
            db3.execute("UPDATE pool_state SET nav = 0, total_shares = '0' WHERE id = 1")
            db3.commit()
            # 清空后 AUTOINCREMENT 不重置，先取真实户号
            services.subscribe(db3, "Solo", 7)
            solo_id = db3.execute(
                "SELECT id FROM accounts WHERE name='Solo'"
            ).fetchone()["id"]
            check("空池首笔 7 资产 = 7 份",
                  services.share_balance(db3, solo_id), Fraction(7))
            check("空池净值 1", services.nav_per_share(services.get_state(db3)),
                  Fraction(1))

        print("== 11. HTTP 冒烟（PRG + 页面数据） ==")
        client = app.test_client()
        resp = client.get("/")
        check("首页 200", resp.status_code, 200)
        check("首页含 NAV 文案", "池净资产".encode() in resp.data, True)
        resp = client.post("/writeoff", data={"loan_no": "L-WEB", "amount": "10"},
                           follow_redirects=True)
        check("HTTP 核销 200", resp.status_code, 200)
        check("页面出现新贷款号", b"L-WEB" in resp.data, True)
        resp = client.post("/recoveries",
                           data={"loan_no": "L-WEB", "serial_no": "W1", "amount": "999"},
                           follow_redirects=True)
        check("HTTP 超额回款被拒并提示", "超过核销额".encode() in resp.data, True)
        reject_count = db.execute(
            "SELECT COUNT(*) AS c FROM ledger WHERE kind='reject'"
        ).fetchone()["c"]
        check("HTTP 拒单已写入 ledger（reject 流水）", reject_count >= 1, True)
        reject_detail = db.execute(
            "SELECT detail FROM ledger WHERE kind='reject' ORDER BY id DESC LIMIT 1"
        ).fetchone()["detail"]
        check("拒单说明保留原因", "超过核销额" in reject_detail, True)
        resp = client.post("/recoveries",
                           data={"loan_no": "L-WEB", "serial_no": "W1", "amount": "5"},
                           follow_redirects=True)
        check("HTTP 正常回款入账", b"W1" in resp.data, True)
        resp = client.post("/recoveries",
                           data={"loan_no": "L-WEB", "serial_no": "W1", "amount": "5"},
                           follow_redirects=True)
        check("HTTP 重送幂等提示", "只入一次".encode() in resp.data, True)
        resp = client.post("/subscribe", data={"name": "WebUser", "amount": "10"},
                           follow_redirects=True)
        check("HTTP 申购成功", "WebUser".encode() in resp.data, True)
        resp = client.post("/admin/reset", follow_redirects=True)
        check("HTTP 重置样例", resp.status_code, 200)
        check("重置后回到样例 NAV=150",
              services.get_state(get_db())["nav"], 150)

        print("== 12. 跨 int64 上限：18 位小数代币最小单位申购/核销/回款/领款 ==")
        UNIT = 10**18
        LIMIT = 2**63 - 1
        # 样例 NAV=150、总份额 300（净值 1/2）；两笔约 5 枚（5e18 最小单位）
        services.subscribe(db, "Big1", 5 * UNIT)
        state = services.get_state(db)
        check("第一笔 NAV 精确（仍在 int64 内）",
              state["nav"] == 150 + 5 * UNIT, True)
        # 第二笔曾因 pool_state.nav INTEGER 溢出而报错
        services.subscribe(db, "Big1", 5 * UNIT)
        state = services.get_state(db)
        check("第二笔 5e18 后 NAV 超 int64 且精确",
              state["nav"] == 150 + 10 * UNIT and state["nav"] > LIMIT, True)
        check("第二笔后总份额精确（净值仍 1/2）",
              services.get_state(db)["total_shares"],
              Fraction(300 + 20 * UNIT))
        check("每份净值仍 1/2", services.nav_per_share(state), Fraction(1, 2))
        big_id = db.execute("SELECT id FROM accounts WHERE name='Big1'").fetchone()["id"]
        check("Big1 份额精确", services.share_balance(db, big_id),
              Fraction(20 * UNIT))

        # 核销一笔本金 5e18：按持份比例分摊，合计必须精确等于核销额
        services.writeoff(db, "L-BIG", 5 * UNIT)
        state = services.get_state(db)
        check("大额核销后 NAV 精确", state["nav"], 150 + 5 * UNIT)
        loan = next(x for x in services.loan_rows(db) if x["loan_no"] == "L-BIG")
        check("大额核销额精确", loan["writeoff_amount"], 5 * UNIT)
        check("大额分摊合计等于核销额",
              sum(a["loss"] for a in loan["allocations"]), 5 * UNIT)

        # 分次回款：每笔单独也很大，累计以核销额为限
        ok, _ = services.add_recovery(db, "L-BIG", "BR-1", 3 * UNIT)
        check("大额首笔回款入账", ok, True)
        ok, _ = services.add_recovery(db, "L-BIG", "BR-2", 2 * UNIT)
        check("大额第二笔回款入账", ok, True)
        expect_error("大额累计超核销额退回",
                     lambda: services.add_recovery(db, "L-BIG", "BR-3", 1),
                     "超过核销额")
        # 重送同流水同金额只入一次；差一个单位退回
        ok, msg = services.add_recovery(db, "L-BIG", "BR-2", 2 * UNIT)
        check("大额同流水重送幂等", ok, False)
        expect_error("大额同流水差一单位退回",
                     lambda: services.add_recovery(db, "L-BIG", "BR-2", 2 * UNIT + 1),
                     "内容变更")
        db_recovered = sum(
            int(r["amount"]) for r in db.execute(
                "SELECT amount FROM recoveries WHERE loan_no='L-BIG'").fetchall()
        )
        check("大额回款累计仍为核销额", db_recovered, 5 * UNIT)

        # 领款：按原损失占比，扣已领；领完代管余额只剩整数尾差
        big_alloc = {a["account_id"]: a for a in loan["allocations"]}
        for acc_id, alloc in big_alloc.items():
            before_claim = services.entitlement(db, "L-BIG", acc_id)
            check(f"大额应领户{acc_id} = floor(回款×占比)",
                  before_claim["claimable"],
                  (5 * UNIT * Fraction(alloc["loss"], 5 * UNIT)).numerator
                  // (5 * UNIT * Fraction(alloc["loss"], 5 * UNIT)).denominator)
        for acc_id in big_alloc:
            services.claim(db, "L-BIG", acc_id)
        loan = next(x for x in services.loan_rows(db) if x["loan_no"] == "L-BIG")
        check("大额领款后应领全清零",
              sum(a["claimable"] for a in loan["allocations"]), 0)
        check("大额领款后代管仅剩尾差（小于户数）",
              0 <= loan["custody_left"] < len(loan["allocations"]), True)
        check("大额代管余额精确 = 回款 - 已领",
              loan["custody_left"],
              5 * UNIT - sum(a["claimed"] for a in loan["allocations"]))

        # 页面准确展示超大数值
        home = client.get("/")
        page = home.data.decode()
        check("页面显示大额回款", str(5 * UNIT) in page, True)
        check("页面显示大额代管余额", str(loan["custody_left"]) in page, True)
        check("页面显示大额已领", str(loan["allocations"][0]["claimed"]) in page, True)

        print("== 13. 旧版 INTEGER 库自动迁移 + 重启续用 ==")
        legacy_path = make_legacy_db()
        app_legacy = create_app(database=legacy_path)
        with app_legacy.app_context():
            ldb = get_db()
            types = {r["name"]: r["type"].upper()
                     for r in ldb.execute("PRAGMA table_info(loans)")}
            check("旧库金额列迁移为 TEXT", types["writeoff_amount"], "TEXT")
            check("迁移保留旧 NAV", services.get_state(ldb)["nav"], 150)
            check("迁移保留旧总份额",
                  services.get_state(ldb)["total_shares"], Fraction(300))
            old_loan = next(x for x in services.loan_rows(ldb)
                            if x["loan_no"] == "L-1001")
            check("迁移保留旧回款", old_loan["recovered"], 20)
            check("迁移保留旧已领",
                  {a["account_id"]: a["claimed"] for a in old_loan["allocations"]},
                  {1: 5, 2: 0, 3: 0})
            check("旧案可继续领款",
                  services.claim(ldb, "L-1001", 2) != "", True)
            check("旧案领后应领清零",
                  services.entitlement(ldb, "L-1001", 2)["claimable"], 0)
            # 跨上限续写仍然精确
            services.subscribe(ldb, "LegacyBig", 5 * UNIT)
            services.subscribe(ldb, "LegacyBig", 5 * UNIT)
            check("迁移后跨上限申购精确",
                  services.get_state(ldb)["nav"], 150 + 10 * UNIT)
        # 模拟重启：关连接后再建应用，账目与结构保持
        app_legacy2 = create_app(database=legacy_path)
        with app_legacy2.app_context():
            ldb = get_db()
            check("重启后 NAV 保持", services.get_state(ldb)["nav"],
                  150 + 10 * UNIT)
            check("重启后旧案可查", any(
                x["loan_no"] == "L-1001" for x in services.loan_rows(ldb)), True)
            check("重启后旧案仍可领款", services.entitlement(
                ldb, "L-1001", 3)["claimable"], 6)
        os.unlink(legacy_path)

    for p in (db_path,):
        try:
            os.unlink(p)
        except OSError:
            pass

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
