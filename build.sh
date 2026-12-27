#!/bin/bash
#
# Build Hermes Agent native fnOS .fpk packages (Slim online-bootstrap OR Full offline-prebuilt):
#   ./build.sh slim x86   -> dist/com.hermes.agent-slim-x86_64.fpk
#   ./build.sh slim arm   -> dist/com.hermes.agent-slim-arm64.fpk
#   ./build.sh full x86   -> dist/com.hermes.agent-full-x86_64.fpk
#
# Optional env overrides:
#   VERSION, FNPACK_BIN, FNPACK_KEY, FNPACK_CERT, HERMES_SEED_TAR, HTTP_PROXY, HTTPS_PROXY
set -euo pipefail

MODE="${1:-slim}"
ARCH="${2:-x86}"

case "$MODE" in
    slim|full) ;;
    *) echo "Usage: $0 {slim|full} {x86|arm}" >&2; exit 1 ;;
esac

case "$ARCH" in
    x86|x86_64|amd64)
        PLATFORM=x86
        OUT_SUFFIX=x86_64
        UV_ARCH=x86_64-unknown-linux-gnu
        UV_SHA256="f68d291c75783122dad58ab77def0e13f3233f358731db5d6d7e8715603b928f"
        ;;
    arm|arm64|aarch64)
        PLATFORM=arm
        OUT_SUFFIX=arm64
        UV_ARCH=aarch64-unknown-linux-gnu
        UV_SHA256="4bb69cf95ed13f23713bb7bc09f241896ea0c75b7c557e615a20604b82f9c403"
        ;;
    *)
        echo "Usage: $0 {slim|full} {x86|arm}" >&2
        exit 1
        ;;
esac

UV_VERSION="${UV_VERSION:-0.13.5}"
FNPACK_VERSION="${FNPACK_VERSION:-1.3.4}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

VERSION="${VERSION:-$(awk -F= '$1 ~ /^version[[:space:]]*$/ {gsub(/[[:space:]]/, "", $2); print $2; exit}' manifest)}"
[ -n "$VERSION" ] || { echo "无法从 manifest 读取 version" >&2; exit 1; }

CACHE_ROOT="${HERMES_BUILD_CACHE:-$HOME/.cache/hermes-fnos-build}"
export HERMES_BUILD_CACHE="$CACHE_ROOT"
mkdir -p "$CACHE_ROOT" dist

echo "==> [1/6] 校验图标与打包必需文件 (mode=${MODE}, arch=${OUT_SUFFIX}, version=${VERSION})..."
for icon in ICON.PNG ICON_256.PNG app/ui/images/icon_64.png app/ui/images/icon_256.png; do
    [ -f "$icon" ] || { echo "缺少必需图标: $icon" >&2; exit 1; }
done
for required in manifest config/privilege config/resource app/ui/config \
    app/server/{supervisor,callbacks,deployment,gateway_env,offline_seed,webapp_config,webapp_dist,uninstall}.py \
    app/server/{portal_auth,portal_theme,portal_perf,portal_perf_hooks,portal_perf_http,portal_perf_models,portal_native}.py \
    app/server/{login.html,progress.html,portal.css} app/scripts/{install,watchdog}.sh \
    app/runtime/lowmem/sitecustomize.py cmd/main cmd/uninstall_init wizard/{install,config,uninstall}; do
    [ -e "$required" ] || { echo "缺少打包必需项: $required" >&2; exit 1; }
done

SEED_TAR=""
GENERATE_SEED=0
if [ "$MODE" = full ]; then
    SEED_TAR="${HERMES_SEED_TAR:-$CACHE_ROOT/hermes-seed-${VERSION}-${OUT_SUFFIX}.tar.xz}"
    if [ -f "$SEED_TAR" ]; then
        python3 scripts/validate_seed.py "$SEED_TAR" "$VERSION" "$OUT_SUFFIX"
    elif [ -n "${HERMES_SEED_TAR:-}" ]; then
        echo "HERMES_SEED_TAR 指定的文件不存在：$SEED_TAR" >&2
        exit 1
    elif [ "$PLATFORM" != x86 ] || [ "$(uname -m)" != x86_64 ]; then
        echo "自动生成 Full 种子需要 x86_64 主机和 x86 目标。请用 HERMES_SEED_TAR 指定匹配的种子。" >&2
        exit 1
    else
        GENERATE_SEED=1
    fi
fi

