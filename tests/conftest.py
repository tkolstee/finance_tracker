"""Shared pytest fixtures for finance_tracker tests.

Each test function gets a fresh temporary data directory, a pre-created
test user, and an authenticated Flask test client.
"""
import json
import os
import pytest

# Tests drop the app's tables, so they never use the app's own database settings:
# only the TEST_ variables, which point at a throwaway database.
os.environ["FINANCE_TRACKER_DATABASE_URL"] = os.environ.get("FINANCE_TRACKER_TEST_DATABASE_URL", "")
os.environ["FINANCE_TRACKER_DB_SCHEMA"] = os.environ.get("FINANCE_TRACKER_TEST_DB_SCHEMA", "")
from unittest.mock import patch


@pytest.fixture(autouse=True)
def _fresh_postgres():
    """With FINANCE_TRACKER_DATABASE_URL set, drop the app's ft_* tables before
    each test. Other tables in the schema are left alone."""
    import db
    if not db.POSTGRES:
        return
    from psycopg import sql
    c = db.pg_connect(db.SHARED_PREFIX)
    names = [r["tablename"] for r in c.execute(
        r"SELECT tablename FROM pg_tables WHERE schemaname = current_schema() AND tablename LIKE 'ft\_%'")]
    if names:
        c.cursor().execute(sql.SQL("DROP TABLE {} CASCADE").format(
            sql.SQL(", ").join(sql.Identifier(n) for n in names)))
    c.commit()
    c.close()


@pytest.fixture
def client(tmp_path):
    """Authenticated Flask test client backed by a fresh per-test database."""
    import finance_tracker as ft
    from auth import init_secret
    from users import open_users_db, ensure_users_schema, create_user

    data_dir = str(tmp_path)
    init_secret(data_dir)

    uc = open_users_db(data_dir)
    ensure_users_schema(uc)
    create_user(uc, "testuser", "testpass")
    uc.close()

    ft.app.config["TESTING"] = True
    with patch.object(ft, "DATA_DIR", data_dir):
        with ft.app.test_client() as c:
            c.post(
                "/api/login",
                data=json.dumps({"username": "testuser", "password": "testpass"}),
                content_type="application/json",
            )
            yield c
