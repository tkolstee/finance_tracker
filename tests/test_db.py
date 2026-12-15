"""Backend layer: SQL rewriting for PostgreSQL, and per-user data isolation
(runs against whichever backend the suite is using)."""
import json

from db import translate, user_prefix
from helpers import create_txn


def test_translate_prefixes_tables_only_in_table_positions():
    q = ("SELECT t.month, a.name FROM transactions t LEFT JOIN accounts a ON a.id=t.account_id "
         "WHERE t.payee=? AND month IN (SELECT month FROM months)")
    assert translate(q, "ft_u7_") == (
        "SELECT t.month, a.name FROM ft_u7_transactions t LEFT JOIN ft_u7_accounts a "
        "ON a.id=t.account_id WHERE t.payee=%s AND month IN (SELECT month FROM ft_u7_months)")


def test_translate_ddl_and_writes():
    assert translate("CREATE TABLE IF NOT EXISTS payees (id INT)", "p_", False) == \
        "CREATE TABLE IF NOT EXISTS p_payees (id INT)"
    assert translate("INSERT INTO months(month) VALUES(?)", "p_") == \
        "INSERT INTO p_months(month) VALUES(%s)"
    assert translate("UPDATE templates SET payee=? WHERE payee=?", "p_") == \
        "UPDATE p_templates SET payee=%s WHERE payee=%s"
    assert translate("x REFERENCES users(id)", "ft_", False) == "x REFERENCES ft_users(id)"


def test_translate_escapes_percent_only_with_params():
    assert translate("SELECT 1 FROM payees WHERE name LIKE '%a%' AND id=?", "p_") == \
        "SELECT 1 FROM p_payees WHERE name LIKE '%%a%%' AND id=%s"
    assert translate("SELECT '%'", "p_", False) == "SELECT '%'"


def test_user_prefix_is_built_from_an_integer():
    assert user_prefix(12) == "ft_u12_"
    assert user_prefix("3") == "ft_u3_"


def test_users_do_not_see_each_others_data(client):
    import finance_tracker as ft
    from users import open_users_db, create_user

    anon = ft.app.test_client()

    create_txn(client, "2026-01", payee="Mine", amount=5, date="2026-01-02")
    uc = open_users_db(ft.DATA_DIR)
    create_user(uc, "other", "pw")
    uc.close()
    anon.post("/api/login", data=json.dumps({"username": "other", "password": "pw"}),
              content_type="application/json")

    assert anon.get("/api/transactions/all").get_json() == []
    create_txn(anon, "2026-01", payee="Theirs", amount=7, date="2026-01-03")
    assert [t["payee"] for t in client.get("/api/transactions/all").get_json()] == ["Mine"]
    assert [t["payee"] for t in anon.get("/api/transactions/all").get_json()] == ["Theirs"]
