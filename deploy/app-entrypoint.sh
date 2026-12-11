#!/bin/sh
set -eu

if [ "${DB_ENGINE:-}" != postgresql ] || [ "${DATABASE_URL_FILE:-}" != /run/kiwiki/app.dsn ]; then
    echo 'The PostgreSQL web and scanner require a private DSN file.' >&2
    exit 1
fi

umask 077
install -d -m 0700 -o 1000 -g 1000 /run/kiwiki
if [ -n "${KIWIKI_POSTGRES_ROLE_PASSWORD_FILE:-}" ]; then
    python - <<'PY' > /run/kiwiki/app.dsn
import os
from pathlib import Path

from psycopg import ProgrammingError
from psycopg.conninfo import make_conninfo

try:
    password = Path(os.environ["KIWIKI_POSTGRES_ROLE_PASSWORD_FILE"]).read_bytes().decode("utf-8").rstrip("\n")
    if not password.strip() or any(character in password for character in "\n\r\x00"):
        raise ValueError("empty password")
    print(make_conninfo(host="postgres", dbname="kiwiki", user="kiwiki_app", password=password))
except (OSError, ProgrammingError, ValueError):
    raise SystemExit("The PostgreSQL app password file must contain a valid password.") from None
PY
    chown 1000:1000 /run/kiwiki/app.dsn
    chmod 0400 /run/kiwiki/app.dsn
else
    install -m 0400 -o 1000 -g 1000 /run/secrets/postgres_app_dsn /run/kiwiki/app.dsn
fi

if [ -n "${SECRET_KEY_FILE:-}" ]; then
    if [ -n "${SECRET_KEY:-}" ]; then
        echo 'Set SECRET_KEY or SECRET_KEY_FILE.' >&2
        exit 1
    fi
    SECRET_KEY="$(cat "$SECRET_KEY_FILE")"
    if [ -z "$SECRET_KEY" ]; then
        echo 'The session key file must contain a key.' >&2
        exit 1
    fi
    export SECRET_KEY
fi

for directory in /app/cache /app/covers /app/logs /app/profile_images; do
    install -d -m 0750 -o 1000 -g 1000 "$directory"
done

exec gosu 1000:1000 "$@"
