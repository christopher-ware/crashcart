"""Hash-chained append-only audit log (CONTRACT.md §6)."""
from __future__ import annotations

import hashlib
import json
import os
import time

GENESIS = "0" * 64


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _utc_ms() -> str:
    t = time.time_ns() // 1_000_000
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t // 1000)) + f".{t % 1000:03d}Z"


class AuditLog:
    """Single writer. record() is synchronous and never awaits, so calls from the event loop are
    serialized by construction. Each record is one os.write() on an O_APPEND fd (no userspace buffer)."""

    def __init__(self, directory: str, actor: str):
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "audit.jsonl")
        self.actor = actor
        self.seq, self.prev = self._resume(path)
        self.fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)

    @staticmethod
    def _resume(path: str) -> tuple[int, str]:
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                pos = f.tell()
                tail = b""
                while pos > 0 and tail.count(b"\n") < 2:
                    step = min(4096, pos)
                    pos -= step
                    f.seek(pos)
                    tail = f.read(step) + tail
        except FileNotFoundError:
            return 0, GENESIS
        lines = [l for l in tail.split(b"\n") if l.strip()]
        if not lines:
            return 0, GENESIS
        last = json.loads(lines[-1])
        return int(last["seq"]), last["hash"]

    def record(self, action: str, params: dict) -> None:
        rec = {"action": action, "actor": self.actor, "params": params, "prev_hash": self.prev,
               "seq": self.seq + 1, "ts": _utc_ms()}
        rec["hash"] = hashlib.sha256(canonical(rec)).hexdigest()
        os.write(self.fd, canonical(rec) + b"\n")
        self.seq, self.prev = rec["seq"], rec["hash"]
