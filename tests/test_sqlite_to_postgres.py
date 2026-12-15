"""scripts/sqlite_to_postgres.py: SQLite files in, the same data out through the app."""
import json
import os
import sqlite3
import sys

import pytest

import db

pytestmark = pytest.mark.skipif(not db.POSTGRES, reason="needs FINANCE_TRACKER_DATABASE_URL")


def _sqlite(path):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    return c


def test_copies_users_and_data_and_keeps_ids(tmp_path, capsys):
    import finance_tracker as ft
    from auth import init_secret
    from db_migrations import ensure_schema
    from unittest.mock import patch
    from users import ensure_users_schema, create_user, user_db_path
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
    from sqlite_to_postgres import migrate

    data_dir = str(tmp_path)
    uc = _sqlite(os.path.join(data_dir, "users.db"))
    ensure_users_schema(uc)
    create_user(uc, "gone", "pw")          # deleted later, so ids have a gap
    alice = create_user(uc, "alice", "pw")
    uc.execute("DELETE FROM users WHERE username='gone'")
    uc.commit()
    uc.close()

    os.makedirs(os.path.dirname(user_db_path(data_dir, alice["dir_name"])))
    c = _sqlite(user_db_path(data_dir, alice["dir_name"]))
    ensure_schema(c)
    c.execute("INSERT INTO accounts(name) VALUES('Savings')")
    c.execute("ALTER TABLE months ADD COLUMN balance_forward REAL")  # left by an old app version
    c.execute("INSERT INTO months(month,bf_estimated,balance_forward) VALUES('2026-03',12.5,99)")
    c.execute("INSERT INTO transactions(id,month,date,payee,amount,account_id) "
              "VALUES(41,'2026-03','2026-03-05','Rent',900,1)")
    c.commit()
    c.close()

    migrate(data_dir)
    assert "months.balance_forward is not in the current schema; not copied (1 of 1 rows" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        migrate(data_dir)  # second run refuses

    init_secret(data_dir)
    with patch.object(ft, "DATA_DIR", data_dir), ft.app.test_client() as cl:
        cl.post("/api/login", data=json.dumps({"username": "alice", "password": "pw"}),
                content_type="application/json")
        assert [(t["id"], t["payee"]) for t in cl.get("/api/transactions/all").get_json()] == [(41, "Rent")]
        assert [a["name"] for a in cl.get("/api/accounts").get_json()] == ["Checking", "Savings"]
        assert cl.get("/api/months/2026-03/balances").get_json()["bf_est"] == 12.5
        new = cl.post("/api/months/2026-03/transactions", json={"payee": "New", "amount": 1}).get_json()
        assert new["id"] == 42  # sequence moved past copied ids
    assert alice["id"] == 2  # tables are ft_u2_*, matching the kept id
