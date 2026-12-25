#!/bin/bash
#
# Build a relocatable offline-ready Hermes Agent seed tarball (hermes-seed.tar.gz)
# containing:
#   - hermes-agent/ (official git checkout at v<VERSION>, .venv, .hermes/bin, apps/desktop/dist-webapp)
#   - home/tools/   (pm-managed Python 3.14, uv, Node 26, pnpm, ripgrep)
#   - .seed-meta.json (records build_var_dir for instant first-boot path relocation)
#
# Usage: ./scripts/build_seed.sh <output_tar_gz> <version>
set -euo pipefail

OUT_TAR="${1:?Usage: $0 <output_tar_gz> <version>}"
VERSION="${2:-1.0.8}"
UPSTREAM_VERSION="${VERSION%%-*}"
UV_VERSION="${UV_VERSION:-0.13.5}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CACHE_ROOT="${HERMES_BUILD_CACHE:-$HOME/.cache/hermes-fnos-build}"
mkdir -p "$CACHE_ROOT"

REAL_HOME="$HOME"
mkdir -p "$REAL_HOME/.cache"
BUILD_VAR="$(mktemp -d "$REAL_HOME/.cache/hermes-fnos-seed.XXXXXXXX")"
trap 'rm -rf -- "$BUILD_VAR"' EXIT
mkdir -p "$BUILD_VAR/userhome/.local/bin" "$BUILD_VAR/home/tools" "$BUILD_VAR/cache" "$BUILD_VAR/tmp" "$REAL_HOME/.cache/hermes-uv-cache"

export HOME="$BUILD_VAR/userhome"
export XDG_CONFIG_HOME="$HOME/.config"
export XDG_DATA_HOME="$HOME/.local/share"
export XDG_CACHE_HOME="$BUILD_VAR/cache"
export TMPDIR="$BUILD_VAR/tmp"
export HERMES_HOME="$BUILD_VAR/home"
export HERMES_RUNTIME_DIR="$BUILD_VAR/home/tools"
export UV_CACHE_DIR="$REAL_HOME/.cache/hermes-uv-cache"
export UV_PYTHON_INSTALL_DIR="$BUILD_VAR/home/tools/uv-python"
# Only set npm_config_registry if explicitly requested by caller (GitHub Actions runners reach npmjs directly at gigabit speed)
if [ -n "${npm_config_registry:-}" ]; then
    export npm_config_registry
fi
export PYTHONUTF8=1
export CI=1
unset FNPACK_KEY FNPACK_CERT

echo "==> [Seed 1/5] 准备 Hermes Agent v${UPSTREAM_VERSION} 源码目录 (包版本 ${VERSION})..."
EXT4_SRC="$REAL_HOME/.cache/hermes-src-v${UPSTREAM_VERSION}"
if [ ! -d "$EXT4_SRC/.git" ]; then
    mkdir -p "$REAL_HOME/.cache"
    if [ -d "$CACHE_ROOT/hermes-agent-src/.git" ]; then
        cp -a "$CACHE_ROOT/hermes-agent-src" "$EXT4_SRC"
    else
        git clone --depth 1 --branch "v${UPSTREAM_VERSION}" https://github.com/NousResearch/hermes-agent.git "$EXT4_SRC"
    fi
fi
PIN="$(git -C "$EXT4_SRC" rev-parse --verify "refs/tags/v$UPSTREAM_VERSION^{commit}")"
if [ "$(git -C "$EXT4_SRC" rev-parse HEAD)" != "$PIN" ] || [ -n "$(git -C "$EXT4_SRC" status --porcelain)" ]; then
    echo "缓存源码不是干净的 v$UPSTREAM_VERSION，请检查 $EXT4_SRC" >&2
    exit 1
fi
cp -a "$EXT4_SRC" "$BUILD_VAR/hermes-agent"

echo "==> [Seed 2/5] 预置已校验的工具链归档 (uv / Python 3.14 / Node 26 / ripgrep)..."
stage_fetch_cache() {
    local src="$1" fname="$2"
    if [ -f "$src" ]; then
        local sha
        sha="$(sha256sum "$src" | awk '{print $1}')"
        mkdir -p "$HERMES_RUNTIME_DIR/fetch-${sha}"
        cp "$src" "$HERMES_RUNTIME_DIR/fetch-${sha}/${fname}"
        echo "    cached fetch-${sha:0:12} -> ${fname}"
    fi
}

