\set ON_ERROR_STOP on
\getenv migrator_password MARKETPLACE_MIGRATOR_PASSWORD
\getenv app_password MARKETPLACE_APP_PASSWORD

SELECT format('CREATE ROLE %I', name)
FROM (VALUES ('marketplace_migrator'), ('marketplace_app')) AS roles(name)
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = name) \gexec

ALTER ROLE marketplace_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'migrator_password';
ALTER ROLE marketplace_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'app_password';

REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;
SELECT format('CREATE DATABASE %I', name)
FROM (VALUES ('marketplace'), ('marketplace_test')) AS databases(name)
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = name) \gexec

REVOKE ALL ON DATABASE marketplace, marketplace_test FROM PUBLIC;
GRANT CONNECT ON DATABASE marketplace, marketplace_test TO marketplace_migrator, marketplace_app;

\connect marketplace
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE EXTENSION IF NOT EXISTS postgis WITH SCHEMA public;
CREATE SCHEMA IF NOT EXISTS marketplace AUTHORIZATION marketplace_migrator;
GRANT USAGE ON SCHEMA marketplace TO marketplace_app;

\connect marketplace_test
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE EXTENSION IF NOT EXISTS postgis WITH SCHEMA public;
CREATE SCHEMA IF NOT EXISTS marketplace AUTHORIZATION marketplace_migrator;
GRANT USAGE ON SCHEMA marketplace TO marketplace_app;
