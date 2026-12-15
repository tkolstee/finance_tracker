#!/usr/bin/env python3
"""
Finance Tracker — Monthly Budget & Transaction Tracking App
Run with: python3 finance_tracker.py  →  http://localhost:5757

Environment variables:
  FINANCE_TRACKER_DATA_DIR   Root data directory (default: script directory)
  FINANCE_TRACKER_SECRET     Persistent JWT signing key (auto-generated if unset)
  FINANCE_TRACKER_TOKEN_TTL  Token lifetime in seconds (default: 604800 = 7 days)
  FINANCE_TRACKER_DATABASE_URL  PostgreSQL URL; unset = SQLite files in DATA_DIR
  FINANCE_TRACKER_DB_SCHEMA     PostgreSQL schema for the app's tables
  ADMIN_USER                 Admin username for first-time setup (default: admin)
  ADMIN_PASSWORD             Admin password for first-time setup (random if unset)

CLI flags:
  --reset-admin-password     Reset the first user's password (uses ADMIN_PASSWORD
                             env var, or generates a random one and prints it)
"""

import os, sys, calendar, shutil, uuid
from collections import defaultdict
from datetime import date
from flask import (Flask, request, jsonify, render_template,
                   g, redirect, url_for, make_response)

import db
from db_migrations import current_schema_version
from version import APP_VERSION
from users import (
    users_db_exists, open_users_db, ensure_users_schema,
    create_user, get_user_by_id, get_user_by_username, verify_password,
    list_users, update_password, set_admin, rename_user, delete_user,
    generate_random_password, user_data_dir, user_db_path, open_user_db,
    create_api_key, list_api_keys, delete_api_key, get_user_by_api_key,
)
from auth import (
    require_auth, require_admin, require_session,
    generate_token, decode_token,
    cookie_kwargs, clear_cookie_kwargs,
    init_secret, init_api_key_resolver,
)

app = Flask(__name__)
app.config["APP_VERSION"] = APP_VERSION


@app.after_request
def _no_cache_api(response):
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR   = os.path.abspath(os.environ.get("FINANCE_TRACKER_DATA_DIR", SCRIPT_DIR))


# ──────────────────────────── DB helpers ────────────────────────────

def get_users_conn():
    return open_users_db(DATA_DIR)


def get_user_db():
    """Return the per-request user tracker DB connection.

    Cached on Flask's g so the same connection is reused within one request.
    Closed automatically by _teardown_user_db at the end of each request.
    """
    if "_user_db" in g:
        return g._user_db
    uc   = get_users_conn()
    user = get_user_by_id(uc, g.user_id)
    uc.close()
    if not user:
        raise RuntimeError("User not found")
    c = open_user_db(DATA_DIR, user)
    g._user_db = c
    return c


def _resolve_api_key(raw_key):
    uc = get_users_conn()
    try:
        return get_user_by_api_key(uc, raw_key)
    finally:
        uc.close()


init_api_key_resolver(_resolve_api_key)


@app.teardown_appcontext
def _teardown_user_db(exc):
    c = g.pop("_user_db", None)
    if c is not None:
        c.close()


def D(row):
    return dict(row) if row else None


TXN_SELECT = (
    "SELECT t.id,t.month,t.date,t.payee,t.category,t.subcategory,t.amount,t.entry_type,t.status,"
    "t.recurs_monthly,t.is_automatic,t.is_adhoc,t.notes,t.sort_order,t.account_id,"
    "a.name AS account_name,t.transfer_group_id,t.transfer_role,t.transfer_account_id,"
    "ta.name AS transfer_account_name "
    "FROM transactions t "
    "LEFT JOIN accounts a ON a.id=t.account_id "
    "LEFT JOIN accounts ta ON ta.id=t.transfer_account_id"
)


def default_account_id(c):
    row = c.execute("SELECT id FROM accounts ORDER BY id LIMIT 1").fetchone()
    return int(row["id"] if row else 1)


def opposite_entry_type(entry_type):
    return "credit" if entry_type == "debit" else "debit"


def fetch_txn(c, tid):
    return c.execute(f"{TXN_SELECT} WHERE t.id=?", (tid,)).fetchone()


def insert_txn_row(c, *, month, date, payee, category, subcategory="", amount, entry_type, status,
                   recurs_monthly, is_automatic, is_adhoc, notes, sort_order,
                   account_id, transfer_group_id=None, transfer_role="normal",
                   transfer_account_id=None):
    cur = c.execute(
        "INSERT INTO transactions(month,date,payee,category,subcategory,amount,entry_type,"
        "status,recurs_monthly,is_automatic,is_adhoc,notes,sort_order,account_id,"
        "transfer_group_id,transfer_role,transfer_account_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "RETURNING id",
        (month, date, payee, category, subcategory or "", float(amount), entry_type, status,
         int(recurs_monthly), int(is_automatic), int(is_adhoc), notes, int(sort_order),
         int(account_id), transfer_group_id, transfer_role, transfer_account_id)
    )
    return cur.fetchone()[0]


def update_transfer_pair(c, txn, fields):
    if not txn or not txn["transfer_group_id"]:
        return
    peer = c.execute(
        "SELECT * FROM transactions WHERE transfer_group_id=? AND id<>? LIMIT 1",
        (txn["transfer_group_id"], txn["id"])
    ).fetchone()
    if not peer:
        return
    peer_fields, peer_vals = [], []
    for key, value in fields.items():
        if key == "entry_type":
            peer_fields.append("entry_type=?")
            peer_vals.append(opposite_entry_type(value))
        elif key == "amount":
            peer_fields.append("amount=?")
            peer_vals.append(float(value))
        elif key == "transfer_account_id" or key == "account_id":
            peer_fields.append("transfer_account_id=?")
            peer_vals.append(value)
        elif key in ("date", "category", "subcategory", "status", "notes", "recurs_monthly", "is_automatic", "is_adhoc", "sort_order"):
            peer_fields.append(f"{key}=?")
            peer_vals.append(value)
    if peer_fields:
        peer_vals.append(peer["id"])
        c.execute(f"UPDATE transactions SET {','.join(peer_fields)} WHERE id=?", peer_vals)


def is_transfer_txn(txn):
    return bool(txn and txn["transfer_group_id"])


def insert_template_txn(c, month, tmpl, order_num):
    account_id = int(tmpl["account_id"] or default_account_id(c))
    transfer_account_id = tmpl["transfer_account_id"]
    if transfer_account_id:
        transfer_account_id = int(transfer_account_id)
        transfer_group_id = uuid.uuid4().hex
        source_id = insert_txn_row(
            c, month=month, date=tmpl["date"] if "date" in tmpl.keys() else None,
            payee=tmpl["payee"], category=tmpl["category"], amount=tmpl["amount"],
            entry_type=tmpl["entry_type"], status="estimated", recurs_monthly=1,
            is_automatic=tmpl["is_automatic"], is_adhoc=0, notes=tmpl["notes"],
            sort_order=order_num, account_id=account_id, transfer_group_id=transfer_group_id,
            transfer_role="source", transfer_account_id=transfer_account_id,
        )
        insert_txn_row(
            c, month=month, date=tmpl["date"] if "date" in tmpl.keys() else None,
            payee=tmpl["payee"], category=tmpl["category"], amount=tmpl["amount"],
            entry_type=opposite_entry_type(tmpl["entry_type"]), status="estimated",
            recurs_monthly=1, is_automatic=tmpl["is_automatic"], is_adhoc=0,
            notes=tmpl["notes"], sort_order=order_num, account_id=transfer_account_id,
            transfer_group_id=transfer_group_id, transfer_role="destination",
            transfer_account_id=account_id,
        )
        return source_id
    cur = insert_txn_row(
        c, month=month, date=tmpl["date"] if "date" in tmpl.keys() else None,
        payee=tmpl["payee"], category=tmpl["category"], amount=tmpl["amount"],
        entry_type=tmpl["entry_type"], status="estimated", recurs_monthly=1,
        is_automatic=tmpl["is_automatic"], is_adhoc=0, notes=tmpl["notes"],
        sort_order=order_num, account_id=account_id,
    )
    return cur


