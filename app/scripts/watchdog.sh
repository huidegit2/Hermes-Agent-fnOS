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
CHILD_GROUP=0

log_msg() {
    printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

terminate_child() {
    if [ -z "$CHILD_PID" ]; then
        return 0
    fi
    if [ "$CHILD_GROUP" -eq 1 ]; then
        kill -TERM -- "-$CHILD_PID" 2>/dev/null || kill -TERM "$CHILD_PID" 2>/dev/null || true
    else
        kill -TERM "$CHILD_PID" 2>/dev/null || true
    fi
    local waited=0
    while kill -0 "$CHILD_PID" 2>/dev/null && [ "$waited" -lt 10 ]; do
        sleep 1
        waited=$((waited + 1))
    done
    if [ "$CHILD_GROUP" -eq 1 ]; then
        kill -KILL -- "-$CHILD_PID" 2>/dev/null || true
    fi
    if kill -0 "$CHILD_PID" 2>/dev/null; then
        kill -KILL "$CHILD_PID" 2>/dev/null || true
    fi
    wait "$CHILD_PID" 2>/dev/null || true
    CHILD_PID=""
    CHILD_GROUP=0
    rm -f "$CHILD_PID_FILE" 2>/dev/null || true
}

on_signal() {
    STOP_REQUESTED=1
    log_msg "收到退出信号，正在平滑停止 Hermes Agent Gateway（含子进程组）..."
    terminate_child
    exit 0
}

trap on_signal TERM INT HUP

# The same Python entry point as the Rust watchdog waits for update locks,
# repairs the runtime and publishes a complete environment on every restart.
BACKOFF=2
FIRST_RUN=1
while [ "$STOP_REQUESTED" -eq 0 ]; do
    if [ "$FIRST_RUN" -eq 0 ]; then
        python3 "$SUPERVISOR_PY" --prepare </dev/null &
        CHILD_PID=$!
        wait "$CHILD_PID"
        RC=$?
        CHILD_PID=""
        if [ "$RC" -ne 0 ]; then
            log_msg "Gateway 配置或自检失败 (exit $RC)，停止自动拉起。"
            exit 78
        fi
    fi
    FIRST_RUN=0
    log_msg "轻量守护启动 Hermes Agent Gateway + Webapp…"
    STARTED_AT=$(date +%s)

    runner=(/bin/bash -ec 'source "$1"; exec "$HERMES_BIN" gateway run --replace' gateway "$RUNTIME_ENV")
    if command -v setsid >/dev/null 2>&1; then
        runner=(setsid "${runner[@]}")
    else
        runner=(python3 -c 'import os, sys; os.setsid(); os.execv(sys.argv[1], sys.argv[1:])' "${runner[@]}")
    fi
    CHILD_GROUP=1
    (cd "$INSTALL_DIR" && exec "${runner[@]}") </dev/null &
    CHILD_PID=$!
    printf '%s\n' "$CHILD_PID" > "$CHILD_PID_FILE" 2>/dev/null || true

    wait "$CHILD_PID"
    RC=$?
    if kill -TERM -- "-$CHILD_PID" 2>/dev/null; then
        sleep 0.2
        kill -KILL -- "-$CHILD_PID" 2>/dev/null || true
    fi
    CHILD_PID=""
    CHILD_GROUP=0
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
    if [ "$UPTIME" -ge 60 ]; then
        BACKOFF=2
    fi

    log_msg "Hermes Gateway 已退出 (exit $RC，运行 ${UPTIME}s)，等待更新锁释放并在 ${BACKOFF}s 后自动拉起..."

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
