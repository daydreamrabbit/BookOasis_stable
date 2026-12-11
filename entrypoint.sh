#!/bin/bash
set -e

# Direct the PostgreSQL app to its dedicated image before touching bind mounts.
# Match the Python app: DBMS is read only when DB_ENGINE is unset.
DB_ENGINE_LOWER=$(printf '%s' "${DB_ENGINE-${DBMS-sqlite}}" | tr '[:upper:]' '[:lower:]')

case "$DB_ENGINE_LOWER" in
    postgres|postgresql)
        printf '%s\n' 'Run bash deploy/install.sh to start the PostgreSQL web and scanner.' >&2
        exit 1
        ;;
esac

# PUID와 PGID 환경변수 확인 (기본값: root=0)
PUID=${PUID:-0}
PGID=${PGID:-0}

# The largest usable Linux UID/GID is one below the reserved all-ones ID.
valid_linux_id() {
    [[ "$1" =~ ^\+?[0-9]+$ ]] && [ "$1" -le 4294967294 ] 2>/dev/null
}

if ! valid_linux_id "$PUID"; then
    echo "[Entrypoint] ERROR: PUID must be a numeric Linux user ID (0 to 4294967294)." >&2
    exit 1
fi
if [ "$PUID" -ne 0 ]; then
    if ! valid_linux_id "$PGID" || [ "$PGID" -eq 0 ]; then
        echo "[Entrypoint] ERROR: PGID must be a nonzero numeric Linux group ID when PUID is nonzero." >&2
        exit 1
    fi
    if getent passwd media_user >/dev/null && {
        ! [ "$(id -u media_user)" -eq "$PUID" ] || ! [ "$(id -g media_user)" -eq "$PGID" ];
    }; then
        echo "[Entrypoint] ERROR: existing media_user does not match PUID and PGID. Recreate the container with the configured IDs." >&2
        exit 1
    fi
fi

# Validate every Kiwiki bind target on each container start. Compose's
# volume-check service performs the same check before initial startup; this
# second layer also protects direct container restarts.
echo "[Entrypoint] Checking configured bind-mounted paths..."
if ! python3 /app/tools/check_volume_paths.py \
    /app/db /app/covers /app/cache /app/plugins /app/rclone /app/logs \
    /app/static/fonts/custom /book /data/comics; then
    echo "[Entrypoint] ERROR: one or more bind-mounted paths are unavailable; startup is blocked." >&2
    exit 1
fi
echo "[Entrypoint] Bind-mounted paths are accessible. Continuing startup."

# ─────────────────────────────────────────────────────────
# [공통] 데이터 디렉토리 권한 및 쓰기 가능 여부 사전 검증
# NAS(Synology, QNAP 등) 환경에서 bind mount 시
# 디렉토리가 read-only로 마운트되는 경우를 사전에 감지합니다.
# ─────────────────────────────────────────────────────────
DATA_DIRS="/app/db /app/covers /app/cache /app/logs /app/plugins /app/rclone"

# ── Graceful Shutdown을 위한 시그널 트랩 ──
WEB_IDENTITY=""
WORKER_IDENTITY=""

child_identity() {
    # Linux /proc stat stores the creation tick at field 22; comm may contain spaces.
    local pid="$1" stat
    local -a fields
    if IFS= read -r stat < "/proc/$pid/stat"; then
        read -r -a fields <<< "${stat##*) }"
        echo "$pid:${fields[19]}"
    fi
}

cleanup() {
    local status="${1:-0}"
    trap '' SIGTERM SIGINT
    echo "[Entrypoint] Stopping owned scanners before the web server..."
    python3 /app/utils/process_helper.py "$WORKER_IDENTITY" "$WEB_IDENTITY"
    echo "[Entrypoint] Graceful shutdown completed."
    exit "$status"
}

trap cleanup SIGTERM SIGINT

source "$(dirname "${BASH_SOURCE[0]}")/tools/local_web_health.sh"