def signed(entry_type, amount):
    return amount if entry_type == "credit" else -amount


def get_first_month(c):
    row = c.execute("SELECT month FROM months ORDER BY month LIMIT 1").fetchone()
    return row["month"] if row else None


def parse_account_ids_arg(args):
    raw = args.get("account_ids") or args.get("account_id")
    if raw is None or str(raw).lower() in ("", "all", "null", "none"):
        return None
    account_ids = []
    for part in str(raw).split(","):
        part = part.strip()
        if part.isdigit():
            account_ids.append(int(part))
    return account_ids or None


def collapse_transfer_rows(rows, account_ids=None):
    """Collapse transfer pairs into one display row each.

    If account_ids is provided, prefer the leg whose account_id is in that set
    (mirrors the JS collapseTransferRows logic). Falls back to the source leg.
    Adds display_payee and is_transfer_display to the chosen row.
    Non-transfer rows are passed through unchanged.
    """
    selected = set(str(aid) for aid in account_ids) if account_ids else None
    by_group = {}
    for row in rows:
        gid = row.get("transfer_group_id")
        if gid:
            by_group.setdefault(gid, []).append(row)
    seen = set()
    result = []
    for row in rows:
        gid = row.get("transfer_group_id")
        if not gid:
            result.append(row)
            continue
        if gid in seen:
            continue
        seen.add(gid)
        group = by_group.get(gid, [row])
        chosen = None
        if selected is not None:
            chosen = next((r for r in group if str(r["account_id"]) in selected), None)
            if not chosen:
                chosen = next(
                    (r for r in group if str(r.get("transfer_account_id") or "") in selected),
                    None,
                )
        if not chosen:
            chosen = next((r for r in group if r.get("transfer_role") == "source"), None) or group[0]
        display = dict(chosen)
        display["display_payee"] = chosen.get("transfer_account_name") or chosen.get("payee", "")
        display["is_transfer_display"] = True
        result.append(display)
    return result


def compute_bf_for_month(c, month, account_ids=None):
    first = c.execute(
        "SELECT month,bf_estimated,bf_actual,bf_reconciled FROM months ORDER BY month LIMIT 1"
    ).fetchone()
    if account_ids:
        placeholders = ",".join("?" for _ in account_ids)
        rows = c.execute(
            f"SELECT month,entry_type,amount,status FROM transactions WHERE account_id IN ({placeholders}) AND month<? ORDER BY month",
            (*account_ids, month)
        ).fetchall()
        bf_est = bf_act = bf_rec = 0.0
        for r in rows:
            amount = signed(r["entry_type"], r["amount"])
            bf_est = round(bf_est + amount, 2)
            if r["status"] in ("actual", "reconciled"):
                bf_act = round(bf_act + amount, 2)
            if r["status"] == "reconciled":
                bf_rec = round(bf_rec + amount, 2)
        return (bf_est, bf_act, bf_rec)
    if not first or month <= first["month"]:
        if not first:
            return (0.0, 0.0, 0.0)
        return (float(first["bf_estimated"]), float(first["bf_actual"]), float(first["bf_reconciled"]))
    all_rows = c.execute(
        "SELECT month,entry_type,amount,status FROM transactions "
        "WHERE month >= ? AND month < ? ORDER BY month",
        (first["month"], month)).fetchall()
    months_txns = defaultdict(list)
    for r in all_rows:
        months_txns[r["month"]].append(r)
    all_months = sorted(set(months_txns.keys()) | {first["month"]})
    bf_est = float(first["bf_estimated"])
    bf_act = float(first["bf_actual"])
    bf_rec = float(first["bf_reconciled"])
    for m in all_months:
        if m >= month:
            break
        txns = months_txns.get(m, [])
        bf_est = round(bf_est + sum(signed(r["entry_type"], r["amount"]) for r in txns), 2)
        bf_act = round(bf_act + sum(signed(r["entry_type"], r["amount"]) for r in txns
                                    if r["status"] in ("actual", "reconciled")), 2)
        bf_rec = round(bf_rec + sum(signed(r["entry_type"], r["amount"]) for r in txns
                                    if r["status"] == "reconciled"), 2)
    return (bf_est, bf_act, bf_rec)


# ──────────────────────────── Auth / login routes ────────────────────────────

@app.route("/login")
def login_page():
    # If already authenticated, go straight to the app
    token   = request.cookies.get("ft_token")
    payload = decode_token(token) if token else None
    if payload:
        return redirect(url_for("index"))
    return render_template("login.html")


@app.route("/api/login", methods=["POST"])
def api_login():
    d        = request.get_json() or {}
    username = d.get("username", "").strip()
    password = d.get("password", "")
    if not username or not password:
        return jsonify({"error": "Username and password are required"}), 400
    uc   = get_users_conn()
    user = verify_password(uc, username, password)
    uc.close()
    if not user:
        return jsonify({"error": "Invalid username or password"}), 401
    token = generate_token(user["id"], user["username"], bool(user["is_admin"]))
    resp  = make_response(jsonify({
        "username": user["username"],
        "is_admin": bool(user["is_admin"]),
    }))
    resp.set_cookie(**cookie_kwargs(token))
    return resp


@app.route("/api/logout", methods=["POST"])
def api_logout():
    resp = make_response(jsonify({"ok": True}))
    resp.set_cookie(**clear_cookie_kwargs())
    return resp


@app.route("/api/me")
@require_auth
def api_me():
    return jsonify({"user_id": g.user_id, "username": g.username, "is_admin": g.is_admin})


# ──────────────────────────── API key routes ─────────────────────────────────
# Keys are managed only from a logged-in session (require_session), never with
# another API key. Use a key as:  Authorization: Bearer ftk_…

@app.route("/keys")
def keys_page():
    token   = request.cookies.get("ft_token")
    payload = decode_token(token) if token else None
    if not payload:
        return redirect(url_for("login_page"))
    return render_template("keys.html", current_user=payload["username"])


@app.route("/api/keys")
@require_session
def api_list_keys():
    uc   = get_users_conn()
    keys = list_api_keys(uc, g.user_id)
    uc.close()
    return jsonify(keys)


@app.route("/api/keys", methods=["POST"])
@require_session
def api_create_key():
    d    = request.get_json() or {}
    name = str(d.get("name", "")).strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    if len(name) > 100:
        return jsonify({"error": "name must be 100 characters or fewer"}), 400
    uc = get_users_conn()
    key, raw_key = create_api_key(uc, g.user_id, name)
    uc.close()
    return jsonify({**key, "key": raw_key}), 201


@app.route("/api/keys/<int:kid>", methods=["DELETE"])
@require_session
def api_delete_key(kid):
    uc      = get_users_conn()
    deleted = delete_api_key(uc, g.user_id, kid)
    uc.close()
    if not deleted:
        return jsonify({"error": "not found"}), 404
    return jsonify({"deleted": kid})


# ──────────────────────────── Admin UI route ─────────────────────────────────

@app.route("/admin")
def admin_page():
    token   = request.cookies.get("ft_token")
    payload = decode_token(token) if token else None
    if not payload:
        return redirect(url_for("login_page"))
    if not payload.get("is_admin"):
        return redirect(url_for("index"))
    return render_template("admin.html", current_user=payload["username"])


# ──────────────────────────── Admin API routes ───────────────────────────────

@app.route("/api/admin/users")
@require_admin
def admin_list_users():
    uc    = get_users_conn()
    users = list_users(uc)
    uc.close()
    return jsonify([{k: v for k, v in u.items() if k != "password_hash"} for u in users])


