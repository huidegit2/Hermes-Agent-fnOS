#!/bin/bash
# The release runners cross-compile both architectures against glibc 2.31.
set -euo pipefail
rustup target add x86_64-unknown-linux-gnu aarch64-unknown-linux-gnu
tools="${RUNNER_TEMP:?}/zig-toolchain"
python3 -m pip install --only-binary=:all: --target "$tools" cargo-zigbuild==0.25.1 ziglang==0.13.0.post1
"$tools/bin/cargo-zigbuild" --version
"$tools/ziglang/zig" version
printf '%s\n' "$tools/bin" "$tools/ziglang" >> "$GITHUB_PATH"
echo 'HERMES_USE_ZIG=1' >> "$GITHUB_ENV"