start_worker_after_health() {
    local run_as_user="$1"

    (
        if wait_for_local_web_health 120; then
            echo "[Entrypoint] Web health detected. Starting scanner worker..."
        else
            echo "[Entrypoint] Web health timeout. Starting scanner worker anyway..."
        fi

        while true; do
            echo "[Entrypoint] Starting scanner worker process..."
            # setsid로 새 세션/프로세스 그룹을 만들어 웹 서버(gunicorn)와 분리한다.
            # (같은 그룹에 있으면 gunicorn 워커 재기동 시 신호가 이 그룹의 자식인
            #  lazy_scanner.py까지 새어 들어가 스캔이 중간에 죽는 문제가 있었다)
            if [ -n "$run_as_user" ]; then
                if setsid gosu "$run_as_user" python3 tools/scanner_worker.py >> /app/logs/media_server_worker.log 2>&1; then
                    worker_exit_code=0
                else
                    worker_exit_code=$?
                fi
            else
                if setsid python3 tools/scanner_worker.py >> /app/logs/media_server_worker.log 2>&1; then
                    worker_exit_code=0
                else
                    worker_exit_code=$?
                fi
            fi
            echo "[Entrypoint] Scanner worker exited (code: $worker_exit_code). Restarting in 2 seconds..."
            sleep 2
        done
    ) &
    WORKER_IDENTITY=$(child_identity "$!")
}

echo "[Entrypoint] 데이터 디렉토리 권한 확인 중..."
for dir in $DATA_DIRS; do
    # 디렉토리가 없으면 생성 시도
    if [ ! -d "$dir" ]; then
        mkdir -p "$dir" 2>/dev/null || {
            echo "[Entrypoint] ⚠️  디렉토리 생성 실패: $dir (권한을 확인하세요)"
            continue
        }
    fi
    # 쓰기 권한 보장 (호스트에서 read-only로 마운트된 경우 대비)
    chmod 755 "$dir" 2>/dev/null || true
done