@app.route("/api/admin/users", methods=["POST"])
@require_admin
def admin_create_user():
    d        = request.get_json() or {}
    username = d.get("username", "").strip()
    password = d.get("password", "").strip()
    is_admin = bool(d.get("is_admin", False))
    if not username or not password:
        return jsonify({"error": "username and password are required"}), 400
    uc = get_users_conn()
    try:
        user = create_user(uc, username, password, is_admin=is_admin)
    except Exception as e:
        uc.close()
        return jsonify({"error": str(e)}), 400
    uc.close()
    return jsonify(user), 201


@app.route("/api/admin/users/<int:uid>", methods=["PUT"])
@require_admin
def admin_update_user(uid):
    d  = request.get_json() or {}
    uc = get_users_conn()
    if not get_user_by_id(uc, uid):
        uc.close()
        return jsonify({"error": "not found"}), 404
    if "username" in d and d["username"].strip():
        try:
            rename_user(uc, uid, d["username"].strip())
        except Exception as e:
            uc.close()
            return jsonify({"error": str(e)}), 400
    if "is_admin" in d:
        if uid == g.user_id and not d["is_admin"]:
            uc.close()
            return jsonify({"error": "Cannot remove your own admin status"}), 400
        set_admin(uc, uid, bool(d["is_admin"]))
    updated = get_user_by_id(uc, uid)
    uc.close()
    return jsonify({k: v for k, v in updated.items() if k != "password_hash"})


@app.route("/api/admin/users/<int:uid>/reset-password", methods=["POST"])
@require_admin
def admin_reset_password(uid):
    d         = request.get_json() or {}
    new_pass  = d.get("password", "").strip()
    generated = False
    if not new_pass:
        new_pass  = generate_random_password()
        generated = True
    uc   = get_users_conn()
    user = get_user_by_id(uc, uid)
    if not user:
        uc.close()
        return jsonify({"error": "not found"}), 404
    update_password(uc, uid, new_pass)
    uc.close()
    result = {"ok": True}
    if generated:
        result["generated_password"] = new_pass
    return jsonify(result)


@app.route("/api/admin/users/<int:uid>", methods=["DELETE"])
@require_admin
def admin_delete_user(uid):
    if uid == g.user_id:
        return jsonify({"error": "Cannot delete yourself"}), 400
    uc   = get_users_conn()
    user = get_user_by_id(uc, uid)
    if not user:
        uc.close()
        return jsonify({"error": "not found"}), 404
    delete_user(uc, uid)
    uc.close()
    return jsonify({"deleted": uid})


@app.route("/api/admin/users/<int:uid>/reset-data", methods=["POST"])
@require_admin
def admin_reset_user_data(uid):
    """Reset a user's transaction/template data.
    mode: 'monthly'  → delete transactions + months (keep templates)
          'template' → delete templates only
          'all'      → delete everything
    """
    d    = request.get_json() or {}
    mode = d.get("mode", "monthly")
    if mode not in ("monthly", "template", "all"):
        return jsonify({"error": "mode must be monthly, template, or all"}), 400
    uc   = get_users_conn()
    user = get_user_by_id(uc, uid)
    uc.close()
    if not user:
        return jsonify({"error": "not found"}), 404
    if not db.POSTGRES and not os.path.exists(user_db_path(DATA_DIR, user["dir_name"])):
        return jsonify({"ok": True, "note": "No database found for this user"})
    c = open_user_db(DATA_DIR, user)
    if mode == "all":
        c.execute("DELETE FROM transactions")
        c.execute("DELETE FROM templates")
        c.execute("DELETE FROM months")
    elif mode == "monthly":
        c.execute("DELETE FROM transactions")
        c.execute("DELETE FROM months")
    elif mode == "template":
        c.execute("DELETE FROM templates")
    c.commit()
    c.close()
    return jsonify({"ok": True, "mode": mode, "user": user["username"]})


# ──────────────────────────── Month API ──────────────────────────────────────

@app.route("/api/months/list")
@require_auth
def months_list():
    c    = get_user_db()
    rows = c.execute("SELECT month, COUNT(*) n FROM transactions GROUP BY month").fetchall()
    return jsonify({r["month"]: r["n"] for r in rows})


@app.route("/api/months/<month>")
@require_auth
def get_month(month):
    c        = get_user_db()
    first    = get_first_month(c)
    is_first = (first is None or month == first)
    return jsonify({"month": month, "is_first_month": is_first})


@app.route("/api/months/<month>/bf", methods=["PUT"])
@require_auth
def update_month_bf(month):
    d   = request.get_json() or {}
    bfe = float(d.get("bf_estimated", 0))
    bfa = float(d.get("bf_actual", 0))
    bfr = float(d.get("bf_reconciled", 0))
    c   = get_user_db()
    c.execute(
        "INSERT INTO months(month,bf_estimated,bf_actual,bf_reconciled) VALUES(?,?,?,?) "
        "ON CONFLICT(month) DO UPDATE SET bf_estimated=excluded.bf_estimated,"
        "bf_actual=excluded.bf_actual,bf_reconciled=excluded.bf_reconciled",
        (month, bfe, bfa, bfr))
    c.commit()
    return jsonify({"month": month, "bf_estimated": bfe, "bf_actual": bfa, "bf_reconciled": bfr})


@app.route("/api/months/<month>/balances")
@require_auth
def month_balances(month):
    c        = get_user_db()
    account_ids = parse_account_ids_arg(request.args)
    first    = get_first_month(c)
    is_first = (first is None or month == first)
    bf_est, bf_act, bf_rec = compute_bf_for_month(c, month, account_ids)
    if not account_ids:
        rows = c.execute(
            "SELECT entry_type,amount,status FROM transactions WHERE month=?", (month,)
        ).fetchall()
    else:
        placeholders = ",".join("?" for _ in account_ids)
        rows = c.execute(
            f"SELECT entry_type,amount,status FROM transactions WHERE month=? AND account_id IN ({placeholders})",
            (month, *account_ids)
        ).fetchall()
    s = lambda r: signed(r["entry_type"], r["amount"])
    return jsonify({
        "bf_est":         bf_est,
        "bf_act":         bf_act,
        "bf_rec":         bf_rec,
        "estimated":      round(bf_est + sum(s(r) for r in rows), 2),
        "actual":         round(bf_act + sum(s(r) for r in rows if r["status"] in ("actual", "reconciled")), 2),
        "reconciled":     round(bf_rec + sum(s(r) for r in rows if r["status"] == "reconciled"), 2),
        "is_first_month": is_first,
    })


@app.route("/api/months/<month>/totals")
@require_auth
def month_totals(month):
    """Return income/expense/transfer/net totals for a month, transfer-aware.

    ?account_ids=1,2  – filter to these accounts
    ?multi_account=true – separates transfers into their own bucket (multi-account mode)
    """
    c           = get_user_db()
    account_ids = parse_account_ids_arg(request.args)
    multi       = request.args.get("multi_account", "false").lower() in ("true", "1", "yes")
    if account_ids:
        placeholders = ",".join("?" for _ in account_ids)
        rows = c.execute(
            f"{TXN_SELECT} WHERE t.month=? AND "
            f"(t.account_id IN ({placeholders}) OR t.transfer_account_id IN ({placeholders}))",
            (month, *account_ids, *account_ids),
        ).fetchall()
    else:
        rows = c.execute(f"{TXN_SELECT} WHERE t.month=?", (month,)).fetchall()
    collapsed = collapse_transfer_rows([D(r) for r in rows], account_ids)

    income_total = expense_total = transfer_total = 0.0
    net_est = net_act = net_rec = 0.0

    for row in collapsed:
        amount  = float(row["amount"] or 0)
        et      = row["entry_type"]
        status  = row["status"]
        sign    = 1 if et == "credit" else -1
        is_xfer = bool(row.get("transfer_group_id"))

        if is_xfer and multi:
            transfer_total = round(transfer_total + amount, 2)
        else:
            if et == "credit":
                income_total = round(income_total + amount, 2)
            else:
                expense_total = round(expense_total + amount, 2)
            effective = sign * amount
            net_est = round(net_est + effective, 2)
            if status in ("actual", "reconciled"):
                net_act = round(net_act + effective, 2)
            if status == "reconciled":
                net_rec = round(net_rec + effective, 2)

    return jsonify({
        "income_total":   income_total,
        "expense_total":  expense_total,
        "transfer_total": transfer_total,
        "net_est":        net_est,
        "net_act":        net_act,
        "net_rec":        net_rec,
    })