stage_fetch_cache "$CACHE_ROOT/uv-${UV_VERSION}-x86_64-unknown-linux-gnu.tar.gz" "uv-x86_64-unknown-linux-gnu.tar.gz"
stage_fetch_cache "$CACHE_ROOT/pm-dl/python.tar.gz" "cpython-3.14.9+20261021-x86_64-unknown-linux-gnu-install_only.tar.gz"
stage_fetch_cache "$CACHE_ROOT/pm-dl/node.tar.xz" "node-v26.12.1-linux-x64.tar.xz"
stage_fetch_cache "$CACHE_ROOT/pm-dl/ripgrep.tar.gz" "ripgrep-15.2.0-x86_64-unknown-linux-musl.tar.gz"
stage_fetch_cache "$CACHE_ROOT/pm-dl/ffmpeg.tar.xz" "ffmpeg-n9.0.1-11-ge47273f4d9-linux64-gpl-9.0.tar.xz"
stage_fetch_cache "$CACHE_ROOT/pm-dl/npm-12.2.2.tgz" "npm-12.2.2.tgz"
stage_fetch_cache "$CACHE_ROOT/pm-dl/exe.linux-x64-12.15.0.tgz" "exe.linux-x64-12.15.0.tgz"
stage_fetch_cache "$CACHE_ROOT/pm-dl/pnpm-12.15.0.tgz" "pnpm-12.15.0.tgz"

# Also stage uv binary directly in its slot
if [ -x "$CACHE_ROOT/uv-${UV_VERSION}-x86_64-unknown-linux-gnu/uv" ]; then
    mkdir -p "$HERMES_RUNTIME_DIR/uv-${UV_VERSION}-linux-x64"
    cp "$CACHE_ROOT/uv-${UV_VERSION}-x86_64-unknown-linux-gnu/uv" "$HERMES_RUNTIME_DIR/uv-${UV_VERSION}-linux-x64/uv"
    chmod +x "$HERMES_RUNTIME_DIR/uv-${UV_VERSION}-linux-x64/uv"
fi

# Extract standalone Python 3.14 as bootstrap interpreter if cached locally
BOOT_PY=""
if [ -f "$CACHE_ROOT/pm-dl/python.tar.gz" ]; then
    TMP_PY="$BUILD_VAR/tmp/boot-py"
    mkdir -p "$TMP_PY"
    tar -xzf "$CACHE_ROOT/pm-dl/python.tar.gz" -C "$TMP_PY"
    BOOT_PY="$(find "$TMP_PY" -maxdepth 3 -path '*/bin/python3.14' -type f | head -n 1)"
    [ -n "$BOOT_PY" ] || BOOT_PY="$(find "$TMP_PY" -maxdepth 3 -path '*/bin/python3' | head -n 1)"
    echo "    bootstrap Python: ${BOOT_PY:-<none>}"
fi

echo "==> [Seed 3/5] 安装 Python 依赖并构建 Hermes 启动器与 Webapp 前端..."
if [ -n "$BOOT_PY" ] && [ -x "$BOOT_PY" ]; then
    (cd "$BUILD_VAR/hermes-agent" && "$BOOT_PY" -m pm.cli install --without agent-browser --without cua-driver)
    mkdir -p "$HERMES_HOME"/{cron,sessions,logs,pairing,hooks,image_cache,audio_cache,memories,skills}
    [ -f "$BUILD_VAR/hermes-agent/.env.example" ] && cp "$BUILD_VAR/hermes-agent/.env.example" "$HERMES_HOME/.env"
    [ -f "$BUILD_VAR/hermes-agent/cli-config.yaml.example" ] && cp "$BUILD_VAR/hermes-agent/cli-config.yaml.example" "$HERMES_HOME/config.yaml"
    (cd "$BUILD_VAR/hermes-agent" && "$BOOT_PY" -I -B -X utf8 hermes_cli/source_completion.py --source "$BUILD_VAR/hermes-agent")
else
    # The repository stage follows the newest release. Keep the exact tag already cloned.
    for stage in prerequisites venv python-deps config products complete; do
        bash "$ROOT/app/scripts/install.sh" --stage "$stage" \
            --non-interactive --dir "$BUILD_VAR/hermes-agent" --hermes-home "$BUILD_VAR/home" \
            --channel stable --skip-browser --skip-computer-use --no-gateway-service
    done
