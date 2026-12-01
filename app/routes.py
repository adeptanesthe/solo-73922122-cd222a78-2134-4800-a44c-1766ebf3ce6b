"""HTTP 路由：全部写操作 POST + PRG，校验失败记拒单流水后回首页提示。"""
from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import services
from .db import get_db
from .fractions import frac_decimal, frac_to_text
from .sample import seed_sample

bp = Blueprint("main", __name__)

_KIND_LABEL = {
    "subscribe": "申购", "redeem": "赎回", "writeoff": "核销",
    "recovery": "回款", "claim": "领款", "reject": "拒单",
}


@bp.app_template_filter("ft")
def _ft(value) -> str:
    return frac_to_text(value)


@bp.app_template_filter("fd")
def _fd(value) -> str:
    return frac_decimal(value)


@bp.app_template_filter("kind_label")
def _kind_label(value: str) -> str:
    return _KIND_LABEL.get(value, value)


@bp.route("/")
def index():
    db = get_db()
    state = services.get_state(db)
    nps = services.nav_per_share(state)
    return render_template(
        "index.html",
        state=state,
        nps=nps,
        accounts=services.account_rows(db),
        loans=services.loan_rows(db),
        recoveries=services.recovery_rows(db),
        ledger=services.ledger_rows(db),
    )


def _handle(service_call, ref: str, anchor: str):
    db = get_db()
    try:
        result = service_call(db)
        # 回款接口返回 (是否入账, 消息)；其余接口直接返回消息字符串
        if isinstance(result, tuple):
            inserted, message = result
            flash(message, "ok" if inserted else "info")
        else:
            flash(result, "ok")
    except services.ServiceError as exc:
        services.log_rejection(db, ref, str(exc))
        flash(f"已拒单并留账：{exc}", "err")
    return redirect(url_for("main.index") + anchor)


@bp.route("/subscribe", methods=["POST"])
def subscribe():
    return _handle(
        lambda db: services.subscribe(
            db, request.form.get("name", ""), request.form.get("amount", "")
        ),
        f"subscribe:{request.form.get('name', '')}", "#pool",
    )


@bp.route("/redeem", methods=["POST"])
def redeem():
    return _handle(
        lambda db: services.redeem(
            db, request.form.get("account_id", ""), request.form.get("amount", "")
        ),
        f"redeem:account:{request.form.get('account_id', '')}", "#accounts",
    )


@bp.route("/writeoff", methods=["POST"])
def writeoff():
    return _handle(
        lambda db: services.writeoff(
            db, request.form.get("loan_no", ""), request.form.get("amount", "")
        ),
        f"writeoff:{request.form.get('loan_no', '')}", "#loans",
    )


@bp.route("/recoveries", methods=["POST"])
def recoveries():
    return _handle(
        lambda db: services.add_recovery(
            db, request.form.get("loan_no", ""),
            request.form.get("serial_no", ""), request.form.get("amount", ""),
        )[1],
        f"recovery:{request.form.get('loan_no', '')}/{request.form.get('serial_no', '')}",
        "#recoveries",
    )


@bp.route("/claims", methods=["POST"])
def claims():
    return _handle(
        lambda db: services.claim(
            db, request.form.get("loan_no", ""), request.form.get("account_id", "")
        ),
        f"claim:{request.form.get('loan_no', '')}/account:{request.form.get('account_id', '')}",
        "#loans",
    )


@bp.route("/claim-all", methods=["POST"])
def claim_all():
    return _handle(
        lambda db: services.claim_all(db, request.form.get("account_id", "")),
        f"claim-all:account:{request.form.get('account_id', '')}", "#loans",
    )


@bp.route("/admin/reset", methods=["POST"])
def admin_reset():
    db = get_db()
    with services.write_lock:
        db.execute("BEGIN IMMEDIATE")
        for table in ("claims", "recoveries", "loss_allocations", "loans",
                      "share_ledger", "ledger", "accounts"):
            db.execute(f"DELETE FROM {table}")
        db.execute(
            "UPDATE pool_state SET nav = '0', total_shares = '0' WHERE id = 1"
        )
        db.commit()
        seed_sample(db)
    flash("已重置为内置合成样例", "ok")
    return redirect(url_for("main.index"))