echo "==> [2/6] 准备内置 uv ${UV_VERSION} (${UV_ARCH})..."
UV_CACHE_DIR="$CACHE_ROOT/uv-${UV_VERSION}-${UV_ARCH}"
if [ ! -x "$UV_CACHE_DIR/uv" ]; then
    mkdir -p "$UV_CACHE_DIR"
    UV_TGZ="$CACHE_ROOT/uv-${UV_VERSION}-${UV_ARCH}.tar.gz"
    if [ ! -f "$UV_TGZ" ]; then
        curl -fSL "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${UV_ARCH}.tar.gz" -o "$UV_TGZ" \
            || curl -fSL "https://hermes-assets.nousresearch.com/pm/uv/${UV_VERSION}/uv-${UV_ARCH}.tar.gz" -o "$UV_TGZ"
    fi
    ACTUAL_SHA="$(sha256sum "$UV_TGZ" | awk '{print $1}')"
    if [ "$ACTUAL_SHA" != "$UV_SHA256" ]; then
        rm -f "$UV_TGZ"
        echo "uv SHA256 校验失败: expected=$UV_SHA256 actual=$ACTUAL_SHA" >&2
        exit 1
    fi
    TMP_UV="$(mktemp -d)"
    tar -xzf "$UV_TGZ" -C "$TMP_UV"
    UV_FOUND="$(find "$TMP_UV" -maxdepth 2 -name uv -type f | head -n 1)"
    cp "$UV_FOUND" "$UV_CACHE_DIR/uv"
    if [ -f "$(dirname "$UV_FOUND")/uvx" ]; then
        cp "$(dirname "$UV_FOUND")/uvx" "$UV_CACHE_DIR/uvx"
    fi
    chmod +x "$UV_CACHE_DIR"/uv*
    rm -rf "$TMP_UV"
fi

WEBAPP_TAR=""
if [ "$MODE" = "full" ]; then
    echo "==> [3/6] 准备 Full 离线预装种子包 (.tar.xz)..."
    if [ "$GENERATE_SEED" = 1 ]; then
        UV_VERSION="$UV_VERSION" bash "$ROOT/scripts/build_seed.sh" "$SEED_TAR" "$VERSION"
        python3 scripts/validate_seed.py "$SEED_TAR" "$VERSION" "$OUT_SUFFIX"
    else
        echo "    复用已有离线种子包: $SEED_TAR ($(du -h "$SEED_TAR" | awk '{print $1}'))"
    fi
else
    echo "==> [3/6] Slim 模式检查跨平台预编译静态 Webapp 前端..."
    WEBAPP_TAR="${HERMES_WEBAPP_TAR:-$CACHE_ROOT/webapp-dist-${VERSION}.tar.gz}"
    if [ -f "$WEBAPP_TAR" ]; then
        echo "    将内嵌预编译静态 Webapp 前端: $WEBAPP_TAR ($(du -h "$WEBAPP_TAR" | awk '{print $1}'))"
    else
        echo "    提示: 未找到 $WEBAPP_TAR，Slim 包首次启动将回退到本机编译 Webapp"
    fi
fi

echo "==> [4/6] 准备 fnpack..."
FNPACK_BIN="${FNPACK_BIN:-$(command -v fnpack || true)}"
if [ -z "$FNPACK_BIN" ] && [ -x "$HOME/.cache/aurora-fnpack-1.3.4/fnpack-1.3.4-linux-amd64" ]; then
    FNPACK_BIN="$HOME/.cache/aurora-fnpack-1.3.4/fnpack-1.3.4-linux-amd64"
fi
if [ -z "$FNPACK_BIN" ]; then
    case "$(uname -m)" in
        aarch64|arm64) FNPACK_HOST_ARCH=arm64 ;;
        *)             FNPACK_HOST_ARCH=amd64 ;;
    esac
    FNPACK_BIN="$CACHE_ROOT/fnpack-${FNPACK_VERSION}-linux-${FNPACK_HOST_ARCH}"
    if [ ! -x "$FNPACK_BIN" ]; then
        curl -fSL "https://static2.fnnas.com/fnpack/fnpack-${FNPACK_VERSION}-linux-${FNPACK_HOST_ARCH}" -o "$FNPACK_BIN"
        chmod +x "$FNPACK_BIN"
    fi
fi

echo "==> [5/6] 隔离目录打包 (mode=${MODE}, platform=${PLATFORM}, version=${VERSION})..."
STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "$STAGE_DIR"' EXIT

cp -a manifest ICON.PNG ICON_256.PNG app cmd config wizard "$STAGE_DIR/"
find "$STAGE_DIR/app" -type d -name __pycache__ -prune -exec rm -rf -- {} +
[ -f UPSTREAM_LICENSE ] && cp -a UPSTREAM_LICENSE "$STAGE_DIR/app/UPSTREAM_LICENSE"

