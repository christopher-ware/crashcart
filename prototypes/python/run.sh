#!/bin/sh
# Run crashcartd in the foreground. Configuration comes only from CRASHCART_* env vars.
# Standard library only: no venv or third-party packages are needed (Python >= 3.11).
set -e
cd "$(dirname "$0")"
PY="${CRASHCART_PYTHON:-python3}"
# -S: skip site (no site-packages are needed), which trims startup time and memory.
exec "$PY" -S -m crashcartd
