"""
Database backend selection.

SQLite (default): DATA_DIR/users.db plus DATA_DIR/<dir_name>/tracker.db per user.

PostgreSQL: set FINANCE_TRACKER_DATABASE_URL (and usually FINANCE_TRACKER_DB_SCHEMA).
Every table lives in that one schema, so it can share it with unrelated tables:
    ft_users, ft_api_keys                      shared
    ft_u<user id>_transactions, _months, ...   one set per user

The app's SQL is written for SQLite with bare table names. PgConnection.execute
rewrites the known table names to their prefixed form and ? placeholders to %s.
"""
import os, re, sqlite3

import psycopg
from psycopg import sql

DATABASE_URL = os.environ.get("FINANCE_TRACKER_DATABASE_URL", "")
DB_SCHEMA    = os.environ.get("FINANCE_TRACKER_DB_SCHEMA", "")
POSTGRES     = bool(DATABASE_URL)

IntegrityError = (sqlite3.IntegrityError, psycopg.IntegrityError)

SHARED_PREFIX = "ft_"
TABLES = ("months", "transactions", "templates", "accounts", "payees",
          "schema_version", "users", "api_keys")

# Only rewrite a name where SQL syntax puts a table, never a column or literal.
_TABLE_RE = re.compile(
    r"\b(FROM|JOIN|INTO|UPDATE|TABLE|EXISTS|REFERENCES)(\s+)(" + "|".join(TABLES) + r")\b",
    re.IGNORECASE,
)


def user_prefix(user_id) -> str:
    return f"ft_u{int(user_id)}_"


def translate(query: str, prefix: str, has_params: bool = True) -> str:
    query = _TABLE_RE.sub(lambda m: f"{m[1]}{m[2]}{prefix}{m[3]}", query)
    if has_params:  # psycopg only parses placeholders (and %%) when params are given
        query = query.replace("%", "%%").replace("?", "%s")
    return query


class Row(dict):
    """A dict row that, like sqlite3.Row, also answers row[0]."""
    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _row_factory(cursor):
    names = [c.name for c in cursor.description or ()]
    return lambda values: Row(zip(names, values))


class PgConnection(psycopg.Connection):
    table_prefix = SHARED_PREFIX

    def execute(self, query, params=None, **kwargs):
        return super().execute(translate(query, self.table_prefix, params is not None),
                               params, **kwargs)

    def executescript(self, script):
        return self.execute(script)


def pg_connect(table_prefix: str) -> PgConnection:
    conn = PgConnection.connect(DATABASE_URL, row_factory=_row_factory)
    conn.table_prefix = table_prefix
    if DB_SCHEMA:
        # Only this schema: tables are never created in (or read from) public.
        conn.cursor().execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(DB_SCHEMA)))
        conn.commit()
    return conn