# Ensure pure LF endings on all text scripts & configs inside staging
python3 - "$STAGE_DIR" <<'PY'
from pathlib import Path
import sys
root = Path(sys.argv[1])
targets = [
    root / "manifest",
    root / "config" / "privilege",
    root / "config" / "resource",
    root / "app" / "ui" / "config",
    *(root / "app" / "server").glob("*"),
    root / "app" / "scripts" / "install.sh",
    root / "app" / "scripts" / "watchdog.sh",
    root / "app" / "runtime" / "lowmem" / "sitecustomize.py",
]
targets += list((root / "cmd").glob("*"))
targets += list((root / "wizard").glob("*"))
for p in targets:
    if p.is_file():
        data = p.read_bytes()
        if data.startswith(b"\xef\xbb\xbf"):
            data = data[3:]
        data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        p.write_bytes(data)
PY

mkdir -p "$STAGE_DIR/app/runtime/bin" "$STAGE_DIR/app/runtime/lib"
if [ "${HERMES_BUILD_NATIVE:-1}" = 1 ]; then
    bash "$ROOT/scripts/build_native.sh" "$PLATFORM" "$STAGE_DIR/app"
fi
cp "$UV_CACHE_DIR/uv" "$STAGE_DIR/app/runtime/bin/uv"
[ -f "$UV_CACHE_DIR/uvx" ] && cp "$UV_CACHE_DIR/uvx" "$STAGE_DIR/app/runtime/bin/uvx"

# Bundle libatomic.so.1 fallback for x86_64 glibc Node 26 if present on host
if [ "$PLATFORM" = "x86" ] && [ -f /lib/x86_64-linux-gnu/libatomic.so.1 ]; then
    cp -L /lib/x86_64-linux-gnu/libatomic.so.1 "$STAGE_DIR/app/runtime/lib/libatomic.so.1"
fi

if [ "$MODE" = "full" ]; then
    mkdir -p "$STAGE_DIR/app/seed"
    if [[ "$SEED_TAR" == *.xz ]]; then
        cp "$SEED_TAR" "$STAGE_DIR/app/seed/hermes-seed.tar.xz"
    else
        cp "$SEED_TAR" "$STAGE_DIR/app/seed/hermes-seed.tar.gz"
    fi
elif [ -n "$WEBAPP_TAR" ] && [ -f "$WEBAPP_TAR" ]; then
    mkdir -p "$STAGE_DIR/app/seed"
    cp "$WEBAPP_TAR" "$STAGE_DIR/app/seed/webapp-dist.tar.gz"
fi

chmod +x "$STAGE_DIR"/cmd/* "$STAGE_DIR/app/server/supervisor.py" "$STAGE_DIR/app/scripts/install.sh" "$STAGE_DIR/app/scripts/watchdog.sh" "$STAGE_DIR"/app/runtime/bin/*

# Strip any accidental symlinks inside app/ (fnOS installer fails with code 10234 on dangling/relative symlinks)
find "$STAGE_DIR/app" -type l -delete 2>/dev/null || true
if [ -n "$(find "$STAGE_DIR/app" -type l -print -quit 2>/dev/null)" ]; then
    echo "打包失败: 检测到残留符号链接" >&2
    exit 1
fi

python3 - "$STAGE_DIR/manifest" "$PLATFORM" "$VERSION" "$MODE" <<'PY'
import sys
path, platform, version, mode = sys.argv[1:5]
lines = []
for line in open(path, encoding="utf-8"):
    key = line.split("=", 1)[0].strip()
    if key == "platform":
        line = f"platform              = {platform}\n"
    elif key == "version":
        line = f"version               = {version}\n"
    elif key == "desc" and mode == "full":
        line = line.replace("飞牛 fnOS 原生应用版", "飞牛 fnOS 原生全量预装版（内置离线运行时，安装即秒开，后续仍支持 hermes update 原地更新）")
    lines.append(line)
open(path, "w", encoding="utf-8").writelines(lines)
PY

if [ -n "${FNPACK_KEY:-}" ] && [ -n "${FNPACK_CERT:-}" ]; then
    (cd "$STAGE_DIR" && "$FNPACK_BIN" build --key "$FNPACK_KEY" --cert "$FNPACK_CERT")
else
    (cd "$STAGE_DIR" && "$FNPACK_BIN" build --nosign)
fi

FPK_OUT="$(ls -1 "$STAGE_DIR"/*.fpk | head -n 1)"

echo "==> [6/6] 输出产物..."
OUT_FILE="dist/com.hermes.agent-${MODE}-${OUT_SUFFIX}.fpk"
cp "$FPK_OUT" "$OUT_FILE"
rm -rf "$STAGE_DIR"
trap - EXIT

echo "构建完成: $OUT_FILE ($(du -h "$OUT_FILE" | awk '{print $1}'))"
