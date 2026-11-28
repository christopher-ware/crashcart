# crashcartd: Python prototype

The Python entry in the CrashCart core-language bake-off (SPEC.md §10). It implements `api/CONTRACT.md`
and passes `bench/contract_test.py` (24/24 on CPython 3.14 and 3.11).

## Framework choice: the standard library only (asyncio streams)

There is no web framework. The server is a single asyncio process that uses `asyncio.start_server`, plus a
small HTTP/1.1 and RFC 6455 WebSocket layer (`crashcartd/proto.py`, about 190 lines).

Why not aiohttp or Starlette with uvicorn:

| Measured on x86-64, CPython 3.14 | Idle RSS |
|---|---|
| empty interpreter | 11.0 MB |
| `import asyncio` | 20.5 MB |
| `from aiohttp import web` (import only, no server) | 42.9 MB |
| **this server, idle** | **18.6 MB** |

- **Memory is 20% of the score, on a 512 MB Pi Zero 2 W.** Importing aiohttp alone costs about 22 MB before
  any server runs, which is more than this whole server uses. Starlette with uvicorn is heavier
  (anyio, h11/httptools, click), and it still needs a separate WebSocket library.
- **Latency.** The contract surface is tiny: 8 routes, JSON bodies, and one WebSocket. A request goes from
  socket to `os.write()` to the HID sink with no middleware, routing tree, or request-object layers in between.
- **Zero dependencies.** There is no venv, no wheels to cross-build for arm64, and no supply chain to audit.
  `python3` already ships in Raspberry Pi OS Lite.
- **Still idiomatic.** It uses `asyncio` streams, `json`, `hashlib`, and `hmac`, all from the standard library.
  If reviewers want a framework, the handlers in `app.py` take a dict and return a count, so moving them
  to aiohttp would be mechanical.

Memory trick: `__main__.py` blocks `ssl` and `_hashlib` from being imported. TLS is a non-goal for the
bake-off, and CPython's built-in HACL\* SHA-256 is used for audit hashing. This keeps OpenSSL out of the
process and saves about 4.5 MB of RSS. Side effect: an `https://` `CRASHCART_SNAPSHOT_URL` is not supported
(ustreamer is local plain HTTP).

The trade-off: the HTTP and WS code is hand-written. It covers what the contract needs: Content-Length and
chunked bodies, keep-alive and pipelining, a 16 KiB head limit and a 64 KiB body limit, WS fragmentation,
ping/pong, close, the masking requirement, and UTF-8 validation. It is not a general-purpose server.
For production it should sit behind the TLS terminator that the full design already plans.

## Layout

| File | Role |
|---|---|
| `crashcartd/app.py` | Routing, auth, validation, endpoint handlers, WS input channel, startup and shutdown |
| `crashcartd/hid.py` | Keymap, report encoding, chunking, HID sinks (one `os.write()` per report) |
| `crashcartd/audit.py` | Hash-chained audit log with canonical JSON and resume-on-start |
| `crashcartd/proto.py` | Minimal HTTP/1.1 server, WebSocket framing, HTTP/1.0 GET client for the snapshot |
| `run.sh` | `exec python3 -S -m crashcartd` |

Design notes:
- **HID ordering.** A single `asyncio.Lock` covers each HID action, so the sleeps in `type` (`delay_ms`) and
  `press` (`hold_ms`) can't interleave with reports from other requests or WS clients. When the lock is free,
  acquiring it does not yield. Each sink is opened `O_WRONLY|O_APPEND|O_CREAT` with no userspace buffering.
  Sinks are ensured open before the first report of an action, so a missing device gives 503 with nothing
  written. A failed `write()` (for example ESHUTDOWN when the host detaches) closes the fd so it is reopened on
  the next request.
- **Audit.** `AuditLog.record()` is synchronous and never awaits, so writes are serialized by the event loop.
  Each record is one `os.write()` on an `O_APPEND` fd, which also covers flush-per-record. On startup it reads
  only the file's tail to resume `seq` and `prev_hash`.
- **WS state.** The pressed-key state (modifier byte plus up to 6 keys, in insertion order) and the abs
  position are global, shared with `release_all`. On close, including on SIGTERM because connection tasks
  are cancelled, the server writes the 3 release reports and then records `ws.close`.

## Running

```sh
CRASHCART_TOKEN=secret CRASHCART_LISTEN=0.0.0.0:8080 ./run.sh
```

All configuration comes from the `CRASHCART_*` variables in CONTRACT.md §1. `run.sh` exits with code 2 if
`CRASHCART_TOKEN` is unset. If `CRASHCART_KEYMAP` is unset, it falls back to the repo's
`common/keymap/us.json`. `CRASHCART_PYTHON` can pick the interpreter (default `python3`; needs 3.11 or later).
Time from start to a healthy `/health`: about 0.2 s.

Contract suite:

```sh
cd ../.. && CRASHCART_IMPL=python pytest -q bench/contract_test.py   # 24 passed
```

## Dependencies

- Runtime: **none** beyond CPython 3.11 or later (`asyncio.timeout` is the 3.11 floor).
- Test-only (the shared harness, not this server): `pytest` and `websockets`, from `bench/requirements.txt`.

## Numbers (x86-64 dev box, indicative only; the real bench runs on a Zero 2 W)

| Metric | Value |
|---|---|
| LOC (non-blank, non-comment, excluding docstrings; Python plus `run.sh`) | 690 (app 376, proto 192, hid 70, audit 43, main 5, run.sh 4) |
| Idle RSS (start, wait 2 s, read VmRSS) | **18.6 MB** on CPython 3.14.4, 21.3 MB on 3.11.17 (uv build) |
| RSS after 3k HTTP and 2k WS requests | 18.8 MB |
| Install footprint (site-packages) | **0 B**: no venv, no packages. Source is 52 KB |
| HTTP `mouse/move` round trip (keep-alive, client-inclusive) | p50 0.38 ms, p99 0.95 ms |
| WS `mouse_rel` ack round trip at 200 events/s | p50 0.84 ms, p99 5.7 ms; server CPU about 9% of one core |

The latency figures were measured with a quick `http.client` and `websockets` loop on the same host, so they
include client overhead. Use `bench/bench.py` for the scored numbers.

## Deploying on Raspberry Pi OS (arm64)

- Packages: **`python3`** only (already in Lite; bookworm ships 3.11, trixie ships 3.13). No `pip`, no venv,
  and no apt `python3-*` libraries are needed.
- Install: copy `crashcartd/` to, for example, `/opt/crashcart/crashcartd/` and run it from a systemd unit:

  ```ini
  [Service]
  WorkingDirectory=/opt/crashcart
  EnvironmentFile=/etc/crashcart/crashcartd.env   # CRASHCART_TOKEN=..., CRASHCART_KEYMAP=/opt/crashcart/us.json
  ExecStart=/usr/bin/python3 -S -m crashcartd
  Restart=on-failure
  ```

  Set `CRASHCART_KEYMAP` explicitly when deploying, because the repo-relative default does not exist outside
  a checkout. Run `python3 -m compileall /opt/crashcart` at image build time, so a read-only overlayfs root
  does not recompile on every boot.
- On real `/dev/hidgN`, `os.write()` is blocking. If the host stops polling the endpoint (for example, it is
  suspended), a write can stall the event loop. For production, consider `O_NONBLOCK` with an EAGAIN policy
  or a short write timeout. The bake-off contract asks for plain blocking single writes.
