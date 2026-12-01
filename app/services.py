"""业务逻辑：申赎、核销分摊、回款、领款。全部金额整数、份额/比例用 Fraction。"""
from __future__ import annotations

import re
import sqlite3
import threading
from fractions import Fraction

from .fractions import frac_to_text, text_to_frac

write_lock = threading.RLock()

_DIGITS = re.compile(r"^[0-9]+$")


class ServiceError(Exception):
    """业务校验失败（调用方负责 flash + 记拒单流水）。"""


def _pos_int(raw: str | int, label: str) -> int:
    if isinstance(raw, int):
        value = raw
    else:
        if raw is None or not _DIGITS.match(str(raw).strip()):
            raise ServiceError(f"{label}必须是正整数")
        try:
            value = int(str(raw).strip())
        except ValueError:
            # 超出 Python 十进制转换上限等极端输入，按非法金额拒单
            raise ServiceError(f"{label}必须是正整数（数值过大）") from None
    if value <= 0:
        raise ServiceError(f"{label}必须是正整数")
    return value


def _money_text(value: int) -> str:
    """金额入库一律十进制 TEXT，任意精度，不受有符号 64 位限制。"""
    return str(int(value))


def _money(raw) -> int:
    """读出金额文本 / 旧库整数，返回任意精度 int；NULL 视为 0。"""
    if raw is None:
        return 0
    return int(str(raw).strip())


def _nonempty(raw: str, label: str) -> str:
    value = (raw or "").strip()
    if not value:
        raise ServiceError(f"{label}不能为空")
    return value


# ---------- 基础读取 ----------

def _sum_recoveries(db: sqlite3.Connection, loan_no: str) -> int:
    """SQLite SUM 会把 TEXT 金额转成浮点/64 位，故在 Python 侧做任意精度求和。"""
    rows = db.execute(
        "SELECT amount FROM recoveries WHERE loan_no = ?", (loan_no,)
    ).fetchall()
    return sum((_money(row["amount"]) for row in rows), 0)


def get_state(db: sqlite3.Connection) -> dict:
    row = db.execute("SELECT nav, total_shares FROM pool_state WHERE id = 1").fetchone()
    return {"nav": _money(row["nav"]), "total_shares": text_to_frac(row["total_shares"])}


def _save_state(db: sqlite3.Connection, nav: int, total_shares: Fraction) -> None:
    db.execute(
        "UPDATE pool_state SET nav = ?, total_shares = ? WHERE id = 1",
        (_money_text(nav), frac_to_text(total_shares)),
    )


def nav_per_share(state: dict) -> Fraction | None:
    if state["total_shares"] <= 0:
        return None
    return Fraction(state["nav"], 1) / state["total_shares"]


def share_balance(db: sqlite3.Connection, account_id: int) -> Fraction:
    row = db.execute(
        "SELECT COALESCE((SELECT balance_after FROM share_ledger "
        "WHERE account_id = ? ORDER BY id DESC LIMIT 1), '0') AS b",
        (account_id,),
    ).fetchone()
    return text_to_frac(row["b"])


