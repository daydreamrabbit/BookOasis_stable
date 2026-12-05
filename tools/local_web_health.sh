# Shared by the container entrypoint and the direct installer.
wait_for_local_web_health() {
    local health_url="http://127.0.0.1:5930/health"
    local attempts=0
    local max_attempts="$1"

    while [ "$attempts" -lt "$max_attempts" ]; do
        if command -v curl >/dev/null 2>&1; then
            if curl --noproxy 127.0.0.1 --max-time 1 -fsS "$health_url" >/dev/null 2>&1; then
                return 0
            fi
        else
            if python3 - "$health_url" <<'PY' >/dev/null 2>&1
import sys
import urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(sys.argv[1], timeout=1):
    pass
PY
            then
                return 0
            fi
        fi

        attempts=$((attempts + 1))
        sleep 1
    done

    return 1
}
