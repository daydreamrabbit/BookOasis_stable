#!/bin/sh
set -eu

app_password="$(cat "${KIWIKI_POSTGRES_ROLE_PASSWORD_FILE:-/run/secrets/postgres_app_password}")"
if [ -z "$app_password" ] || [ "$app_password" = "$(cat "${KIWIKI_POSTGRES_BOOTSTRAP_PASSWORD_FILE:-/run/secrets/postgres_bootstrap_password}")" ]; then
    printf '%s\n' 'PostgreSQL app and bootstrap passwords must be nonempty and different.' >&2
    exit 1
fi

# Supply the password through psql's environment instead of a command argument.
KIWIKI_PG_APP_PASSWORD="$app_password" psql -X --set=ON_ERROR_STOP=1 \
    --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv app_password KIWIKI_PG_APP_PASSWORD
SELECT format('CREATE ROLE kiwiki_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %L', :'app_password')
\gexec
SELECT format('ALTER DATABASE %I OWNER TO kiwiki_app', current_database())
\gexec
SELECT format('REVOKE CONNECT ON DATABASE %I FROM PUBLIC', current_database())
\gexec
SQL