def get_account(db: sqlite3.Connection, account_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()


def _get_or_create_account(db: sqlite3.Connection, name: str) -> int:
    name = _nonempty(name, "户名")
    row = db.execute("SELECT id FROM accounts WHERE name = ?", (name,)).fetchone()
    if row:
        return row["id"]
    cur = db.execute("INSERT INTO accounts (name) VALUES (?)", (name,))
    return cur.lastrowid


def _log(db: sqlite3.Connection, kind: str, ref: str, detail: str,
         amount: int | None = None) -> None:
    db.execute(
        "INSERT INTO ledger (kind, ref, amount, detail) VALUES (?, ?, ?, ?)",
        (kind, ref, None if amount is None else _money_text(amount), detail),
    )


def log_rejection(db: sqlite3.Connection, ref: str, detail: str) -> None:
    """校验失败的拒单也要留账：独立事务，不影响账面。"""
    with write_lock:
        db.execute(
            "INSERT INTO ledger (kind, ref, amount, detail) VALUES ('reject', ?, NULL, ?)",
            (ref, detail),
        )
        db.commit()


# ---------- 申购 / 赎回 ----------

def subscribe(db: sqlite3.Connection, name: str, amount_raw: str | int) -> str:
    amount = _pos_int(amount_raw, "申购金额")
    name = _nonempty(name, "户名")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            state = get_state(db)
            account_id = _get_or_create_account(db, name)
            if state["total_shares"] <= 0:
                # 空池：每单位资产换一份
                shares = Fraction(amount)
            else:
                if state["nav"] <= 0:
                    # 理论不可达：核销额严格小于 NAV，NAV 恒为正
                    raise ServiceError("池净资产为零且仍有存量份额，无法按净值定价申购")
                shares = Fraction(amount) * state["total_shares"] / Fraction(state["nav"])
            new_total = state["total_shares"] + shares
            new_nav = state["nav"] + amount
            balance = share_balance(db, account_id) + shares
            db.execute(
                "INSERT INTO share_ledger (account_id, delta, balance_after, reason) "
                "VALUES (?, ?, ?, 'subscribe')",
                (account_id, frac_to_text(shares), frac_to_text(balance)),
            )
            _save_state(db, new_nav, new_total)
            _log(db, "subscribe", f"account:{account_id}",
                 f"{name} 申购 {amount}，获份额 {frac_to_text(shares)}", amount)
            db.commit()
            return f"申购成功：{name} 投入 {amount}，获份额 {frac_to_text(shares)}"
        except Exception:
            db.rollback()
            raise


def redeem(db: sqlite3.Connection, account_id_raw: str | int, amount_raw: str | int) -> str:
    amount = _pos_int(amount_raw, "赎回金额")
    account_id = _pos_int(account_id_raw, "户号")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            account = get_account(db, account_id)
            if account is None:
                raise ServiceError(f"户号 {account_id} 不存在")
            state = get_state(db)
            nps = nav_per_share(state)
            if nps is None:
                raise ServiceError("池内无份额，无可赎回")
            shares = share_balance(db, account_id)
            if shares <= 0:
                raise ServiceError("该户当前无份额")
            account_value = shares * nps
            max_amount = account_value.numerator // account_value.denominator
            if amount > max_amount:
                raise ServiceError(
                    f"赎回金额超过该户可赎整数上限 {max_amount}（账户净值 {account_value}）"
                )
            if amount > state["nav"]:
                raise ServiceError("赎回金额超过池净资产")
            burned = Fraction(amount) / nps
            if burned > shares:
                raise ServiceError("赎回份额超过持有份额")
            new_total = state["total_shares"] - burned
            new_nav = state["nav"] - amount
            balance = shares - burned
            db.execute(
                "INSERT INTO share_ledger (account_id, delta, balance_after, reason) "
                "VALUES (?, ?, ?, 'redeem')",
                (account_id, frac_to_text(-burned), frac_to_text(balance)),
            )
            _save_state(db, new_nav, new_total)
            _log(db, "redeem", f"account:{account_id}",
                 f"{account['name']} 赎回 {amount}，注销份额 {frac_to_text(burned)}",
                 amount)
            db.commit()
            return f"赎回成功：{account['name']} 取回 {amount}，注销份额 {frac_to_text(burned)}"
        except Exception:
            db.rollback()
            raise


# ---------- 核销与损失分摊 ----------

def _allocate(writeoff: int, holders: list[tuple[int, Fraction]],
              total_shares: Fraction) -> list[dict]:
    """按持份比例分摊：先向下取整，余数按余数从大到小、同余数按户号升序各补一单位。"""
    raw = []
    for account_id, shares in holders:
        ratio = shares / total_shares
        exact = Fraction(writeoff) * ratio
        floor_loss = exact.numerator // exact.denominator
        remainder = exact - floor_loss
        raw.append({
            "account_id": account_id,
            "ratio": ratio,
            "exact": exact,
            "loss": floor_loss,
            "remainder": remainder,
        })
    allocated = sum(item["loss"] for item in raw)
    leftover = writeoff - allocated
    # 余数大的优先；同余数户号升序
    ordered = sorted(raw, key=lambda item: (-item["remainder"], item["account_id"]))
    for item in ordered[:leftover]:
        item["loss"] += 1
    assert sum(item["loss"] for item in raw) == writeoff
    return raw


def writeoff(db: sqlite3.Connection, loan_no_raw: str, amount_raw: str | int) -> str:
    loan_no = _nonempty(loan_no_raw, "贷款号")
    amount = _pos_int(amount_raw, "核销金额")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("SELECT 1 FROM loans WHERE loan_no = ?", (loan_no,)).fetchone():
                raise ServiceError(f"贷款 {loan_no} 已核销，每笔只能核销一次")
            state = get_state(db)
            if amount >= state["nav"]:
                raise ServiceError(
                    f"核销金额必须小于池净资产（当前净资产 {state['nav']}）"
                )
            holders_rows = db.execute(
                "SELECT a.id AS id, "
                "  (SELECT balance_after FROM share_ledger s WHERE s.account_id = a.id "
                "   ORDER BY s.id DESC LIMIT 1) AS bal "
                "FROM accounts a"
            ).fetchall()
            holders = [
                (r["id"], text_to_frac(r["bal"]))
                for r in holders_rows
                if r["bal"] is not None and text_to_frac(r["bal"]) > 0
            ]
            if not holders:
                raise ServiceError("池内无持份户，无法分摊核销损失")
            allocations = _allocate(amount, holders, state["total_shares"])
            db.execute(
                "INSERT INTO loans (loan_no, writeoff_amount) VALUES (?, ?)",
                (loan_no, _money_text(amount)),
            )
            for item in allocations:
                db.execute(
                    "INSERT INTO loss_allocations (loan_no, account_id, loss, share_ratio) "
                    "VALUES (?, ?, ?, ?)",
                    (loan_no, item["account_id"], _money_text(item["loss"]),
                     frac_to_text(item["ratio"])),
                )
            _save_state(db, state["nav"] - amount, state["total_shares"])
            detail = "，".join(
                f"户{item['account_id']}摊 {item['loss']}" for item in allocations
            )
            _log(db, "writeoff", loan_no,
                 f"核销 {amount}（净资产 {state['nav']} -> {state['nav'] - amount}）：{detail}",
                 amount)
            db.commit()
            return f"核销成功：贷款 {loan_no} 金额 {amount}，{detail}"
        except Exception:
            db.rollback()
            raise


# ---------- 回款（追回款单独入账，不计净值） ----------

def add_recovery(db: sqlite3.Connection, loan_no_raw: str, serial_raw: str,
                 amount_raw: str | int) -> tuple[bool, str]:
    """返回 (是否入账, 消息)。重复流水是幂等忽略而非错误。"""
    loan_no = _nonempty(loan_no_raw, "贷款号")
    serial_no = _nonempty(serial_raw, "流水号")
    amount = _pos_int(amount_raw, "回款金额")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            loan = db.execute(
                "SELECT writeoff_amount FROM loans WHERE loan_no = ?", (loan_no,)
            ).fetchone()
            if loan is None:
                raise ServiceError(f"贷款 {loan_no} 尚未核销，不能登记回款")
            writeoff_amount = _money(loan["writeoff_amount"])
            dup = db.execute(
                "SELECT amount FROM recoveries WHERE loan_no = ? AND serial_no = ?",
                (loan_no, serial_no),
            ).fetchone()
            if dup is not None:
                dup_amount = _money(dup["amount"])
                if dup_amount == amount:
                    # 同流水同内容重送：幂等，不二次入账、不记拒单
                    db.rollback()
                    return False, (
                        f"流水 {serial_no} 已登记且金额相同，重复报送只入一次，账面照旧"
                    )
                raise ServiceError(
                    f"流水 {serial_no} 已登记金额 {dup_amount}，"
                    "报送内容变更，整笔退回，账面照旧"
                )
            recovered = _sum_recoveries(db, loan_no)
            if recovered + amount > writeoff_amount:
                raise ServiceError(
                    f"累计回款 {recovered + amount} 将超过核销额 "
                    f"{writeoff_amount}，整笔退回，账面照旧"
                )
            db.execute(
                "INSERT INTO recoveries (loan_no, serial_no, amount) VALUES (?, ?, ?)",
                (loan_no, serial_no, _money_text(amount)),
            )
            _log(db, "recovery", f"{loan_no}/{serial_no}",
                 f"回款 {amount} 入追回款代管账（不计入池净值），"
                 f"本案累计 {recovered + amount}/{writeoff_amount}",
                 amount)
            db.commit()
            return True, (
                f"回款入账：贷款 {loan_no} 流水 {serial_no} 金额 {amount}，"
                f"本案累计 {recovered + amount}/{writeoff_amount}（代管，不计净值）"
            )
        except Exception:
            db.rollback()
            raise


# ---------- 领款 ----------

def _add_claim(db: sqlite3.Connection, loan_no: str, account_id: int, amount: int) -> None:
    """累加领款。金额为 TEXT，不能交给 SQL 的 +（会转浮点/64 位），在 Python 精确相加。"""
    row = db.execute(
        "SELECT amount FROM claims WHERE loan_no = ? AND account_id = ?",
        (loan_no, account_id),
    ).fetchone()
    if row is None:
        db.execute(
            "INSERT INTO claims (loan_no, account_id, amount) VALUES (?, ?, ?)",
            (loan_no, account_id, _money_text(amount)),
        )
    else:
        db.execute(
            "UPDATE claims SET amount = ? WHERE loan_no = ? AND account_id = ?",
            (_money_text(_money(row["amount"]) + amount), loan_no, account_id),
        )


def entitlement(db: sqlite3.Connection, loan_no: str, account_id: int) -> dict | None:
    row = db.execute(
        "SELECT la.loss, la.share_ratio, l.writeoff_amount, "
        "  COALESCE((SELECT amount FROM claims c WHERE c.loan_no = l.loan_no "
        "            AND c.account_id = ?), 0) AS claimed "
        "FROM loss_allocations la JOIN loans l ON l.loan_no = la.loan_no "
        "WHERE la.loan_no = ? AND la.account_id = ?",
        (account_id, loan_no, account_id),
    ).fetchone()
    if row is None:
        return None
    loss = _money(row["loss"])
    writeoff_amount = _money(row["writeoff_amount"])
    recovered = _sum_recoveries(db, loan_no)
    claimed = _money(row["claimed"])
    # 可领 = floor(累计回款 × 原损失占比) - 已领；尾差留在本案
    ratio = Fraction(loss, writeoff_amount)
    gross_exact = Fraction(recovered) * ratio
    gross = gross_exact.numerator // gross_exact.denominator
    claimable = gross - claimed
    return {
        "loss": loss,
        "ratio": text_to_frac(row["share_ratio"]),
        "recovered": recovered,
        "writeoff_amount": writeoff_amount,
        "claimed": claimed,
        "claimable": claimable,
    }


def claim(db: sqlite3.Connection, loan_no_raw: str, account_id_raw: str | int) -> str:
    loan_no = _nonempty(loan_no_raw, "贷款号")
    account_id = _pos_int(account_id_raw, "户号")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            account = get_account(db, account_id)
            if account is None:
                raise ServiceError(f"户号 {account_id} 不存在")
            info = entitlement(db, loan_no, account_id)
            if info is None:
                raise ServiceError(f"户 {account_id} 在贷款 {loan_no} 中无分摊损失，新份额不分旧款")
            if info["claimable"] <= 0:
                raise ServiceError("暂无可领金额（尾差留在本案，待后续回款）")
            amount = info["claimable"]
            _add_claim(db, loan_no, account_id, amount)
            _log(db, "claim", f"{loan_no}/account:{account_id}",
                 f"{account['name']} 领回 {amount}（本案累计已领 {info['claimed'] + amount}）",
                 amount)
            db.commit()
            return f"领款成功：{account['name']} 就贷款 {loan_no} 领回 {amount}"
        except Exception:
            db.rollback()
            raise


def claim_all(db: sqlite3.Connection, account_id_raw: str | int) -> str:
    account_id = _pos_int(account_id_raw, "户号")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            account = get_account(db, account_id)
            if account is None:
                raise ServiceError(f"户号 {account_id} 不存在")
            loans = [r["loan_no"] for r in db.execute(
                "SELECT loan_no FROM loss_allocations WHERE account_id = ? ORDER BY loan_no",
                (account_id,),
            ).fetchall()]
            paid_total = 0
            parts = []
            for loan_no in loans:
                info = entitlement(db, loan_no, account_id)
                if info and info["claimable"] > 0:
                    amount = info["claimable"]
                    _add_claim(db, loan_no, account_id, amount)
                    _log(db, "claim", f"{loan_no}/account:{account_id}",
                         f"{account['name']} 领回 {amount}（一键领取）", amount)
                    paid_total += amount
                    parts.append(f"{loan_no}: {amount}")
            if paid_total == 0:
                raise ServiceError("暂无可领金额（尾差留在本案，待后续回款）")
            db.commit()
            return f"一键领取成功，共 {paid_total}（" + "；".join(parts) + "）"
        except Exception:
            db.rollback()
            raise


# ---------- 看板查询 ----------

def account_rows(db: sqlite3.Connection) -> list[dict]:
    state = get_state(db)
    nps = nav_per_share(state)
    rows = db.execute(
        "SELECT a.id, a.name, a.created_at, "
        "  COALESCE((SELECT balance_after FROM share_ledger s WHERE s.account_id = a.id "
        "            ORDER BY s.id DESC LIMIT 1), '0') AS bal "
        "FROM accounts a ORDER BY a.id"
    ).fetchall()
    result = []
    for r in rows:
        shares = text_to_frac(r["bal"])
        if nps is not None and shares > 0:
            value = shares * nps
            value_text = f"{frac_to_text(value)} ≈ {value.numerator // value.denominator}（可取整上限）"
        else:
            value = Fraction(0)
            value_text = "0"
        result.append({
            "id": r["id"], "name": r["name"], "shares": shares,
            "value": value, "value_text": value_text,
            "created_at": r["created_at"],
        })
    return result


def loan_rows(db: sqlite3.Connection) -> list[dict]:
    loans = db.execute(
        "SELECT loan_no, writeoff_amount FROM loans ORDER BY loan_no"
    ).fetchall()
    out = []
    for loan in loans:
        writeoff_amount = _money(loan["writeoff_amount"])
        recovered = _sum_recoveries(db, loan["loan_no"])
        allocs = db.execute(
            "SELECT la.account_id, a.name, la.loss, la.share_ratio, "
            "  COALESCE(c.amount, 0) AS claimed "
            "FROM loss_allocations la JOIN accounts a ON a.id = la.account_id "
            "LEFT JOIN claims c ON c.loan_no = la.loan_no AND c.account_id = la.account_id "
            "WHERE la.loan_no = ? ORDER BY la.account_id",
            (loan["loan_no"],),
        ).fetchall()
        alloc_view = []
        for al in allocs:
            loss = _money(al["loss"])
            claimed = _money(al["claimed"])
            ratio = Fraction(loss, writeoff_amount)
            gross = Fraction(recovered) * ratio
            gross_floor = gross.numerator // gross.denominator
            alloc_view.append({
                "account_id": al["account_id"], "name": al["name"],
                "loss": loss, "ratio": text_to_frac(al["share_ratio"]),
                "claimed": claimed,
                "claimable": gross_floor - claimed,
            })
        out.append({
            "loan_no": loan["loan_no"],
            "writeoff_amount": writeoff_amount,
            "recovered": recovered,
            "custody_left": recovered - sum(al["claimed"] for al in alloc_view),
            "allocations": alloc_view,
        })
    return out


def recovery_rows(db: sqlite3.Connection) -> list[dict]:
    rows = db.execute(
        "SELECT loan_no, serial_no, amount, created_at "
        "FROM recoveries ORDER BY id"
    ).fetchall()
    return [
        {"loan_no": r["loan_no"], "serial_no": r["serial_no"],
         "amount": _money(r["amount"]), "created_at": r["created_at"]}
        for r in rows
    ]


def ledger_rows(db: sqlite3.Connection) -> list[dict]:
    rows = db.execute(
        "SELECT id, kind, ref, amount, detail, created_at FROM ledger ORDER BY id"
    ).fetchall()
    return [
        {"id": r["id"], "kind": r["kind"], "ref": r["ref"],
         "amount": None if r["amount"] is None else _money(r["amount"]),
         "detail": r["detail"], "created_at": r["created_at"]}
        for r in rows
    ]
