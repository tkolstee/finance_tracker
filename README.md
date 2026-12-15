# Finance Tracker

Finance Tracker is a planning-first budgeting application for people who want a clear monthly money picture without the overhead of a full accounting system.

The core intention is simple:
- Help you plan a month before it happens.
- Help you track what actually happened during the month.
- Help you reconcile your records over time so your plan and reality stay aligned.

## Purpose and Intentions

Many personal finance tools focus heavily on historical reporting. Finance Tracker is designed around a practical monthly workflow:
1. Start with a recurring template of expected income and expenses.
2. Initialize a month from that plan.
3. Update each transaction as it moves from estimated to actual to reconciled.
4. Keep a live view of balances and net position while you work.

This is intended to make budgeting an active process, not a once-a-month spreadsheet task.

## What the App Does

At a high level, Finance Tracker supports:

- Monthly planning and tracking:
Create and manage month-specific transaction lists with separate income and expense sections.

- Recurring templates:
Build reusable recurring entries and apply them to new months.

- Status-driven transaction flow:
Move transactions through estimated, actual, and reconciled states as real-world activity occurs.

- Balance awareness:
Track running balances with both tabular summaries and visual trend views.

- Fast inline editing:
Edit dates, payees/sources, categories, amounts, notes, and flags directly in the tables.

- Guided data entry:
Use draft/ghost-row behavior, keyboard-first navigation, and suggestion pickers to enter data quickly.

- Template syncing:
Push month transaction changes back into template data when your recurring baseline evolves.

## Intended Audience

Finance Tracker is built for:

- Individuals and households who budget monthly and want a lightweight but structured workflow.
- Users who prefer hands-on control over categories, payees, and recurring assumptions.
- People who want a planning tool that still supports reconciliation discipline.

It is especially useful for users who currently maintain manual spreadsheets and want a faster interface without giving up visibility and control.

## Scope of This Document

This README is intentionally product-focused.

Technical architecture, deployment, and operational details are documented separately and will continue to evolve as the project is prepared for containerized deployment.

## Versioning And Migrations

Finance Tracker uses SemVer for the application release version. The current version lives in the root [VERSION](VERSION) file and is exposed by the app through `/api/meta`.

The rules are simple:

- Patch releases are backward-compatible bug fixes.
- Minor releases add backward-compatible features or endpoints.
- Major releases are reserved for breaking changes, especially schema changes that require data or code coordination.

SQLite schema changes are versioned separately from the app release version. The database stores its schema version in `PRAGMA user_version`, and the app applies ordered migrations on startup before serving requests. This keeps upgrades deterministic and makes the current schema state easy to inspect.

When you add a schema change:

1. Add a new migration function in [db_migrations.py](db_migrations.py).
2. Bump the schema version there.
3. Update `PG_BASELINE` (new PostgreSQL users) and add a matching step in `_ensure_pg_schema` (existing PostgreSQL users). On PostgreSQL the version is kept in each user's `ft_u<id>_schema_version` table.
4. Bump the app version in [VERSION](VERSION) if the release includes user-visible changes.
5. Run the app once so the migration applies before normal use.

Docker builds also carry the app version as image metadata and tag release images with the same SemVer value.

## API Access

Every endpoint under `/api/` accepts either a login session or an API key.

To create a key, sign in and open **API Keys** in the top bar (`/keys`). Give the key a name; the key itself (`ftk_…`) is shown once and cannot be retrieved later, so store it somewhere safe. Send it on each request:

```bash
curl -H "Authorization: Bearer ftk_…" https://your-host/api/accounts
```

A key acts as the user who created it, with two limits:

- It never has admin rights, even if its owner is an admin.
- It cannot list, create, or revoke API keys. Managing keys requires a signed-in session.

The keys page shows when each key was last used. Revoking a key takes effect immediately. Deleting a user deletes their keys. Only a SHA-256 hash of each key is stored.

## Run With Docker

Finance Tracker can run in Docker with a persistent SQLite database volume.
The container runs the Flask app with a modest Gunicorn setup: one worker with a small thread pool.