@app.route("/api/balances/global")
@require_auth
def global_balances():
    c     = get_user_db()
    account_ids = parse_account_ids_arg(request.args)
    if not account_ids:
        first = c.execute(
            "SELECT bf_estimated,bf_actual,bf_reconciled FROM months ORDER BY month LIMIT 1"
        ).fetchone()
        bf_est = float(first["bf_estimated"]) if first else 0.0
        bf_act = float(first["bf_actual"])    if first else 0.0
        bf_rec = float(first["bf_reconciled"]) if first else 0.0
        rows   = c.execute(
            "SELECT entry_type,amount,status FROM transactions WHERE date IS NOT NULL AND date<=?",
            (date.today().isoformat(),)
        ).fetchall()
    else:
        bf_est = bf_act = bf_rec = 0.0
        placeholders = ",".join("?" for _ in account_ids)
        rows   = c.execute(
            f"SELECT entry_type,amount,status FROM transactions WHERE date IS NOT NULL AND date<=? AND account_id IN ({placeholders})",
            (date.today().isoformat(), *account_ids)
        ).fetchall()
    s = lambda r: signed(r["entry_type"], r["amount"])
    return jsonify({
        "estimated":  round(bf_est + sum(s(r) for r in rows), 2),
        "actual":     round(bf_act + sum(s(r) for r in rows if r["status"] in ("actual", "reconciled")), 2),
        "reconciled": round(bf_rec + sum(s(r) for r in rows if r["status"] == "reconciled"), 2),
    })


@app.route("/api/meta")
@require_auth
def app_meta():
    c              = get_user_db()
    schema_version = current_schema_version(c)
    return jsonify({
        "app_version":       APP_VERSION,
        "db_schema_version": schema_version,
        "username":          g.username,
        "is_admin":          g.is_admin,
    })


# ──────────────────────────── Transaction API ─────────────────────────────────

@app.route("/api/months/<month>/transactions")
@require_auth
def list_txns(month):
    c           = get_user_db()
    account_ids = parse_account_ids_arg(request.args)
    collapse    = request.args.get("collapse", "").lower() in ("true", "1", "yes")
    if account_ids:
        placeholders = ",".join("?" for _ in account_ids)
        rows = c.execute(
            f"{TXN_SELECT} WHERE t.month=? AND "
            f"(t.account_id IN ({placeholders}) OR t.transfer_account_id IN ({placeholders})) "
            f"ORDER BY t.is_adhoc,t.entry_type DESC,t.sort_order,t.id",
            (month, *account_ids, *account_ids),
        ).fetchall()
    else:
        rows = c.execute(
            f"{TXN_SELECT} WHERE t.month=? ORDER BY t.is_adhoc,t.entry_type DESC,t.sort_order,t.id",
            (month,),
        ).fetchall()
    result = [D(r) for r in rows]
    if collapse:
        result = collapse_transfer_rows(result, account_ids)
    return jsonify(result)


@app.route("/api/months/<month>/transactions", methods=["POST"])
@require_auth
def add_txn(month):
    d = request.get_json()
    c = get_user_db()
    c.execute("INSERT INTO months(month) VALUES(?) ON CONFLICT DO NOTHING", (month,))
    account_id = int(d.get("account_id") or default_account_id(c))
    transfer_account_id = d.get("transfer_account_id")
    transfer_group_id = d.get("transfer_group_id") or (uuid.uuid4().hex if transfer_account_id else None)
    entry_type = d.get("entry_type", "debit")
    if transfer_account_id:
        source_id = insert_txn_row(
            c, month=month, date=d.get("date"), payee=d.get("payee", ""),
            category=d.get("category", ""), subcategory=d.get("subcategory", ""),
            amount=d.get("amount", 0), entry_type=entry_type,
            status=d.get("status", "estimated"), recurs_monthly=d.get("recurs_monthly", 0),
            is_automatic=d.get("is_automatic", 0), is_adhoc=d.get("is_adhoc", 0),
            notes=d.get("notes"), sort_order=d.get("sort_order", 0), account_id=account_id,
            transfer_group_id=transfer_group_id, transfer_role="source",
            transfer_account_id=int(transfer_account_id),
        )
        insert_txn_row(
            c, month=month, date=d.get("date"), payee=d.get("payee", ""),
            category=d.get("category", ""), subcategory=d.get("subcategory", ""),
            amount=d.get("amount", 0), entry_type=opposite_entry_type(entry_type),
            status=d.get("status", "estimated"), recurs_monthly=d.get("recurs_monthly", 0),
            is_automatic=d.get("is_automatic", 0), is_adhoc=d.get("is_adhoc", 0),
            notes=d.get("notes"), sort_order=d.get("sort_order", 0), account_id=int(transfer_account_id),
            transfer_group_id=transfer_group_id, transfer_role="destination",
            transfer_account_id=account_id,
        )
        new_id = source_id
    else:
        new_id = insert_txn_row(
            c, month=month, date=d.get("date"), payee=d.get("payee", ""),
            category=d.get("category", ""), subcategory=d.get("subcategory", ""),
            amount=d.get("amount", 0), entry_type=entry_type,
            status=d.get("status", "estimated"), recurs_monthly=d.get("recurs_monthly", 0),
            is_automatic=d.get("is_automatic", 0), is_adhoc=d.get("is_adhoc", 0),
            notes=d.get("notes"), sort_order=d.get("sort_order", 0), account_id=account_id,
        )
    c.commit()
    return jsonify(D(fetch_txn(c, new_id))), 201


