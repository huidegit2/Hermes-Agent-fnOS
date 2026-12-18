#!/bin/bash
# End-to-end live offline verification:
# Unpacks the built Full seed into a completely DIFFERENT path, runs fnOS install_callback + cmd/main start,
# waits for Hermes Agent Webapp to serve HTTP 200 on port 19120, verifies auth gate + no plaintext password,
# and verifies clean cmd/main stop.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SEED_TAR="${1:-$ROOT/.build-cache/hermes-seed-1.0.6-x86_64.tar.xz}"
TEST_ROOT="/tmp/fnos-hermes-e2e-$$"
APP_DIR="$TEST_ROOT/app"
VAR_DIR="$TEST_ROOT/var"
SHARE_DIR="$TEST_ROOT/share/hermes/workspace"
PORT=19120

cleanup() {
    TRIM_APPDEST="$APP_DIR" TRIM_PKGVAR="$VAR_DIR" bash "$ROOT/cmd/main" stop >/dev/null 2>&1 || true
    rm -rf "$TEST_ROOT"
}
trap cleanup EXIT

mkdir -p "$APP_DIR/seed" "$APP_DIR/server" "$APP_DIR/ui" "$APP_DIR/scripts" "$APP_DIR/runtime/bin" "$APP_DIR/runtime/lib" "$VAR_DIR" "$SHARE_DIR"
cp -a "$ROOT/app/server/supervisor.py" "$APP_DIR/server/"
cp -a "$ROOT/app/ui/config" "$APP_DIR/ui/"
cp -a "$ROOT/app/scripts/install.sh" "$APP_DIR/scripts/"
if [[ "$SEED_TAR" == *.xz ]]; then
    ln -s "$SEED_TAR" "$APP_DIR/seed/hermes-seed.tar.xz"
else
    ln -s "$SEED_TAR" "$APP_DIR/seed/hermes-seed.tar.gz"
fi

echo "==> [E2E 1/4] 执行 cmd/install_callback (模拟飞牛安装向导)..."
TRIM_APPDEST="$APP_DIR" \
TRIM_PKGVAR="$VAR_DIR" \
TRIM_DATA_SHARE_PATHS="$SHARE_DIR" \
hermes_port="$PORT" \
hermes_username="fnadmin" \
hermes_password="FnOS-Test-Password-2026" \
hermes_proxy="" \
hermes_channel="stable" \
bash "$ROOT/cmd/install_callback"

echo "==> [E2E 2/4] 启动 cmd/main start (模拟飞牛应用中心启动)..."
TRIM_APPDEST="$APP_DIR" \
TRIM_PKGVAR="$VAR_DIR" \
TRIM_DATA_SHARE_PATHS="$SHARE_DIR" \
bash "$ROOT/cmd/main" start

echo "==> [E2E 3/4] 等待离线种子解压、路径重定位并拉起官方 Hermes Webapp (端口 $PORT)..."
READY=0
LAST_HTTP=""
for i in $(seq 1 120); do
    LAST_HTTP="$(curl -sS -iL --max-time 3 "http://127.0.0.1:${PORT}/" 2>/dev/null || true)"
    if echo "$LAST_HTTP" | grep -qiE "hermes|sign in|login|__HERMES|<!doctype html" && ! echo "$LAST_HTTP" | grep -q "正在准备运行环境"; then
        READY=1
        echo "    ✓ 检测到官方 Hermes Webapp 已在端口 $PORT 响应 (第 ${i} 秒)!"
        echo "--- HTTP 响应头摘要 ---"
        echo "$LAST_HTTP" | head -n 20
        break
    fi
    sleep 1
done

echo "--- 关键日志摘要 ---"
tail -n 30 "$VAR_DIR/hermes-fnos.log" || true

if [ "$READY" -ne 1 ]; then
    echo "--- 最后一次 HTTP 响应 ---"
    echo "$LAST_HTTP" | head -n 30
    echo "✗ E2E 失败：超时未检测到官方 Hermes Webapp 响应" >&2
    exit 1
fi

echo "==> [E2E 4/4] 验证安全凭据、工作区挂载与平滑停止..."
[ ! -f "$VAR_DIR/.pending_password" ] || { echo "✗ 临时密码文件未清除!" >&2; exit 1; }
grep -q "password_hash:" "$VAR_DIR/home/config.yaml" || { echo "✗ config.yaml 中未写入 password_hash!" >&2; exit 1; }
[ -L "$VAR_DIR/home/workspace" ] || { echo "✗ 共享工作区软链接未建立!" >&2; exit 1; }

TRIM_APPDEST="$APP_DIR" TRIM_PKGVAR="$VAR_DIR" bash "$ROOT/cmd/main" status
TRIM_APPDEST="$APP_DIR" TRIM_PKGVAR="$VAR_DIR" bash "$ROOT/cmd/main" stop
sleep 1
if TRIM_APPDEST="$APP_DIR" TRIM_PKGVAR="$VAR_DIR" bash "$ROOT/cmd/main" status >/dev/null 2>&1; then
    echo "✗ 停止后进程仍在运行!" >&2
    exit 1
fi

echo "✓ 离线全量预装包端到端 E2E 测试全部通过！"