1. Build and start:

```bash
docker compose up --build -d
```

2. Open:

```text
http://localhost:5757
```

3. Stop:

```bash
docker compose down
```

The application stores its database in `FINANCE_TRACKER_DATA_DIR`, which is set to `/data` in the container.
With the provided `docker-compose.yml`, `/data` is backed by the named volume `finance_tracker_data`, so `tracker.db` is preserved across container restarts and image upgrades.

If you need to inspect the volume:

```bash
docker volume inspect finance_tracker_data
```

## Configuration

All settings are environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `FINANCE_TRACKER_DATA_DIR` | the app's directory (`/data` in Docker) | SQLite files, and `secret.key` with either database |
| `FINANCE_TRACKER_DATABASE_URL` | unset (SQLite) | PostgreSQL connection URL; see [PostgreSQL](#postgresql) |
| `FINANCE_TRACKER_DB_SCHEMA` | the login's default `search_path` | PostgreSQL schema for the app's tables |
| `FINANCE_TRACKER_SECRET` | generated and saved to `DATA_DIR/secret.key` | Login token signing key. If it doesn't persist, everyone is logged out on restart |
| `FINANCE_TRACKER_TOKEN_TTL` | `604800` (7 days) | Login lifetime in seconds |
| `ADMIN_USER` | `admin` | Admin username, used only on first start when there are no users |
| `ADMIN_PASSWORD` | random, printed once | Admin password on first start; also used by `--reset-admin-password` |

## PostgreSQL

By default data lives in SQLite files under `FINANCE_TRACKER_DATA_DIR`. To use PostgreSQL instead, set:

```bash
FINANCE_TRACKER_DATABASE_URL=postgresql://finance:PASSWORD@HOST:5432/DBNAME
FINANCE_TRACKER_DB_SCHEMA=finance_app
```

In the URL, percent-encode special characters in the password (`@` → `%40`, `:` → `%3A`, `/` → `%2F`, `#` → `%23`, `%` → `%25`), and add `?sslmode=require` to require TLS. Any libpq connection parameter can be added the same way.

The login needs only `USAGE` and `CREATE` on that schema. The app creates its tables there, all prefixed `ft_`, so they can sit next to unrelated tables:

- `ft_users`, `ft_api_keys`: shared.
- `ft_u<user id>_accounts`, `_months`, `_payees`, `_templates`, `_transactions`, `_schema_version`: one set per user, created on first use.

`FINANCE_TRACKER_DATA_DIR` is still used for `secret.key` unless `FINANCE_TRACKER_SECRET` is set.

To move existing SQLite data, stop the app, then with the same three variables set run:

```bash
python3 scripts/sqlite_to_postgres.py
```

It copies all users, keys and data in one transaction, keeping ids, and refuses to run if PostgreSQL already has users.

To run the tests against PostgreSQL locally:

```bash
docker run -d --name ft-pg -e POSTGRES_PASSWORD=postgres -p 55432:5432 \
  -v "$PWD/tests/postgres_setup.sql:/docker-entrypoint-initdb.d/setup.sql:ro" postgres:17-alpine
FINANCE_TRACKER_TEST_DATABASE_URL=postgresql://finance:finance@localhost:55432/postgres \
FINANCE_TRACKER_TEST_DB_SCHEMA=finance_app pytest
```

The tests drop and recreate the `ft_` tables in that schema, so they read only these `TEST_` variables and ignore the app's own `FINANCE_TRACKER_DATABASE_URL`. Never point them at a real database.

## GitHub Actions Publish

On every push to `main`, GitHub Actions builds the Docker image and pushes it to DockerHub.

Create these repository settings in GitHub:

- Repository variables:
	- `DOCKERHUB_USERNAME`: your DockerHub account name.
	- `DOCKERHUB_REPOSITORY`: the full image name to push, such as `yourname/finance-tracker`.
- Repository secret:
	- `DOCKERHUB_TOKEN`: a DockerHub access token with read and write access.

Use a DockerHub access token, not your account password. If your DockerHub account has two-factor authentication enabled, the token is required.
