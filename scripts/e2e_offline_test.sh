#!/bin/bash
# End-to-end live offline verification:
# Unpacks a packaged Full FPK or a local seed into a completely DIFFERENT path, runs fnOS install_callback + cmd/main start,
# waits for Hermes Agent Webapp to serve HTTP 200 on port 19120, verifies auth gate + no plaintext password,
# and verifies clean cmd/main stop.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(awk -F= '$1 ~ /^version[[:space:]]*$/ {gsub(/[[:space:]]/, "", $2); print $2; exit}' "$ROOT/manifest")"
CACHE_ROOT="${HERMES_BUILD_CACHE:-$HOME/.cache/hermes-fnos-build}"
SEED_TAR="${1:-$CACHE_ROOT/hermes-seed-${VERSION}-x86_64.tar.xz}"
TEST_ROOT="$(mktemp -d /tmp/fnos-hermes-e2e-XXXXXXXX)"
CMD_DIR="$ROOT/cmd"
APP_DIR="$TEST_ROOT/app"
VAR_DIR="$TEST_ROOT/var"
SHARE_DIR="$TEST_ROOT/share/hermes/workspace"
PORT=19120

cleanup() {
    TRIM_APPDEST="$APP_DIR" TRIM_PKGVAR="$VAR_DIR" bash "$CMD_DIR/main" stop >/dev/null 2>&1 || true
    rm -rf "$TEST_ROOT"
}
trap cleanup EXIT

mkdir -p "$APP_DIR" "$VAR_DIR" "$SHARE_DIR"
if [[ "$SEED_TAR" == *.fpk ]]; then
    # Exercise the shipped scripts, runtime and seed without a second build.
    tar -xf "$SEED_TAR" -C "$TEST_ROOT" cmd app.tgz
    tar -xzf "$TEST_ROOT/app.tgz" -C "$APP_DIR"
    CMD_DIR="$TEST_ROOT/cmd"
    test -s "$APP_DIR/seed/hermes-seed.tar.xz" || test -s "$APP_DIR/seed/hermes-seed.tar.gz"
else
    cp -a "$ROOT/app/." "$APP_DIR/"
    mkdir -p "$APP_DIR/seed"
    if [ "${HERMES_BUILD_NATIVE:-1}" = 1 ]; then
        bash "$ROOT/scripts/build_native.sh" x86 "$APP_DIR"
    fi
    if [[ "$SEED_TAR" == *.xz ]]; then
        ln -s "$(realpath "$SEED_TAR")" "$APP_DIR/seed/hermes-seed.tar.xz"
    else
        ln -s "$(realpath "$SEED_TAR")" "$APP_DIR/seed/hermes-seed.tar.gz"
    fi
fi
EXPECTED_SUP=bash
if [ "${HERMES_BUILD_NATIVE:-1}" = 1 ] && [ "${HERMES_FNOS_NATIVE_WATCHDOG:-1}" = 1 ]; then
    EXPECTED_SUP=hermes-fnos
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
bash "$CMD_DIR/install_callback"

echo "==> [E2E 2/4] 启动 cmd/main start (模拟飞牛应用中心启动)..."
TRIM_APPDEST="$APP_DIR" \
TRIM_PKGVAR="$VAR_DIR" \
TRIM_DATA_SHARE_PATHS="$SHARE_DIR" \
bash "$CMD_DIR/main" start

echo "==> [E2E 3/4] 等待离线种子解压、路径重定位并拉起官方 Hermes Webapp (端口 $PORT)..."
READY=0
LAST_HTTP=""
for i in $(seq 1 120); do
    LAST_HTTP="$(curl -sS -iL --max-time 3 "http://127.0.0.1:${PORT}/" 2>/dev/null || true)"
    HTTP_CODE="$(awk '/^HTTP\// { code=$2 } END { print code }' <<< "$LAST_HTTP")"
    if [ "$HTTP_CODE" = "200" ] && grep -q '/auth/password-login' <<< "$LAST_HTTP"; then
        READY=1
        echo "    ✓ 检测到官方 Hermes Webapp 已在端口 $PORT 响应 (第 ${i} 秒)!"
        echo "--- HTTP 响应头摘要 ---"
        head -n 12 <<< "$LAST_HTTP"
        break
    fi
    sleep 1
done

echo "--- 关键日志摘要 ---"
tail -n 30 "$VAR_DIR/hermes-fnos.log" || true

if [ "$READY" -ne 1 ]; then
    echo "--- 最后一次 HTTP 响应 ---"
    head -n 20 <<< "$LAST_HTTP"
    echo "✗ E2E 失败：超时未检测到官方 Hermes Webapp 响应" >&2
    exit 1
fi

