#!/usr/bin/env bash
# Runs crashcartd in the foreground, configured only via CRASHCART_* env vars (see api/CONTRACT.md §1).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
if [ ! -x "$here/bin/crashcartd" ]; then
  "$here/build.sh" >&2
fi
exec "$here/bin/crashcartd"