fi

HERMES_BIN="$BUILD_VAR/hermes-agent/.hermes/bin/hermes"
[ -x "$HERMES_BIN" ] || { echo "Seed 构建失败: 缺少 $HERMES_BIN" >&2; exit 1; }

if [ ! -f "$BUILD_VAR/hermes-agent/apps/desktop/dist-webapp/index.html" ]; then
    (cd "$BUILD_VAR/hermes-agent" && "$HERMES_BIN" webapp --build-only)
fi
[ -f "$BUILD_VAR/hermes-agent/apps/desktop/dist-webapp/index.html" ] || {
    echo "Seed 构建失败: 缺少 apps/desktop/dist-webapp/index.html" >&2
    exit 1
}

# Record update channel = stable so future `hermes update` tracks official releases
(cd "$BUILD_VAR/hermes-agent" && "$HERMES_BIN" update --set-channel stable || true)

if [ "$(git -C "$BUILD_VAR/hermes-agent" rev-parse HEAD)" != "$PIN" ]; then
    echo "种子源码已偏离上游 v$UPSTREAM_VERSION，停止打包" >&2
    exit 1
fi
unset FNPACK_KEY FNPACK_CERT

echo "==> [Seed 4/5] 导出跨平台静态前端并清理临时缓存（保留 pm 必需工具链以保证 100% 离线秒开）..."
WEBAPP_OUT="$CACHE_ROOT/webapp-dist-${VERSION}.tar.gz"
tar -C "$BUILD_VAR/hermes-agent/apps/desktop" -czf "${WEBAPP_OUT}.tmp" dist-webapp
mv -f "${WEBAPP_OUT}.tmp" "$WEBAPP_OUT"

rm -rf "$BUILD_VAR/home/.env" "$BUILD_VAR/home/config.yaml" "$BUILD_VAR/home/sessions"/* "$BUILD_VAR/home/logs"/* "$BUILD_VAR/home/webapp" "$BUILD_VAR/home/backups" "$BUILD_VAR/home/cache"
rm -rf "$BUILD_VAR/home/tools"/fetch-* "$BUILD_VAR/home/tools"/.staging-* "$BUILD_VAR/tmp"/*
rm -rf "$BUILD_VAR/hermes-agent/.build" "$BUILD_VAR/hermes-agent/web/node_modules" "$BUILD_VAR/hermes-agent/apps/desktop/node_modules" "$BUILD_VAR/hermes-agent/node_modules" 2>/dev/null || true
find "$BUILD_VAR/hermes-agent" -name "__pycache__" -type d -prune -exec rm -rf {} + 2>/dev/null || true
find "$BUILD_VAR/home/tools" -name "__pycache__" -type d -prune -exec rm -rf {} + 2>/dev/null || true
find "$BUILD_VAR/home/installs" -name "__pycache__" -type d -prune -exec rm -rf {} + 2>/dev/null || true

BUILD_INSTALL_ID="$(printf '%s' "$BUILD_VAR/hermes-agent" | sha256sum | cut -c1-16)"

cat > "$BUILD_VAR/.seed-meta.json" <<EOF
{
  "schema": 1,
  "version": "${VERSION}",
  "arch": "$(uname -m)",
  "build_var_dir": "${BUILD_VAR}",
  "build_install_id": "${BUILD_INSTALL_ID}",
  "built_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
EOF

echo "==> [Seed 5/5] 压缩打包离线种子 -> $OUT_TAR ..."
mkdir -p "$(dirname "$OUT_TAR")"
INCLUDE_PATHS=(.seed-meta.json hermes-agent home/tools home/installs userhome/.local/bin)
for opt in home/skills home/plugins home/runtime home/SOUL.md; do
    [ -e "$BUILD_VAR/$opt" ] && INCLUDE_PATHS+=("$opt")
done
if [[ "$OUT_TAR" == *.xz ]]; then
    tar -C "$BUILD_VAR" -cf - "${INCLUDE_PATHS[@]}" | xz -6 -T0 > "${OUT_TAR}.tmp"
else
    tar -C "$BUILD_VAR" -czf "${OUT_TAR}.tmp" "${INCLUDE_PATHS[@]}"
fi
mv -f "${OUT_TAR}.tmp" "$OUT_TAR"
echo "离线种子构建完成: $OUT_TAR ($(du -h "$OUT_TAR" | awk '{print $1}'))"