# ─────────────────────────────────────────────────────────
# [플러그인 프레임워크 파일 시드] /app/plugins 는 사용자 데이터용 바인드 마운트라,
# 완전히 빈 호스트 폴더로 마운트되면 base.py 등 필수 프레임워크 파일이 컨테이너
# 안에서도 안 보여서 부팅 자체가 실패한다. 이미지 빌드 시 마운트에 가려지지 않는
# /app/_plugin_framework_defaults 에 보관해 둔 원본에서, "없는 파일만" 채워 넣는다
# 계약은 plugin_framework/에서 로드한다. 기존 base.py는 백업 후 호환 안내 파일로 바꾼다.
# ─────────────────────────────────────────────────────────
if [ -d "/app/_plugin_framework_defaults" ]; then
    mkdir -p /app/plugins/metadata 2>/dev/null || true
    for src in /app/_plugin_framework_defaults/*; do
        name=$(basename "$src")
        dest="/app/plugins/metadata/$name"
        if [ ! -e "$dest" ]; then
            cp -r "$src" "$dest" 2>/dev/null && \
                echo "[Entrypoint] 플러그인 프레임워크 파일 시드: $name" || \
                echo "[Entrypoint] ⚠️  플러그인 프레임워크 파일 시드 실패: $name"
        fi
    done
fi

if [ -f /app/plugin_framework/metadata_base.py ] && [ -f /app/_plugin_framework_defaults/base.py ] && ! cmp -s /app/_plugin_framework_defaults/base.py /app/plugins/metadata/base.py; then
    if [ -f /app/plugins/metadata/base.py ]; then
        cp -n /app/plugins/metadata/base.py /app/plugins/metadata/base.py.pre-framework 2>/dev/null || true
    fi
    cp /app/_plugin_framework_defaults/base.py /app/plugins/metadata/base.py 2>/dev/null || true
fi

if [ "$DB_ENGINE_LOWER" = "mariadb" ] || [ "$DB_ENGINE_LOWER" = "mysql" ]; then
    echo "[Entrypoint] 🚀 MariaDB 엔터프라이즈 데이터베이스 모드로 구동합니다."
    echo "[Entrypoint] MariaDB 서버($MARIADB_HOST:${MARIADB_PORT:-3306}) 연결 가능 여부 대기 중..."
    python3 - <<'PY' || true
import os, time, sys, pymysql
host = os.environ.get('MARIADB_HOST', '127.0.0.1')
port = int(os.environ.get('MARIADB_PORT', '3306') or '3306')
user = os.environ.get('MARIADB_USER', 'root')
password = os.environ.get('MARIADB_PASSWORD', '')
for i in range(60):
    try:
        conn = pymysql.connect(host=host, port=port, user=user, password=password, connect_timeout=2)
        conn.close()
        print(f"[Entrypoint] ✅ MariaDB 서버({host}:{port}) 연결 확인 완료.")
        sys.exit(0)
    except Exception as e:
        time.sleep(1)
print(f"[Entrypoint] ⚠️ MariaDB 서버({host}:{port}) 연결 대기 시간 초과. 서비스를 계속 기동합니다.")
PY
else
    # DB 디렉토리 실제 쓰기 가능 여부 테스트
    if ! touch /app/db/.write_test 2>/dev/null; then
        echo ""
        echo "=========================================================="
        echo " [Entrypoint] ❌ 치명적 오류: /app/db 디렉토리에 쓰기 권한이 없습니다."
        echo ""
        echo " 호스트에서 아래 명령을 실행한 후 컨테이너를 재시작하세요:"
        echo ""
        echo "   chmod -R 755 <host_db_path>"
        echo "   chmod 664 <host_db_path>/*.db 2>/dev/null || true"
        echo ""
        echo " Synology NAS 예시:"
        echo "   chmod -R 755 /volume1/docker/BookOasis/db"
        echo ""
        echo " 또는 docker-compose.yml에 PUID/PGID를 설정하세요:"
        echo "   environment:"
        echo "     - PUID=1000"
        echo "     - PGID=1000"
        echo "=========================================================="
        echo ""
        exit 1
    fi
    rm -f /app/db/.write_test

    # DB 파일 권한 보장 (파일이 있는 경우만)
    chmod 664 /app/db/*.db 2>/dev/null || true
    chmod 664 /app/db/*.db-wal 2>/dev/null || true
    chmod 664 /app/db/*.db-shm 2>/dev/null || true

    echo "[Entrypoint] ✅ 데이터 디렉토리 쓰기 권한 확인 완료"

    # ── [기동 전 DB 무결성 및 스키마 검사 가드] ──
    echo "[Entrypoint] 기동 전 데이터베이스 무결성(PRAGMA integrity_check) 검사 중..."
    if ! python3 /app/tools/sqlite_preflight.py /app/db; then
        echo "[Entrypoint] SQLite 기동 전 검사를 마치지 못했습니다."
        exit 1
    fi
fi

# ── [최신 스키마 강제 동기화 의무화] ──
echo "[Entrypoint] 데이터베이스 최신 스키마 자동 동기화(db_schema_updater.py) 실행 중..."
unset KIWIKI_SCHEMA_BOOT_RECEIPT BOOKOASIS_SCHEMA_BOOT_RECEIPT  # kiwiki-rename: keep (never trust an inherited receipt under either name)
if schema_boot_receipt=$(python3 tools/db_schema_updater.py --startup-receipt); then
    echo "[Entrypoint] ✅ 최신 스키마 동기화 완료."
else
    schema_boot_receipt=""
    echo "[Entrypoint] ⚠️  경고: 스키마 동기화 진행 중 오류가 발생했으나 기동을 계속합니다."
fi

# PUID가 0이 아니면 커스텀 유저를 생성하여 권한을 매핑
if [ "$PUID" -ne 0 ]; then
    echo "[Entrypoint] Running with PUID: $PUID and PGID: $PGID"
    
    # 컨테이너에 같은 GID의 그룹이 없을 때만 생성
    if ! getent group "$PGID" >/dev/null; then
        groupadd -g "$PGID" media_group
    fi
    
    # media_user 이름의 유저가 존재하지 않으면 PUID로 생성
    if ! getent passwd media_user >/dev/null; then
        useradd -u "$PUID" -g "$PGID" -m -s /bin/bash media_user
    fi

    # 데이터 디렉토리는 media_user와 해당 사용자의 기본 그룹에 귀속
    chown -R media_user: /app/db /app/covers /app/cache /app/logs /app/plugins /app/rclone 2>/dev/null || true
    
    # ── 도커 내부 스캐너 워커 프로세스 지연 기동 (웹 health 이후) ──
    echo "[Entrypoint] Worker launch scheduled (after web health) as media_user..."
    start_worker_after_health "media_user"
    
    # gosu를 사용하여 권한을 강등한 후 명령어 실행 (백그라운드)
    echo "[Entrypoint] Starting application as media_user..."
    KIWIKI_SCHEMA_BOOT_RECEIPT="$schema_boot_receipt" gosu media_user "$@" &
    WEB_PID=$!
    WEB_IDENTITY=$(child_identity "$WEB_PID")
else
    # PUID가 0이거나 설정되지 않은 경우 기본적으로 root로 실행
    echo "[Entrypoint] Running as root..."
    
    # ── 도커 내부 스캐너 워커 프로세스 지연 기동 (웹 health 이후) ──
    echo "[Entrypoint] Worker launch scheduled (after web health) as root..."
    start_worker_after_health ""
    
    # 백그라운드 구동
    KIWIKI_SCHEMA_BOOT_RECEIPT="$schema_boot_receipt" "$@" &
    WEB_PID=$!
    WEB_IDENTITY=$(child_identity "$WEB_PID")
fi

# 시그널을 받을 수 있도록 wait 명령으로 대기
if wait "$WEB_PID"; then
    cleanup 0
else
    cleanup "$?"
fi
