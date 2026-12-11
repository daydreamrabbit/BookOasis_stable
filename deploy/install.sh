#!/usr/bin/env bash
set -euo pipefail

usage() {
    printf '%s\n' 'Usage: bash deploy/install.sh [--lan]' \
        'Set KIWIKI_POSTGRES_BIND_IP to a private address before using --lan.'
}

die() {
    printf '%s\n' "$1" >&2
    exit 1
}

if (( $# > 1 )); then
    usage >&2
    exit 2
fi

compose=(--project-name "${COMPOSE_PROJECT_NAME:-kiwiki-postgresql}" -f deploy/compose.yaml)
case "${1:-}" in
    "") ;;
    --lan)
        [[ -n "${KIWIKI_POSTGRES_BIND_IP:-}" ]] || die 'Set KIWIKI_POSTGRES_BIND_IP to use --lan.'
        compose+=(-f deploy/compose.lan.yaml)
        ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
esac

command -v docker >/dev/null 2>&1 || die 'Docker is required.'
docker compose version >/dev/null 2>&1 || die 'Docker Compose v2 is required.'
docker buildx version >/dev/null 2>&1 || die 'Docker Buildx is required.'
command -v openssl >/dev/null 2>&1 || die 'OpenSSL is required to create the installation secrets.'

project_dir="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)"
cd "$project_dir"

project_path() {
    case "$1" in
        /*) printf '%s\n' "$1" ;;
        *) printf '%s/%s\n' "$project_dir" "$1" ;;
    esac
}

export KIWIKI_POSTGRES_IMAGE="${KIWIKI_POSTGRES_IMAGE:-kiwiki:local}"
book_dir="${KIWIKI_POSTGRES_BOOK_DIR:-}"
export KIWIKI_POSTGRES_BOOK_DIR="$(project_path "${book_dir:-kiwiki_book}")"
export KIWIKI_POSTGRES_SECRETS_DIR="$(project_path "${KIWIKI_POSTGRES_SECRETS_DIR:-.kiwiki-postgresql-secrets}")"

if [[ -n "$book_dir" ]]; then
    [[ -d "$KIWIKI_POSTGRES_BOOK_DIR" ]] || die "Book directory does not exist at $KIWIKI_POSTGRES_BOOK_DIR."
else
    mkdir -p -m 0755 -- "$KIWIKI_POSTGRES_BOOK_DIR"
fi
(
    umask 077
    mkdir -p -- "$KIWIKI_POSTGRES_SECRETS_DIR"
    for name in postgres-bootstrap-password postgres-app-password kiwiki-session-key; do
        file="$KIWIKI_POSTGRES_SECRETS_DIR/$name"
        if [[ -L "$file" || ( -e "$file" && ! -f "$file" ) ]]; then
            die "Expected a regular secret file at $file."
        fi
        [[ -s "$file" ]] && continue

        password="$(openssl rand -hex 32)"
        if [[ -e "$file" ]]; then
            chmod 0600 -- "$file"
            [[ -s "$file" ]] || printf '%s\n' "$password" > "$file"
        else
            ( set -C; printf '%s\n' "$password" > "$file" )
        fi
    done
)

bake=(-f deploy/docker-bake.hcl --load --set "app.tags=$KIWIKI_POSTGRES_IMAGE")
if [[ -e .git ]] && revision="$(git rev-parse --verify HEAD 2>/dev/null)" && [[ "$revision" =~ ^[0-9a-f]{40}$ ]]; then
    bake+=(--set "app.args.KIWIKI_RELEASE_SHA=$revision")
fi

docker buildx bake "${bake[@]}" app
docker compose "${compose[@]}" up -d --wait
printf 'Kiwiki is ready on web port %s.\n' "${KIWIKI_POSTGRES_WEB_PORT:-5930}"
