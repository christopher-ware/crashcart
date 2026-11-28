#!/bin/bash
# image/build.sh — build deploy/crashcart-<ver>-arm64.img.xz with pi-gen in Docker.
#   CRASHCART_IMPL=rust|go|python   core service to bake in (default: rust, per ADR 0001)
#   PIGEN_REF=<git ref>             pi-gen branch/tag (default: arm64)
#   VERSION=<x.y.z>                 image version (default: git describe or 0.0.0-dev)
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(dirname "$HERE")
PIGEN_REF=${PIGEN_REF:-arm64}
IMPL=${CRASHCART_IMPL:-rust}
VERSION=${VERSION:-$(git -C "$ROOT" describe --tags --always 2>/dev/null || echo 0.0.0-dev)}
WORK="$HERE/.pi-gen"

if [ ! -d "$WORK/.git" ]; then
    git clone --depth 1 --branch "$PIGEN_REF" https://github.com/RPi-Distro/pi-gen.git "$WORK"
fi

# stage + payload
rm -rf "$WORK/stage-crashcart"
cp -a "$HERE/stage-crashcart" "$WORK/stage-crashcart"
F="$WORK/stage-crashcart/01-crashcart/files"
mkdir -p "$F/crashcartd"
cp -a "$ROOT/os" "$ROOT/common" "$F/"
case "$IMPL" in
    go|rust)
        bin="$ROOT/prototypes/$IMPL/bin/crashcartd-arm64"
        [ -x "$bin" ] || "$ROOT/prototypes/$IMPL/build.sh"
        install -m 0755 "$bin" "$F/crashcartd/crashcartd"
        ;;
    python)
        cp -a "$ROOT/prototypes/python/." "$F/crashcartd/"
        rm -rf "$F/crashcartd/.venv"
        ;;
    *) echo "unknown CRASHCART_IMPL=$IMPL" >&2; exit 2 ;;
esac

# Don't export the stock Lite image from stage2; only ours.
touch "$WORK/stage2/SKIP_IMAGES"

cp "$HERE/config" "$WORK/config"
{
    echo "IMG_DATE=$(date +%F)"
    echo "IMG_FILENAME=crashcart-${VERSION}-arm64"
    echo "ARCHIVE_FILENAME=crashcart-${VERSION}-arm64"
    echo "FIRST_USER_PASS=$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')"
} >> "$WORK/config"

cd "$WORK"
./build-docker.sh -c config
mkdir -p "$ROOT/deploy"
cp -v "$WORK"/deploy/*.img.xz "$ROOT/deploy/"
( cd "$ROOT/deploy" && sha256sum ./*.img.xz > SHA256SUMS )
echo "Image(s) in $ROOT/deploy"