@app.route("/api/transactions/<int:tid>", methods=["PUT"])
@require_auth
def update_txn(tid):
    d = request.get_json()
    c = get_user_db()
    txn = c.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    if not txn:
        return jsonify({"error": "not found"}), 404

    # Handle transfer_account_id changes (plain↔transfer conversion)
    if "transfer_account_id" in d:
        new_tai = int(d["transfer_account_id"]) if d["transfer_account_id"] else None
        old_tai = txn["transfer_account_id"]
        old_tgid = txn["transfer_group_id"]

        if old_tgid:
            # Already a transfer
            peer = c.execute(
                "SELECT * FROM transactions WHERE transfer_group_id=? AND id<>? LIMIT 1",
                (old_tgid, tid)
            ).fetchone()
            if new_tai:
                # Change destination account: update both legs
                c.execute("UPDATE transactions SET transfer_account_id=? WHERE id=?", (new_tai, tid))
                if peer:
                    c.execute(
                        "UPDATE transactions SET account_id=?, transfer_account_id=? WHERE id=?",
                        (new_tai, txn["account_id"], peer["id"])
                    )
            else:
                # Convert transfer to plain: delete paired leg, clear transfer fields
                if peer:
                    c.execute("DELETE FROM transactions WHERE id=?", (peer["id"],))
                c.execute(
                    "UPDATE transactions SET transfer_group_id=NULL, transfer_role='normal', transfer_account_id=NULL WHERE id=?",
                    (tid,)
                )
        elif new_tai and not old_tgid:
            # Convert plain to transfer: create paired leg
            new_tgid = uuid.uuid4().hex
            entry_type = txn["entry_type"]
            new_payee = d.get("payee", txn["payee"])
            c.execute(
                "UPDATE transactions SET transfer_group_id=?, transfer_role='source', transfer_account_id=?, payee=? WHERE id=?",
                (new_tgid, new_tai, new_payee, tid)
            )
            insert_txn_row(
                c, month=txn["month"], date=txn["date"], payee=new_payee,
                category=txn["category"], subcategory=txn["subcategory"] if "subcategory" in txn.keys() else "",
                amount=txn["amount"],
                entry_type=opposite_entry_type(entry_type),
                status=txn["status"], recurs_monthly=txn["recurs_monthly"],
                is_automatic=txn["is_automatic"], is_adhoc=txn["is_adhoc"],
                notes=txn["notes"], sort_order=txn["sort_order"],
                account_id=new_tai, transfer_group_id=new_tgid,
                transfer_role="destination", transfer_account_id=txn["account_id"],
            )

    # Update standard fields
    fields, vals = [], []
    for f in ["date", "payee", "category", "subcategory", "amount", "entry_type", "status",
              "recurs_monthly", "is_automatic", "is_adhoc", "notes", "sort_order", "account_id"]:
        if f not in d:
            continue
        # Don't allow payee changes on transfers (display derives from transfer_account_id)
        if f == "payee" and txn["transfer_group_id"]:
            continue
        fields.append(f"{f}=?")
        v = d[f]
        if f == "amount":
            v = float(v)
        elif f in ("recurs_monthly", "is_automatic", "is_adhoc", "sort_order", "account_id"):
            v = int(v)
        vals.append(v)

    if fields:
        vals.append(tid)
        c.execute(f"UPDATE transactions SET {','.join(fields)} WHERE id=?", vals)
        # Re-fetch txn to get updated state for transfer pair sync
        txn = c.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
        if txn and txn["transfer_group_id"]:
            transfer_fields = {}
            for f in ["date", "category", "subcategory", "amount", "entry_type", "status",
                      "recurs_monthly", "is_automatic", "is_adhoc", "notes", "sort_order"]:
                if f in d:
                    transfer_fields[f] = d[f]
            update_transfer_pair(c, txn, transfer_fields)

    _prune_orphan_payees(c)
    c.commit()
    return jsonify(D(fetch_txn(c, tid)))


@app.route("/api/transactions/all")
@require_auth
def list_all_txns():
    """Return transactions across all months, ordered by date."""
    c           = get_user_db()
    account_ids = parse_account_ids_arg(request.args)
    collapse    = request.args.get("collapse", "").lower() in ("true", "1", "yes")
    if account_ids:
        placeholders = ",".join("?" for _ in account_ids)
        rows = c.execute(
            f"{TXN_SELECT} WHERE "
            f"(t.account_id IN ({placeholders}) OR t.transfer_account_id IN ({placeholders})) "
            f"ORDER BY t.date NULLS FIRST,t.id",
            (*account_ids, *account_ids),
        ).fetchall()
    else:
        rows = c.execute(f"{TXN_SELECT} ORDER BY t.date NULLS FIRST,t.id").fetchall()
    result = [D(r) for r in rows]
    if collapse:
        result = collapse_transfer_rows(result, account_ids)
    return jsonify(result)


@app.route("/api/transactions", methods=["POST"])
@require_auth
def add_txn_any():
    """Create a transaction, deriving month from the full YYYY-MM-DD date field."""
    d = request.get_json()
    date = (d.get("date") or "").strip()
    month = date[:7] if len(date) >= 7 else ""
    if not month:
        return jsonify({"error": "date (YYYY-MM-DD) is required"}), 400
    c = get_user_db()
    c.execute("INSERT INTO months(month) VALUES(?) ON CONFLICT DO NOTHING", (month,))
    account_id = int(d.get("account_id") or default_account_id(c))
    transfer_account_id = d.get("transfer_account_id")
    transfer_group_id = d.get("transfer_group_id") or (uuid.uuid4().hex if transfer_account_id else None)
    entry_type = d.get("entry_type", "debit")
    if transfer_account_id:
        source_id = insert_txn_row(
            c, month=month, date=date, payee=d.get("payee", ""), category=d.get("category", ""),
            subcategory=d.get("subcategory", ""), amount=d.get("amount", 0), entry_type=entry_type,
            status=d.get("status", "estimated"), recurs_monthly=d.get("recurs_monthly", 0),
            is_automatic=d.get("is_automatic", 0), is_adhoc=d.get("is_adhoc", 0),
            notes=d.get("notes"), sort_order=d.get("sort_order", 0),
            account_id=account_id, transfer_group_id=transfer_group_id, transfer_role="source",
            transfer_account_id=int(transfer_account_id),
        )
        insert_txn_row(
            c, month=month, date=date, payee=d.get("payee", ""), category=d.get("category", ""),
            subcategory=d.get("subcategory", ""), amount=d.get("amount", 0),
            entry_type=opposite_entry_type(entry_type), status=d.get("status", "estimated"),
            recurs_monthly=d.get("recurs_monthly", 0), is_automatic=d.get("is_automatic", 0),
            is_adhoc=d.get("is_adhoc", 0), notes=d.get("notes"), sort_order=d.get("sort_order", 0),
            account_id=int(transfer_account_id), transfer_group_id=transfer_group_id,
            transfer_role="destination", transfer_account_id=account_id,
        )
        new_id = source_id
    else:
        new_id = insert_txn_row(
            c, month=month, date=date, payee=d.get("payee", ""), category=d.get("category", ""),
            subcategory=d.get("subcategory", ""), amount=d.get("amount", 0), entry_type=entry_type,
            status=d.get("status", "estimated"), recurs_monthly=d.get("recurs_monthly", 0),
            is_automatic=d.get("is_automatic", 0), is_adhoc=d.get("is_adhoc", 0),
            notes=d.get("notes"), sort_order=d.get("sort_order", 0), account_id=account_id,
        )
    c.commit()
    return jsonify(D(fetch_txn(c, new_id))), 201


@app.route("/api/transactions/<int:tid>", methods=["DELETE"])
@require_auth
def del_txn(tid):
    c = get_user_db()
    txn = c.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    if not txn:
        return jsonify({"deleted": tid})
    if txn["transfer_group_id"]:
        c.execute("DELETE FROM transactions WHERE transfer_group_id=?", (txn["transfer_group_id"],))
    else:
        c.execute("DELETE FROM transactions WHERE id=?", (tid,))
    _prune_orphan_payees(c)
    c.commit()
    return jsonify({"deleted": tid})


@app.route("/api/transactions/<int:tid>/to-template", methods=["POST"])
@require_auth
def push_to_template(tid):
    c   = get_user_db()
    txn = c.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    if not txn:
        return jsonify({"error": "not found"}), 404
    if txn["transfer_group_id"]:
        if txn["transfer_role"] == "destination":
            txn = c.execute(
                "SELECT * FROM transactions WHERE transfer_group_id=? AND transfer_role='source' LIMIT 1",
                (txn["transfer_group_id"],)
            ).fetchone() or txn
    source_txn = txn
    peers = c.execute(
        "SELECT id FROM transactions WHERE month=? AND payee=? AND entry_type=? "
        "AND is_adhoc=0 ORDER BY COALESCE(date,'9999'), id",
        (source_txn["month"], source_txn["payee"], source_txn["entry_type"])).fetchall()
    order_num   = next((i + 1 for i, r in enumerate(peers) if r["id"] == source_txn["id"]), 1)
    tmpl_peers  = c.execute(
        "SELECT * FROM templates WHERE payee=? AND entry_type=? AND account_id=? "
        "AND COALESCE(transfer_account_id,0)=COALESCE(?,0) ORDER BY sort_order,id",
        (source_txn["payee"], source_txn["entry_type"], source_txn["account_id"], source_txn["transfer_account_id"])).fetchall()
    day = None
    if source_txn["date"]:
        try:
            day = int(source_txn["date"].split("-")[2])
        except Exception:
            pass
    if order_num - 1 < len(tmpl_peers):
        tmpl = tmpl_peers[order_num - 1]
        c.execute(
            "UPDATE templates SET category=?,amount=?,is_automatic=?,notes=?,day_of_month=?,account_id=?,transfer_account_id=? WHERE id=?",
            (source_txn["category"], source_txn["amount"], source_txn["is_automatic"], source_txn["notes"], day,
             source_txn["account_id"], source_txn["transfer_account_id"], tmpl["id"]))
        rid = tmpl["id"]
    else:
        cur = c.execute(
              "INSERT INTO templates(payee,category,entry_type,amount,day_of_month,is_automatic,notes,sort_order,account_id,transfer_account_id)"
              " VALUES(?,?,?,?,?,?,?,?,?,?) RETURNING id",
            (source_txn["payee"], source_txn["category"], source_txn["entry_type"], source_txn["amount"], day,
               source_txn["is_automatic"], source_txn["notes"], order_num * 10, source_txn["account_id"], source_txn["transfer_account_id"]))
        rid = cur.fetchone()[0]
    c.commit()
    result = D(c.execute("SELECT * FROM templates WHERE id=?", (rid,)).fetchone())
    return jsonify(result)


