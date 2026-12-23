#!/bin/bash
# Build on Linux. No Python headers or Rust installation required on the NAS.
set -euo pipefail
case "${1:-}" in
    x86|x86_64) target=x86_64-unknown-linux-gnu ;;
    arm|arm64) target=aarch64-unknown-linux-gnu ;;
    *) printf 'Usage: %s x86|arm APP_DIR\n' "$0" >&2; exit 2 ;;
esac
app="${2:?missing staging app directory}"
root="$(cd "$(dirname "$0")/.." && pwd)"
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$root/native/target}"
export PYO3_NO_PYTHON=1
if [ "${HERMES_USE_ZIG:-0}" = 1 ]; then
    cargo zigbuild --locked --release --manifest-path "$root/native/Cargo.toml" --target "$target.2.31"
else
    if [[ "$target" != "$(rustc -vV | awk '/^host:/ {print $2}')" ]]; then
        export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER="${CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER:-aarch64-linux-gnu-gcc}"
        export CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER="${CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER:-x86_64-linux-gnu-gcc}"
    fi
    cargo build --locked --release --manifest-path "$root/native/Cargo.toml" --target "$target"
fi
out="$CARGO_TARGET_DIR/$target/release"
install -Dm755 "$out/hermes-fnos" "$app/runtime/bin/hermes-fnos"
install -Dm644 "$out/lib_fnos_catalog.so" "$app/runtime/lib/_fnos_catalog.abi3.so"
