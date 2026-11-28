import sys

# Memory: the bake-off server never speaks TLS (CONTRACT §7), and CPython's built-in HACL* SHA-256
# is plenty for audit hashing. Blocking these two imports keeps OpenSSL's libssl/libcrypto out of
# the process, saving ~4-5 MB of idle RSS. asyncio and hashlib both handle their absence.
for _mod in ("ssl", "_hashlib"):
    sys.modules.setdefault(_mod, None)

from .app import main  # noqa: E402

main()