@app.route("/api/months/<month>/init", methods=["POST"])
@require_auth
def init_month(month):
    d    = request.get_json() or {}
    mode = d.get("mode", "replace_all")
    c    = get_user_db()
    c.execute("INSERT INTO months(month) VALUES(?) ON CONFLICT DO NOTHING", (month,))
    tmpls    = c.execute("SELECT * FROM templates ORDER BY entry_type DESC,sort_order,id").fetchall()
    year, mo = int(month[:4]), int(month[5:])
    last_day = calendar.monthrange(year, mo)[1]

    def txn_date(tmpl):
        dv = tmpl["day_of_month"]
        return f"{year:04d}-{mo:02d}-{min(int(dv), last_day):02d}" if dv else None

    if mode == "replace_all":
        c.execute("DELETE FROM transactions WHERE month=? AND is_adhoc=0", (month,))
        for i, tmpl in enumerate(tmpls):
            tmpl = dict(tmpl)
            tmpl["date"] = txn_date(tmpl)
            insert_template_txn(c, month, tmpl, i)
    else:
        groups = defaultdict(list)
        for t in tmpls:
            groups[(t["payee"], t["entry_type"], t["account_id"], t["transfer_account_id"])].append(t)
        for (payee, etype, account_id, transfer_account_id), grp in groups.items():
            existing = c.execute(
                "SELECT * FROM transactions WHERE month=? AND payee=? AND entry_type=? "
                "AND is_adhoc=0 ORDER BY COALESCE(date,'9999'),id",
                (month, payee, etype)).fetchall()
            for i, tmpl in enumerate(grp):
                td = txn_date(tmpl)
                if i < len(existing):
                    c.execute(
                        "UPDATE transactions SET category=?,amount=?,is_automatic=?,"
                        "notes=?,recurs_monthly=1,sort_order=?,account_id=? WHERE id=?",
                        (tmpl["category"], float(tmpl["amount"]), int(tmpl["is_automatic"]),
                         tmpl["notes"], i, int(tmpl["account_id"] or default_account_id(c)), existing[i]["id"]))
                    if td and not existing[i]["date"]:
                        c.execute("UPDATE transactions SET date=? WHERE id=?", (td, existing[i]["id"]))
                else:
                    c.execute(
                        "INSERT INTO transactions(month,date,payee,category,subcategory,amount,entry_type,"
                        "status,recurs_monthly,is_automatic,is_adhoc,notes,sort_order,account_id)"
                        " VALUES(?,?,?,?,?,?,?,'estimated',1,?,0,?,?,?)",
                        (month, td, payee, tmpl["category"], "", float(tmpl["amount"]), etype,
                             int(tmpl["is_automatic"]), tmpl["notes"], i, int(tmpl["account_id"] or default_account_id(c))))
    c.commit()
    n = c.execute("SELECT COUNT(*) n FROM transactions WHERE month=?", (month,)).fetchone()["n"]
    return jsonify({"count": n, "month": month, "mode": mode})


@app.route("/api/months/<month>/daily-balances")
@require_auth
def daily_balances(month):
    c = get_user_db()
    account_ids = parse_account_ids_arg(request.args)
    bf_est, bf_act, _ = compute_bf_for_month(c, month, account_ids)
    if not account_ids:
        rows = c.execute(
            "SELECT date,amount,entry_type,status FROM transactions "
            "WHERE month=? AND date IS NOT NULL ORDER BY date,id", (month,)
        ).fetchall()
    else:
        placeholders = ",".join("?" for _ in account_ids)
        rows = c.execute(
            f"SELECT date,amount,entry_type,status FROM transactions "
            f"WHERE month=? AND date IS NOT NULL AND account_id IN ({placeholders}) ORDER BY date,id",
            (month, *account_ids)
        ).fetchall()
    year, mo = int(month[:4]), int(month[5:])
    last  = calendar.monthrange(year, mo)[1]
    today = date.today().isoformat()
    all_d, act_d = defaultdict(float), defaultdict(float)
    for r in rows:
        s = signed(r["entry_type"], r["amount"])
        all_d[r["date"]] += s
        if r["status"] in ("actual", "reconciled"):
            act_d[r["date"]] += s
    result  = []
    bal_all = bf_est
    bal_act = bf_act
    for day in range(1, last + 1):
        ds      = f"{year:04d}-{mo:02d}-{day:02d}"
        bal_all = round(bal_all + all_d.get(ds, 0), 2)
        bal_act = round(bal_act + act_d.get(ds, 0), 2)
        result.append({"date": ds, "estimated": bal_all, "actual": bal_act if ds <= today else None})
    return jsonify(result)


@app.route("/api/months/<month>/sync-templates", methods=["POST"])
@require_auth
def sync_templates(month):
    c    = get_user_db()
    rows = c.execute(
        "SELECT * FROM transactions WHERE month=? AND recurs_monthly=1 AND is_adhoc=0 "
        "ORDER BY entry_type DESC, COALESCE(date,'9999'), id", (month,)
    ).fetchall()
    updated = 0
    groups  = defaultdict(list)
    for r in rows:
        if r["transfer_group_id"] and r["transfer_role"] != "source":
            continue
        groups[(r["payee"], r["entry_type"], r["account_id"], r["transfer_account_id"])].append(r)
    for (payee, etype, account_id, transfer_account_id), grp in groups.items():
        tmpl_peers = c.execute(
            "SELECT * FROM templates WHERE payee=? AND entry_type=? AND account_id=? AND COALESCE(transfer_account_id,0)=COALESCE(?,0) ORDER BY sort_order,id",
            (payee, etype, account_id, transfer_account_id)).fetchall()
        for i, txn in enumerate(grp):
            day = None
            if txn["date"]:
                try:
                    day = int(txn["date"].split("-")[2])
                except Exception:
                    pass
            if i < len(tmpl_peers):
                c.execute(
                    "UPDATE templates SET category=?,amount=?,is_automatic=?,notes=?,day_of_month=?,account_id=?,transfer_account_id=? WHERE id=?",
                    (txn["category"], txn["amount"], txn["is_automatic"], txn["notes"], day, account_id, transfer_account_id, tmpl_peers[i]["id"]))
            else:
                c.execute(
                    "INSERT INTO templates(payee,category,entry_type,amount,day_of_month,"
                    "is_automatic,notes,sort_order,account_id,transfer_account_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (payee, txn["category"], etype, txn["amount"], day,
                     txn["is_automatic"], txn["notes"], (i + 1) * 10, account_id, transfer_account_id))
            updated += 1
    c.commit()
    return jsonify({"synced": updated})


