#!/usr/bin/env bash
# Runs crashcartd in the foreground, configured only from CRASHCART_* env vars.
set -euo pipefail
cd "$(dirname "$0")"
bin=bin/crashcartd
case "$(uname -m)" in aarch64|arm64) bin=bin/crashcartd-arm64 ;; esac
[ -x "$bin" ] || ./build.sh >&2
exec "./$bin"
