-- Local/CI stand-in for a shared PostgreSQL database: the schema belongs to
-- dbuser, and the app's login (finance) may only use and create in it.
--   docker run -d --name ft-pg -e POSTGRES_PASSWORD=postgres -p 55432:5432 \
--     -v "$PWD/tests/postgres_setup.sql:/docker-entrypoint-initdb.d/setup.sql:ro" postgres:17-alpine
CREATE ROLE dbuser LOGIN PASSWORD 'dbuser';
CREATE ROLE finance LOGIN PASSWORD 'finance';
CREATE SCHEMA finance_app AUTHORIZATION dbuser;
GRANT USAGE, CREATE ON SCHEMA finance_app TO finance;
-- unrelated tables that must keep working alongside the app's tables
SET ROLE dbuser;
CREATE TABLE finance_app.users (id int PRIMARY KEY, email text);
CREATE TABLE finance_app.transactions (id int PRIMARY KEY, note text);
INSERT INTO finance_app.users VALUES (1, 'unrelated@example.com');
RESET ROLE;
