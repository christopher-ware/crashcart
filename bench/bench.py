#!/usr/bin/env python3
"""Bake-off performance harness (SPEC.md §10).

    python bench/bench.py python go rust          # run each impl locally, print a table, write bench/results-<host>.json

Measures, per implementation (same sandbox as contract_test.py: file-backed HID sinks):
  * idle RSS (process tree, after 2 s) and RSS after load
  * HID latency: sequential POST /hid/keyboard/press (hold_ms=0) over one keep-alive connection
  * WS latency: 200 events/s for 10 s, ack round-trip per event
  * snapshot: sequential GETs of a 200 KB JPEG
  * CPU: server process-tree CPU seconds / wall seconds during each phase

On a Pi, run the server there and use --remote is TODO; for now run this on the device itself
(bench client cost is identical across implementations, so the comparison stays fair).
"""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import pathlib
import platform
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import contract_test as ct  # noqa: E402
import websockets  # noqa: E402

CLK = os.sysconf("SC_CLK_TCK")


def tree(pid: int) -> list[int]:
    out, stack = [], [pid]
    while stack:
        p = stack.pop()
        out.append(p)
        for t in pathlib.Path(f"/proc/{p}/task").glob("*"):
            try:
                stack += [int(c) for c in (t / "children").read_text().split()]
            except OSError:
                pass
    return out


def rss_kb(pid: int) -> int:
    total = 0
    for p in tree(pid):
        try:
            for line in pathlib.Path(f"/proc/{p}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    total += int(line.split()[1])
        except OSError:
            pass
    return total


def cpu_s(pid: int) -> float:
    total = 0
    for p in tree(pid):
        try:
            f = pathlib.Path(f"/proc/{p}/stat").read_text().rsplit(")", 1)[1].split()
            total += int(f[11]) + int(f[12])
        except OSError:
            pass
    return total / CLK


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q / 100 * len(xs)))]


def summarize(lat_s):
    ms = [x * 1000 for x in lat_s]
    return {"n": len(ms), "p50_ms": round(pct(ms, 50), 3), "p99_ms": round(pct(ms, 99), 3),
            "mean_ms": round(statistics.mean(ms), 3)}


def phase(srv, fn):
    pid = srv.proc.pid
    c0, t0 = cpu_s(pid), time.perf_counter()
    res = fn(srv)
    c1, t1 = cpu_s(pid), time.perf_counter()
    res["cpu_pct"] = round(100 * (c1 - c0) / (t1 - t0), 1)
    return res


def http_phase(srv, n=2000):
    conn = http.client.HTTPConnection("127.0.0.1", srv.port)
    body = json.dumps({"keys": ["ctrl", "a"], "hold_ms": 0})
    hdr = {"Authorization": f"Bearer {ct.TOKEN}", "Content-Type": "application/json"}
    lat = []
    for _ in range(n):
        t = time.perf_counter()
        conn.request("POST", "/api/v1/hid/keyboard/press", body, hdr)
        r = conn.getresponse()
        r.read()
        lat.append(time.perf_counter() - t)
        assert r.status == 200, r.status
    conn.close()
    return summarize(lat)


def snapshot_phase(srv, n=300):
    conn = http.client.HTTPConnection("127.0.0.1", srv.port)
    hdr = {"Authorization": f"Bearer {ct.TOKEN}"}
    lat, nbytes = [], 0
    t0 = time.perf_counter()
    for _ in range(n):
        t = time.perf_counter()
        conn.request("GET", "/api/v1/screen/snapshot", headers=hdr)
        r = conn.getresponse()
        nbytes += len(r.read())
        lat.append(time.perf_counter() - t)
    wall = time.perf_counter() - t0
    conn.close()
    return {**summarize(lat), "MBps": round(nbytes / wall / 1e6, 1)}


def ws_phase(srv, rate=200, seconds=10):
    async def go():
        url = f"ws://127.0.0.1:{srv.port}/api/v1/ws?token={ct.TOKEN}"
        sent: dict[int, float] = {}
        lat = []
        async with websockets.connect(url, max_queue=None) as ws:
            async def reader():
                while len(lat) < rate * seconds:
                    m = json.loads(await ws.recv())
                    lat.append(time.perf_counter() - sent[m["seq"]])
            rd = asyncio.create_task(reader())
            interval, start = 1 / rate, time.perf_counter()
            for i in range(rate * seconds):
                target = start + i * interval
                await asyncio.sleep(max(0, target - time.perf_counter()))
                msg = ({"type": "mouse_abs", "x": (i % 100) / 100, "y": 0.5, "buttons": 0, "seq": i}
                       if i % 2 else {"type": "key", "key": "a", "down": bool(i % 4 == 0), "seq": i})
                sent[i] = time.perf_counter()
                await ws.send(json.dumps(msg))
            await asyncio.wait_for(rd, 30)
        return summarize(lat)
    return asyncio.run(go())


def run_impl(impl: str) -> dict:
    ct.IMPL = impl
    with tempfile.TemporaryDirectory() as d:
        srv = ct.Server(pathlib.Path(d))
        (srv.sb / "snap.jpg").write_bytes(b"\xff\xd8" + os.urandom(200_000) + b"\xff\xd9")
        t0 = time.perf_counter()
        srv.start()
        startup = time.perf_counter() - t0
        try:
            time.sleep(2)
            res = {"impl": impl, "startup_s": round(startup, 2), "idle_rss_mb": round(rss_kb(srv.proc.pid) / 1024, 1)}
            res["http_press"] = phase(srv, http_phase)
            res["ws_200eps"] = phase(srv, ws_phase)
            res["snapshot_200kB"] = phase(srv, snapshot_phase)
            res["loaded_rss_mb"] = round(rss_kb(srv.proc.pid) / 1024, 1)
            res["audit_records"] = len(srv.audit())
            return res
        finally:
            srv.stop()


def table(results):
    cols = [("impl", lambda r: r["impl"]), ("idle RSS MB", lambda r: r["idle_rss_mb"]),
            ("loaded RSS MB", lambda r: r["loaded_rss_mb"]),
            ("HTTP p50/p99 ms", lambda r: f'{r["http_press"]["p50_ms"]}/{r["http_press"]["p99_ms"]}'),
            ("HTTP CPU%", lambda r: r["http_press"]["cpu_pct"]),
            ("WS p50/p99 ms", lambda r: f'{r["ws_200eps"]["p50_ms"]}/{r["ws_200eps"]["p99_ms"]}'),
            ("WS CPU%", lambda r: r["ws_200eps"]["cpu_pct"]),
            ("snap p50 ms", lambda r: r["snapshot_200kB"]["p50_ms"]),
            ("snap MB/s", lambda r: r["snapshot_200kB"]["MBps"]),
            ("startup s", lambda r: r["startup_s"])]
    lines = ["| " + " | ".join(c for c, _ in cols) + " |", "|" + "---|" * len(cols)]
    for r in results:
        lines.append("| " + " | ".join(str(f(r)) for _, f in cols) + " |")
    return "\n".join(lines)


if __name__ == "__main__":
    impls = sys.argv[1:] or ["python", "go", "rust"]
    results = [run_impl(i) for i in impls]
    host = f"{platform.node()}-{platform.machine()}"
    out = pathlib.Path(__file__).with_name(f"results-{platform.machine()}.json")
    out.write_text(json.dumps({"host": host, "cpu": platform.processor(), "results": results}, indent=2))
    print(table(results))
    print(f"\nwrote {out}")