# ──────────────────────────── Template API ────────────────────────────────────

@app.route("/api/templates")
@require_auth
def list_templates():
    c           = get_user_db()
    account_ids = parse_account_ids_arg(request.args)
    if account_ids:
        placeholders = ",".join("?" for _ in account_ids)
        rows = c.execute(
            f"SELECT * FROM templates WHERE "
            f"(account_id IN ({placeholders}) OR transfer_account_id IN ({placeholders})) "
            f"ORDER BY entry_type DESC,sort_order,id",
            (*account_ids, *account_ids),
        ).fetchall()
    else:
        rows = c.execute("SELECT * FROM templates ORDER BY entry_type DESC,sort_order,id").fetchall()
    return jsonify([D(r) for r in rows])


@app.route("/api/templates", methods=["POST"])
@require_auth
def add_template():
    d   = request.get_json()
    c   = get_user_db()
    cur = c.execute(
        "INSERT INTO templates(payee,category,entry_type,amount,day_of_month,"
        "is_automatic,notes,sort_order,account_id,transfer_account_id) VALUES(?,?,?,?,?,?,?,?,?,?) "
        "RETURNING id",
        (d.get("payee", ""), d.get("category", ""), d.get("entry_type", "debit"),
         float(d.get("amount", 0)), int(d["day_of_month"]) if d.get("day_of_month") else None,
         int(d.get("is_automatic", 0)),
         d.get("notes"), int(d.get("sort_order", 0)), int(d.get("account_id") or default_account_id(c)),
         (int(d.get("transfer_account_id")) if d.get("transfer_account_id") not in (None, "", "null") else None)))
    new_id = cur.fetchone()[0]
    c.commit()
    return jsonify(D(c.execute("SELECT * FROM templates WHERE id=?", (new_id,)).fetchone())), 201


@app.route("/api/templates/<int:tid>", methods=["PUT"])
@require_auth
def update_template(tid):
    d = request.get_json()
    c = get_user_db()
    fields, vals = [], []
    for f in ["payee", "category", "entry_type", "amount", "day_of_month",
              "is_automatic", "notes", "sort_order", "account_id", "transfer_account_id"]:
        if f not in d:
            continue
        fields.append(f"{f}=?")
        v = d[f]
        if f == "amount":
            v = float(v) if v is not None else 0
        elif f in ("is_automatic", "sort_order"):
            v = int(v) if v is not None else 0
        elif f == "day_of_month":
            v = int(v) if v else None
        elif f == "account_id":
            v = int(v) if v is not None else default_account_id(c)
        elif f == "transfer_account_id":
            v = int(v) if v not in (None, "", "null") else None
        vals.append(v)
    if not fields:
        return jsonify({"error": "no fields"}), 400
    vals.append(tid)
    c.execute(f"UPDATE templates SET {','.join(fields)} WHERE id=?", vals)
    _prune_orphan_payees(c)
    c.commit()
    return jsonify(D(c.execute("SELECT * FROM templates WHERE id=?", (tid,)).fetchone()))


@app.route("/api/templates/<int:tid>", methods=["DELETE"])
@require_auth
def del_template(tid):
    c = get_user_db()
    c.execute("DELETE FROM templates WHERE id=?", (tid,))
    _prune_orphan_payees(c)
    c.commit()
    return jsonify({"deleted": tid})


@app.route("/api/accounts")
@require_auth
def list_accounts():
    c = get_user_db()
    rows = c.execute("SELECT id,name,type,created_at FROM accounts ORDER BY id").fetchall()
    return jsonify([D(r) for r in rows])


@app.route("/api/accounts", methods=["POST"])
@require_auth
def create_account():
    d = request.get_json() or {}
    name = d.get("name", "").strip()
    acc_type = d.get("type", "checking").strip() or "checking"
    if not name:
        return jsonify({"error": "name is required"}), 400
    c = get_user_db()
    try:
        new_id = c.execute("INSERT INTO accounts(name,type) VALUES(?,?) RETURNING id",
                           (name, acc_type)).fetchone()[0]
        c.commit()
    except db.IntegrityError:
        return jsonify({"error": "account name already exists"}), 400
    row = c.execute("SELECT id,name,type,created_at FROM accounts WHERE id=?", (new_id,)).fetchone()
    return jsonify(D(row)), 201