grep -q 'id="hermes-fnos-theme"' <<< "$LAST_HTTP" || { echo "Gateway 登录页未加载 fnOS 样式" >&2; exit 1; }
grep -q '管理员账号' <<< "$LAST_HTTP" && grep -q '管理员密码' <<< "$LAST_HTTP" || { echo "Gateway 登录页未完成简体中文化!" >&2; exit 1; }
GZIP_HDRS="$(curl -sS -I -L -H 'Accept-Encoding: gzip' --max-time 5 "http://127.0.0.1:${PORT}/" 2>/dev/null || true)"
grep -qi '^content-encoding:[[:space:]]*gzip' <<< "$GZIP_HDRS" || {
    GZIP_GET_HDRS="$(curl -sS -D - -o /dev/null -L -H 'Accept-Encoding: gzip' --max-time 5 "http://127.0.0.1:${PORT}/" 2>/dev/null || true)"
    grep -qi '^content-encoding:[[:space:]]*gzip' <<< "$GZIP_GET_HDRS" || { echo "Gateway 未启用 GZip 压缩响应!" >&2; echo "$GZIP_GET_HDRS" >&2; exit 1; }
}
echo "==> [E2E 4/4] 验证轻量守护、中文默认、低内存配置、安全凭据与平滑停止..."
[ ! -f "$VAR_DIR/.pending_password" ] || { echo "✗ 临时密码文件未清除!" >&2; exit 1; }
grep -q "password_hash:" "$VAR_DIR/home/config.yaml" || { echo "✗ config.yaml 中未写入 password_hash!" >&2; exit 1; }
grep -qE "language:[[:space:]]*['\"]?zh['\"]?" "$VAR_DIR/home/config.yaml" || { echo "✗ config.yaml 中未写入默认简体中文 language: zh!" >&2; exit 1; }
grep -q "qqbot" "$VAR_DIR/home/config.yaml" || { echo "✗ config.yaml 中未写入首次低内存插件精简项!" >&2; exit 1; }
[ -f "$VAR_DIR/.fnos_defaults_applied" ] || { echo "✗ 缺少 .fnos_defaults_applied 标记!" >&2; exit 1; }
[ -L "$VAR_DIR/home/workspace" ] || { echo "✗ 共享工作区软链接未建立!" >&2; exit 1; }
grep -q 'id="hermes-fnos-i18n-guard"' "$VAR_DIR/hermes-agent/apps/desktop/dist-webapp/index.html" \
    || grep -q 'id="hermes-fnos-i18n-guard"' "$VAR_DIR/packaged-webapp/dist-webapp/index.html" \
    || { echo "✗ dist-webapp/index.html 未注入防重置 i18n 守卫脚本!" >&2; exit 1; }

SUP_PID="$(cat "$VAR_DIR/hermes-supervisor.pid")"
SUP_COMM="$(cat "/proc/$SUP_PID/comm" 2>/dev/null || true)"
SUP_RSS_KB="$(awk '/VmRSS:/ {print $2}' "/proc/$SUP_PID/status" 2>/dev/null || echo 0)"
CHILD_PID="$(cat "$VAR_DIR/gateway-child.pid" 2>/dev/null || true)"
CHILD_RSS_KB="$(awk '/VmRSS:/ {print $2}' "/proc/$CHILD_PID/status" 2>/dev/null || echo 0)"
echo "    ✓ 守护进程 PID=$SUP_PID comm=$SUP_COMM RSS=$((SUP_RSS_KB / 1024)) MB | Gateway PID=$CHILD_PID RSS=$((CHILD_RSS_KB / 1024)) MB"
[ "$SUP_COMM" = "$EXPECTED_SUP" ] || { echo "✗ 守护进程应为 $EXPECTED_SUP (当前 comm=$SUP_COMM)!" >&2; exit 1; }
if [ "${HERMES_BUILD_NATIVE:-1}" = 1 ] && [ "${HERMES_FNOS_NATIVE_CATALOG:-1}" = 1 ]; then
    grep -q '_fnos_catalog.abi3.so' "/proc/$CHILD_PID/maps" || { echo 'Gateway 未载入原生扩展' >&2; exit 1; }
    grep -qF 'fnOS catalog: extension loaded' "$VAR_DIR/hermes-fnos.log" || { echo '缺少原生组件启动诊断' >&2; exit 1; }
fi

TRIM_APPDEST="$APP_DIR" TRIM_PKGVAR="$VAR_DIR" bash "$CMD_DIR/main" status
TRIM_APPDEST="$APP_DIR" TRIM_PKGVAR="$VAR_DIR" bash "$CMD_DIR/main" stop
sleep 1
if TRIM_APPDEST="$APP_DIR" TRIM_PKGVAR="$VAR_DIR" bash "$CMD_DIR/main" status >/dev/null 2>&1; then
    echo "✗ 停止后进程仍在运行!" >&2
    exit 1
fi
if [ -n "$CHILD_PID" ] && kill -0 "$CHILD_PID" 2>/dev/null; then
    echo "✗ 停止后 Gateway 子进程仍在运行!" >&2
    exit 1
fi

# Use the actual managed config writer on an existing installation.
TRIM_APPDEST="$APP_DIR" TRIM_PKGVAR="$VAR_DIR" hermes_port="$PORT" hermes_username="renamed-user" hermes_password="" bash "$CMD_DIR/config_callback"
HERMES_APP_DIR="$APP_DIR" TRIM_PKGVAR="$VAR_DIR" TRIM_DATA_SHARE_PATHS="$SHARE_DIR" python3 "$APP_DIR/server/supervisor.py" --prepare
[ ! -e "$VAR_DIR/.pending_username" ]
python3 - "$VAR_DIR" "$APP_DIR/server" <<'PYTHON'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from portal_auth import _config_credentials
var = Path(sys.argv[1])
assert _config_credentials(var / 'home/config.yaml')[0] == 'renamed-user'
for link in (var / 'home/tools/uv-python').glob('cpython-*'):
    if link.is_symlink():
        assert link.is_dir(), f'Unresolved Python alias: {link}'
PYTHON

echo "✓ 离线全量预装包端到端 E2E 测试全部通过！"
