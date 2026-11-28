#!/usr/bin/env bash
# Builds static musl binaries inside Docker (no host Rust needed):
#   bin/crashcartd        x86_64-unknown-linux-musl
#   bin/crashcartd-arm64  aarch64-unknown-linux-musl (Raspberry Pi OS arm64 / Zero 2 W)
# Set CRASHCART_SKIP_ARM64=1 to build amd64 only.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
img=crashcart-rust-builder

# Refresh the embedded fallback keymap from the shared one (it is also loaded at runtime from CRASHCART_KEYMAP).
if [ -f "$here/../../common/keymap/us.json" ]; then
  mkdir -p "$here/assets" && cp "$here/../../common/keymap/us.json" "$here/assets/us.json"
fi

docker build -q -t "$img" "$here/docker" >/dev/null

targets="x86_64-unknown-linux-musl"
[ "${CRASHCART_SKIP_ARM64:-0}" = 1 ] || targets="$targets aarch64-unknown-linux-musl"

# Runs as root inside the container (rustup/cargo dirs are root-owned there) and chowns outputs back.
docker run --rm \
  -v "$here":/src -w /src \
  -v crashcart-cargo:/usr/local/cargo/registry \
  -e TARGETS="$targets" -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  "$img" bash -ec '
    mkdir -p bin
    for t in $TARGETS; do
      cargo build --release --target "$t"
    done
    cp target/x86_64-unknown-linux-musl/release/crashcartd bin/crashcartd
    if [ -f target/aarch64-unknown-linux-musl/release/crashcartd ] && echo "$TARGETS" | grep -q aarch64; then
      cp target/aarch64-unknown-linux-musl/release/crashcartd bin/crashcartd-arm64
    fi
    chown -R "$HOST_UID:$HOST_GID" bin target Cargo.lock
  '
ls -l "$here"/bin/
