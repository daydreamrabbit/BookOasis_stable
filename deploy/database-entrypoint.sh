#!/bin/sh
set -eu

# Compose file secrets retain the host file permissions on some engines.
# Stage only these two secrets so the official postgres user can initialize the database.
install -d -m 0700 -o postgres -g postgres /run/kiwiki-db
install -m 0400 -o postgres -g postgres /run/secrets/postgres_bootstrap_password /run/kiwiki-db/bootstrap-password
install -m 0400 -o postgres -g postgres /run/secrets/postgres_app_password /run/kiwiki-db/app-password

if [ ! -s /run/kiwiki-db/bootstrap-password ] || [ ! -s /run/kiwiki-db/app-password ] ||
    [ "$(cat /run/kiwiki-db/bootstrap-password)" = "$(cat /run/kiwiki-db/app-password)" ]; then
    echo 'PostgreSQL app and bootstrap passwords must be nonempty and different.' >&2
    exit 1
fi

exec docker-entrypoint.sh "$@"
