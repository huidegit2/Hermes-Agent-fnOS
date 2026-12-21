#!/bin/bash
### Hermes Agent lightweight fnOS gateway watchdog (~2 MB RSS vs ~21 MB Python supervisor).
### Replaces supervisor.py in-place via os.execv() so TRIM_PKGVAR/hermes-supervisor.pid stays unchanged.

set -u
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

APP_DIR="${HERMES_APP_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
export HERMES_APP_DIR="$APP_DIR"
VAR_DIR="${TRIM_PKGVAR:-/tmp/hermes-agent-fnos}"
INSTALL_DIR="$VAR_DIR/hermes-agent"
RUNTIME_ENV="$VAR_DIR/.gateway-runtime.env"
CHILD_PID_FILE="$VAR_DIR/gateway-child.pid"
SUPERVISOR_PY="$APP_DIR/server/supervisor.py"

STOP_REQUESTED=0
CHILD_PID=""

log_msg() {
    printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

terminate_child() {
    if [ -z "$CHILD_PID" ]; then
        return 0
    fi
    if ! kill -0 "$CHILD_PID" 2>/dev/null; then
        return 0
    fi
    # Prefer killing the entire process group created by setsid so leaked tool subprocesses exit cleanly.
    kill -TERM -- "-$CHILD_PID" 2>/dev/null || kill -TERM "$CHILD_PID" 2>/dev/null || true
    local waited=0
    while kill -0 "$CHILD_PID" 2>/dev/null && [ "$waited" -lt 10 ]; do
        sleep 1
        waited=$((waited + 1))
    done
    if kill -0 "$CHILD_PID" 2>/dev/null; then
        kill -KILL -- "-$CHILD_PID" 2>/dev/null || kill -KILL "$CHILD_PID" 2>/dev/null || true
    fi
    wait "$CHILD_PID" 2>/dev/null || true
    CHILD_PID=""
    rm -f "$CHILD_PID_FILE" 2>/dev/null || true
}

on_signal() {
    STOP_REQUESTED=1
    log_msg "收到退出信号，正在平滑停止 Hermes Agent Gateway（含子进程组）..."
    terminate_child
    exit 0
}

trap on_signal TERM INT HUP

wait_for_update_lock_clear() {
    local waited=0
    local max_wait=180
    while [ "$STOP_REQUESTED" -eq 0 ] && [ "$waited" -lt "$max_wait" ]; do
        local busy=0
        local lp
        for lp in "$INSTALL_DIR/.git/hermes-update.lock" "$INSTALL_DIR/.hermes-update.lock"; do
            if [ -f "$lp" ]; then
                if command -v flock >/dev/null 2>&1; then
                    if ! flock -n "$lp" true 2>/dev/null; then
                        busy=1
                    fi
                fi
            fi
        done
        if [ "$busy" -eq 0 ]; then
            return 0
        fi
        sleep 2
        waited=$((waited + 2))
    done
}

load_runtime_env() {
    if [ -f "$RUNTIME_ENV" ]; then
        # shellcheck disable=SC1090
        . "$RUNTIME_ENV"
    fi
}

sync_before_respawn() {
    if [ -f "$SUPERVISOR_PY" ] && command -v python3 >/dev/null 2>&1; then
        if ! HERMES_APP_DIR="$APP_DIR" \
            TRIM_PKGVAR="$VAR_DIR" \
            TRIM_DATA_SHARE_PATHS="${TRIM_DATA_SHARE_PATHS:-}" \
            HERMES_REPO_URL="${HERMES_REPO_URL:-}" \
            UV_INDEX_URL="${UV_INDEX_URL:-}" \
            PIP_INDEX_URL="${PIP_INDEX_URL:-}" \
            python3 "$SUPERVISOR_PY" --sync-only; then
            log_msg "Gateway configuration sync failed; stopping watchdog to avoid starting with stale settings"
            exit 78
        fi
    fi
    load_runtime_env
}

load_runtime_env

BACKOFF=2
FIRST_RUN=1

while [ "$STOP_REQUESTED" -eq 0 ]; do
    if [ "$FIRST_RUN" -eq 0 ]; then
        sync_before_respawn
    fi
    FIRST_RUN=0

    HERMES_BIN="${HERMES_BIN:-$INSTALL_DIR/.hermes/bin/hermes}"
    if [ ! -x "$HERMES_BIN" ]; then
        log_msg "未找到可执行启动器 $HERMES_BIN，切换回 Python 引导器执行自愈..."
        if [ -f "$SUPERVISOR_PY" ] && command -v python3 >/dev/null 2>&1; then
            exec python3 "$SUPERVISOR_PY"
        fi
        exit 1
    fi

    log_msg "轻量守护启动 Hermes Agent Gateway + Webapp (0.0.0.0:${HERMES_PORT:-9120}, MALLOC_ARENA_MAX=${MALLOC_ARENA_MAX:-2}, LOWMEM=${HERMES_FNOS_LOWMEM:-1}, WEBAPP_DIST=${HERMES_WEBAPP_DIST:-<default>})..."
    STARTED_AT=$(date +%s)

    if command -v setsid >/dev/null 2>&1; then
        (cd "$INSTALL_DIR" && exec setsid "$HERMES_BIN" gateway run --replace) </dev/null &
    else
        (cd "$INSTALL_DIR" && exec "$HERMES_BIN" gateway run --replace) </dev/null &
    fi
    CHILD_PID=$!
    printf '%s\n' "$CHILD_PID" > "$CHILD_PID_FILE" 2>/dev/null || true

    wait "$CHILD_PID"
    RC=$?
    CHILD_PID=""
    rm -f "$CHILD_PID_FILE" 2>/dev/null || true

    if [ "$STOP_REQUESTED" -ne 0 ]; then
        exit 0
    fi

    # EX_CONFIG (78) means fatal auth/config refusal — do not spin forever.
    if [ "$RC" -eq 78 ]; then
        log_msg "Hermes Gateway 因配置或鉴权拒绝退出 (exit 78)，停止自动拉起。"
        exit 78
    fi

    NOW=$(date +%s)
    UPTIME=$((NOW - STARTED_AT))
    if [ "$UPTIME" -gt 60 ]; then
        BACKOFF=2
    fi

    log_msg "Hermes Gateway 已退出 (exit $RC，运行 ${UPTIME}s)，等待更新锁释放并在 ${BACKOFF}s 后自动拉起..."
    wait_for_update_lock_clear

    i=0
    while [ "$STOP_REQUESTED" -eq 0 ] && [ "$i" -lt "$BACKOFF" ]; do
        sleep 1
        i=$((i + 1))
    done

    BACKOFF=$((BACKOFF * 2))
    if [ "$BACKOFF" -gt 60 ]; then
        BACKOFF=60
    fi
done

exit 0
