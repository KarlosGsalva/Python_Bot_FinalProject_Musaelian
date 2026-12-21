\set ON_ERROR_STOP on
\getenv bootstrap_password POSTGRES_PASSWORD
\getenv migrator_password NOTIFICATION_MIGRATOR_PASSWORD
\getenv app_password NOTIFICATION_APP_PASSWORD

SELECT (
    length(:'bootstrap_password') > 0
    AND length(:'migrator_password') > 0
    AND length(:'app_password') > 0
    AND :'bootstrap_password' <> :'migrator_password'
    AND :'bootstrap_password' <> :'app_password'
    AND :'migrator_password' <> :'app_password'
) AS passwords_valid \gset

\if :passwords_valid
\else
  DO $$
  BEGIN
    RAISE EXCEPTION 'Notification database initialization requires three nonempty, distinct passwords.';
  END
  $$;
\endif

SELECT format('CREATE ROLE %I', name)
FROM (VALUES ('notification_migrator'), ('notification_app')) AS roles(name)
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = name) \gexec

ALTER ROLE notification_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'migrator_password';
ALTER ROLE notification_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'app_password';

REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;
SELECT format('CREATE DATABASE %I', name)
FROM (VALUES ('notification'), ('notification_test')) AS databases(name)
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = name) \gexec

REVOKE ALL ON DATABASE notification, notification_test FROM PUBLIC;
GRANT CONNECT ON DATABASE notification, notification_test TO notification_migrator, notification_app;

\connect notification
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA IF NOT EXISTS notification AUTHORIZATION notification_migrator;
GRANT USAGE ON SCHEMA notification TO notification_app;

\connect notification_test
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA IF NOT EXISTS notification AUTHORIZATION notification_migrator;
GRANT USAGE ON SCHEMA notification TO notification_app;