@app.route("/api/accounts/<int:aid>", methods=["PUT"])
@require_auth
def update_account(aid):
    d = request.get_json() or {}
    fields, vals = [], []
    if "name" in d:
        name = d.get("name", "").strip()
        if not name:
            return jsonify({"error": "name is required"}), 400
        fields.append("name=?")
        vals.append(name)
    if "type" in d:
        fields.append("type=?")
        vals.append((d.get("type") or "checking").strip() or "checking")
    if not fields:
        return jsonify({"error": "no fields"}), 400
    vals.append(aid)
    c = get_user_db()
    try:
        c.execute(f"UPDATE accounts SET {','.join(fields)} WHERE id=?", vals)
        c.commit()
    except db.IntegrityError:
        return jsonify({"error": "account name already exists"}), 400
    row = c.execute("SELECT id,name,type,created_at FROM accounts WHERE id=?", (aid,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    return jsonify(D(row))


@app.route("/api/accounts/<int:aid>", methods=["DELETE"])
@require_auth
def delete_account(aid):
    c = get_user_db()
    if aid == default_account_id(c):
        return jsonify({"error": "cannot delete default account"}), 400
    ref = c.execute("SELECT COUNT(*) AS n FROM transactions WHERE account_id=? OR transfer_account_id=?", (aid, aid)).fetchone()
    if ref and ref["n"]:
        return jsonify({"error": "account is in use"}), 400
    c.execute("DELETE FROM accounts WHERE id=?", (aid,))
    c.commit()
    return jsonify({"deleted": aid})


# ──────────────────────────── Autocomplete API ───────────────────────────────

@app.route("/api/categories")
@require_auth
def list_categories():
    c = get_user_db()
    rows = c.execute("""
        SELECT category, subcategory FROM (
            SELECT category, subcategory FROM transactions WHERE category!=''
            UNION
            SELECT category, subcategory FROM payees WHERE category!=''
            UNION
            SELECT category, '' AS subcategory FROM templates WHERE category!=''
        ) AS c GROUP BY category, subcategory
        ORDER BY category, subcategory
    """).fetchall()
    hierarchy = {}
    for row in rows:
        cat = row["category"]
        sub = row["subcategory"] or ""
        if cat not in hierarchy:
            hierarchy[cat] = []
        if sub and sub not in hierarchy[cat]:
            hierarchy[cat].append(sub)
    return jsonify([
        {"category": cat, "subcategories": sorted(subs)}
        for cat, subs in sorted(hierarchy.items())
    ])


def _prune_orphan_payees(c):
    c.execute("""
        DELETE FROM payees
        WHERE name NOT IN (
            SELECT DISTINCT payee FROM transactions WHERE payee != ''
            UNION
            SELECT DISTINCT payee FROM templates   WHERE payee != ''
        )
    """)


@app.route("/api/payees")
@require_auth
def list_payees():
    c = get_user_db()
    rows = c.execute("SELECT id, name, category, subcategory FROM payees ORDER BY name").fetchall()
    return jsonify([D(r) for r in rows])


@app.route("/api/payees", methods=["POST"])
@require_auth
def create_payee():
    d = request.get_json() or {}
    name = (d.get("name") or "").strip()
    category = (d.get("category") or "").strip()
    subcategory = (d.get("subcategory") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    c = get_user_db()
    try:
        new_id = c.execute("INSERT INTO payees(name, category, subcategory) VALUES(?, ?, ?) RETURNING id",
                           (name, category, subcategory)).fetchone()[0]
        c.commit()
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    row = c.execute("SELECT id, name, category, subcategory FROM payees WHERE id=?", (new_id,)).fetchone()
    return jsonify(D(row)), 201


@app.route("/api/payees/<int:pid>", methods=["PUT"])
@require_auth
def update_payee(pid):
    d = request.get_json() or {}
    c = get_user_db()
    old = c.execute("SELECT id, name, category, subcategory FROM payees WHERE id=?", (pid,)).fetchone()
    if not old:
        return jsonify({"error": "not found"}), 404
    old_name = old["name"]
    new_name = d.get("name", old_name).strip() or old_name
    new_category = d.get("category", old["category"]) or ""
    new_subcategory = (d.get("subcategory", old["subcategory"]) or "").strip()
    try:
        c.execute("UPDATE payees SET name=?, category=?, subcategory=? WHERE id=?", (new_name, new_category, new_subcategory, pid))
        if new_name != old_name:
            c.execute("UPDATE transactions SET payee=? WHERE payee=?", (new_name, old_name))
            c.execute("UPDATE templates SET payee=? WHERE payee=?", (new_name, old_name))
        c.commit()
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    row = c.execute("SELECT id, name, category, subcategory FROM payees WHERE id=?", (pid,)).fetchone()
    return jsonify(D(row))


@app.route("/api/payees/<int:pid>/category", methods=["PUT"])
@require_auth
def update_payee_category(pid):
    """Update a payee's default category and optionally apply to existing transactions."""
    d = request.get_json() or {}
    c = get_user_db()
    payee_row = c.execute("SELECT * FROM payees WHERE id=?", (pid,)).fetchone()
    if not payee_row:
        return jsonify({"error": "not found"}), 404
    new_category = (d.get("category") or "").strip()
    new_subcategory = (d.get("subcategory") or "").strip()
    scope = d.get("scope", "none")  # 'none' | 'all' | 'matching_old'
    old_category = (d.get("old_category") or "").strip()
    old_subcategory = (d.get("old_subcategory") or "").strip()
    payee_name = payee_row["name"]
    c.execute("UPDATE payees SET category=?, subcategory=? WHERE id=?",
              (new_category, new_subcategory, pid))
    if scope == "all":
        c.execute(
            "UPDATE transactions SET category=?, subcategory=? WHERE payee=?",
            (new_category, new_subcategory, payee_name)
        )
    elif scope == "matching_old":
        c.execute(
            "UPDATE transactions SET category=?, subcategory=? WHERE payee=? AND category=? AND subcategory=?",
            (new_category, new_subcategory, payee_name, old_category, old_subcategory)
        )
    c.commit()
    return jsonify({"ok": True, "scope": scope})


@app.route("/api/payees/<int:pid>", methods=["DELETE"])
@require_auth
def delete_payee(pid):
    c = get_user_db()
    c.execute("DELETE FROM payees WHERE id=?", (pid,))
    c.commit()
    return jsonify({"deleted": pid})


# ──────────────────────────── Frontend ───────────────────────────────────────

@app.route("/")
def index():
    token   = request.cookies.get("ft_token")
    payload = decode_token(token) if token else None
    if not payload:
        return redirect(url_for("login_page"))
    return render_template("index.html",
                           current_user=payload["username"],
                           is_admin=payload["is_admin"])


# ──────────────────────────── Startup helpers ─────────────────────────────────

def init_users(data_dir: str) -> None:
    """Bootstrap the user DB on startup.

    Always ensures the schema exists.  Creates the admin user only when there
    are no users at all — handles both a completely missing users.db AND a
    users.db that was created but left empty (e.g. after a mid-init crash).

    If an old tracker.db exists at data_dir root it is copied into the new
    admin's UUID directory so existing data is not lost.
    """
    uc = open_users_db(data_dir)
    ensure_users_schema(uc)
    existing = list_users(uc)
    if existing:
        uc.close()
        return  # Normal subsequent startup — nothing to do

    # No users found — create the admin account
    admin_user = os.environ.get("ADMIN_USER", "admin")
    admin_pass = os.environ.get("ADMIN_PASSWORD", "")
    generated  = False
    if not admin_pass:
        admin_pass = generate_random_password()
        generated  = True

    admin = create_user(uc, admin_user, admin_pass, is_admin=True)
    uc.close()

    # Migrate any existing single-user tracker.db at the data root (SQLite only;
    # for PostgreSQL use scripts/sqlite_to_postgres.py)
    old_db = os.path.join(data_dir, "tracker.db")
    new_db = user_db_path(data_dir, admin["dir_name"])
    if not db.POSTGRES and os.path.exists(old_db):
        os.makedirs(user_data_dir(data_dir, admin["dir_name"]), exist_ok=True)
        shutil.copy2(old_db, new_db)
        print(f"  ✓  Migrated existing tracker.db → {admin['dir_name']}/tracker.db")

    print("")
    print("  ┌─ First-time setup ──────────────────────────────────────────")
    print(f"  │  Admin username : {admin_user}")
    if generated:
        print(f"  │  Admin password : {admin_pass}")
        print(f"  │                   ↑ SAVE THIS — it will not be shown again")
    else:
        print(f"  │  Admin password : (set via ADMIN_PASSWORD env var)")
    print(f"  │  Database       : {'PostgreSQL' if db.POSTGRES else data_dir}")
    print("  └─────────────────────────────────────────────────────────────")
    print("")


# ──────────────────────────── Entry point ────────────────────────────────────

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Finance Tracker")
    parser.add_argument(
        "--reset-admin-password", action="store_true",
        help="Reset the first admin user's password (uses ADMIN_PASSWORD env var or generates random)")
    parser.add_argument(
        "--list-users", action="store_true",
        help="Print all users in users.db (diagnostic tool)")
    args = parser.parse_args()

    if args.list_users:
        users_path = os.path.join(DATA_DIR, "users.db")
        if db.POSTGRES:
            print(f"\n  database      : PostgreSQL, schema {db.DB_SCHEMA or '(default)'}")
        else:
            print(f"\n  users.db path : {users_path}")
            print(f"  exists        : {os.path.exists(users_path)}")
        if db.POSTGRES or os.path.exists(users_path):
            uc    = open_users_db(DATA_DIR)
            users = list_users(uc)
            uc.close()
            print(f"  user count    : {len(users)}")
            for u in users:
                print(f"\n    id={u['id']}  username={u['username']}  "
                      f"is_admin={u['is_admin']}  dir={u['dir_name']}  "
                      f"created={u['created_at']}")
        print()
        sys.exit(0)

    if args.reset_admin_password:
        os.makedirs(DATA_DIR, exist_ok=True)
        uc = open_users_db(DATA_DIR)
        ensure_users_schema(uc)
        users = list_users(uc)
        if not users:
            # No users at all — run full init instead
            uc.close()
            print("  No users found — running first-time setup instead.")
            init_users(DATA_DIR)
            sys.exit(0)
        # Reset password for the first admin user (or first user if none are admin)
        admins = [u for u in users if u["is_admin"]]
        target = admins[0] if admins else users[0]
        new_pass  = os.environ.get("ADMIN_PASSWORD", "")
        generated = False
        if not new_pass:
            new_pass  = generate_random_password()
            generated = True
        update_password(uc, target["id"], new_pass)
        uc.close()
        print(f"\n  Password reset for user : {target['username']}")
        if generated:
            print(f"  New password           : {new_pass}")
            print(f"                           ↑ SAVE THIS")
        else:
            print(f"  New password           : (set via ADMIN_PASSWORD env var)")
        print()
        sys.exit(0)

    # Normal startup
    os.makedirs(DATA_DIR, exist_ok=True)
    init_secret(DATA_DIR)   # must come before any JWT operations
    init_users(DATA_DIR)

    print(f"\n  Finance Tracker v{APP_VERSION}  →  http://localhost:5757")
    print(f"  Data directory : {DATA_DIR}")
    print()
    app.run(host="0.0.0.0", port=5757, debug=True)
