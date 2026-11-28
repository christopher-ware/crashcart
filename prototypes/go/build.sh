#!/usr/bin/env bash
# Builds static, stripped crashcartd binaries via Docker (no host Go needed):
#   bin/crashcartd        linux/amd64
#   bin/crashcartd-arm64  linux/arm64 (Raspberry Pi OS 64-bit, Zero 2 W / 3 / 4 / 5)
set -euo pipefail
cd "$(dirname "$0")"
IMAGE="${GO_IMAGE:-golang:1.25-alpine}"
mkdir -p bin
docker run --rm \
  -v "$PWD":/src -w /src \
  -v crashcart-go-mod:/go/pkg/mod -v crashcart-go-build:/root/.cache/go-build \
  -e OWNER="$(id -u):$(id -g)" -e CGO_ENABLED=0 -e GOFLAGS=-trimpath \
  "$IMAGE" sh -euc '
    go mod download
    GOOS=linux GOARCH=amd64 go build -ldflags="-s -w" -o bin/crashcartd ./cmd/crashcartd
    GOOS=linux GOARCH=arm64 go build -ldflags="-s -w" -o bin/crashcartd-arm64 ./cmd/crashcartd
    chown "$OWNER" bin/crashcartd bin/crashcartd-arm64
  '
ls -l bin/
