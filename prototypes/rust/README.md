# crashcartd: Rust prototype

The Rust entry in the CrashCart core-service bake-off. It implements `api/CONTRACT.md` and passes
`bench/contract_test.py` (24/24).

```
cd /home/cware/projects/ruflo-test
CRASHCART_IMPL=rust pytest -q bench/contract_test.py
```

## Build and run

No host Rust toolchain is needed. Everything builds in Docker.

```
./build.sh                         # bin/crashcartd (x86_64 musl, static) + bin/crashcartd-arm64 (aarch64 musl, static)
CRASHCART_SKIP_ARM64=1 ./build.sh  # amd64 only
CRASHCART_TOKEN=secret ./run.sh    # builds first if bin/crashcartd is missing, then execs it in the foreground
```

- `docker/Dockerfile` is `rust:1` plus `rustup target add x86_64-unknown-linux-musl aarch64-unknown-linux-musl`.
  aarch64 is linked with **rust-lld**, which ships with rustup. Musl targets bundle their own crt objects and
  `libc.a`, so cross-compiling needs no cross gcc, zig, or `cross`.
- The crate registry is cached in the named volume `crashcart-cargo`. `target/` stays in the tree. The container
  runs as root because rustup's dirs are root-owned, then chowns `bin/`, `target/` and `Cargo.lock` back to the
  calling user.
- Configuration comes only from the `CRASHCART_*` env vars in CONTRACT §1. If neither `CRASHCART_TOKEN` nor
  `CRASHCART_TOKENS_FILE` (SHA-256 hashes, contract v0.3) supplies a token, or the tokens file is unreadable or
  malformed, it exits with code 2. Only token hashes are held in memory. A bad `CRASHCART_LISTEN` or `CRASHCART_SNAPSHOT_URL` also exits with 2. An unreadable keymap,
  an unusable audit dir or a bind failure exits with 1.
- Keymap: `CRASHCART_KEYMAP` if set. Otherwise the loader tries `common/keymap/us.json` relative to the cwd,
  then relative to the binary (`bin/../../../common/...`), then `/usr/share/crashcart/keymap/us.json`, then a
  copy embedded at build time (`assets/us.json`, refreshed by `build.sh`). The embedded copy means the Pi
  deployment is a single file.

## Crates and why

| Crate | Features | Why |
|---|---|---|
| `tokio` 1.54 | `rt, net, time, sync` only | **current_thread** runtime: one OS thread, no worker pool. There is no `fs` feature (it would start a blocking thread pool) and no macros. |
| `axum` 0.8 | `http1, tokio, ws` (defaults off) | Routing, HTTP/1.1 and WebSocket upgrade with very little code. JSON/query/form/tracing extractors are off. Bodies arrive as `Bytes` and are parsed by hand, so auth runs before parsing and error shapes are exact. |
| `hyper` 1 / `hyper-util` / `http-body-util` | `client, http1` / `tokio` | Already in the tree via axum. The snapshot proxy is a single one-shot `http1::handshake` over a `TcpStream`, wrapped in a 2 s `timeout`. There is no connection pool, no TLS and no `reqwest`. |
| `serde_json` 1 | `std` only | With default features, `Map` is a `BTreeMap`, so keys are sorted. `to_string` is compact and leaves non-ASCII, U+2028/2029, U+007F and `<>&` unescaped. It uses `\b\f\n\r\t` and lowercase `\u00xx` for other control chars. That output is byte-identical to Python's `json.dumps(sort_keys=True, separators=(",",":"), ensure_ascii=False)`, so canonical JSON needs no custom serializer. `cargo tree -e features -i serde_json` confirms that no dependency enables `preserve_order` or `arbitrary_precision`. |
| `sha2` 0.10 | none | Audit hash chain, actor id, and constant-time token compare (both sides are hashed to 32 bytes and XOR-folded, so the token length doesn't leak either). |

Not used: chrono (RFC 3339 ms timestamps come from a 15-line civil-from-days routine), `subtle`, `hex`, `tracing`,
`tower-http`.

Release profile: `opt-level=3, lto="fat", codegen-units=1, panic="abort", strip=true`. I chose opt-level 3 over
"s" because HID latency and CPU are weighted 45% in total, while binary size is part of a 15% review criterion. The
binaries are already about 1.2 to 1.4 MB, and "s" would save only a few hundred KB. `panic=abort` drops the
unwinding tables.

## Design notes

- **HID**: each sink is opened `O_WRONLY|O_APPEND|O_CREAT` at startup and re-opened lazily if the open or a write
  fails. Every report is a single `write()` of 8/4/6 bytes, and a short write counts as failure. Before an action
  writes anything, all the sinks it needs are checked. If one can't be opened, the endpoint returns
  `503 {"error":"hid unavailable"}` and writes nothing.
- **Ordering**: one `tokio::sync::Mutex<Hid>` holds the sinks, the abs position and the WS key state. A request
  holds it for the whole action, including the `delay_ms` and `hold_ms` sleeps and the audit append. So reports
  from concurrent requests or sockets never interleave, and the audit order always matches the HID write order.
  Each WS socket handles its messages one at a time, in order. The ack is sent after the reports and the audit
  record are written.
- **Disconnect safety**: `keyboard/type` and `keyboard/press` (the only handlers that sleep between reports) run
  as a spawned task, so a client dropping mid-request can't leave a key held down. When a WS closes for any
  reason, the three release_all reports are written, then `ws.close` is audited.
- **Audit**: a single writer behind a `std::sync::Mutex`. Each record goes out as one `write_all` on an unbuffered
  `File`, so every record is flushed. On startup the writer scans backwards from EOF in 4 KB chunks or larger for
  the last line and resumes `seq`/`hash` from it, so a large log is never read in full. If the last line can't be
  parsed, startup fails rather than silently forking the chain.
- **Validation**: integer fields accept JSON integers only (`5.0` and `true` are rejected). Coordinate fields
  accept any JSON number. Missing or `null` optional fields take their defaults. An empty body is treated as `{}`.
  Other errors return JSON: 404 `not found`, 405 `method not allowed`, 400 `invalid json` and
  `body must be a JSON object`.

## Measurements (x86_64 host, Ubuntu, 8 cores)

| | |
|---|---|
| LOC (non-blank, non-comment, `src/*.rs`; there are no tests in the crate) | **818** (main 416, hid 120, ws 115, audit 106, keymap 61), plus 34 lines of build.sh/run.sh/Dockerfile |
| `bin/crashcartd` (x86_64 musl, static-pie, stripped) | **1,377,096 B** (1.31 MiB) |
| `bin/crashcartd-arm64` (aarch64 musl, static, stripped) | **1,188,984 B** (1.13 MiB) |
| Idle RSS (start, wait 2 s, read `VmRSS`) | **1.3 to 1.4 MB** (1296 / 1348 / 1424 kB over 3 runs), 1 thread |
| RSS after 2k WS events + 2k HTTP requests | 1.48 MB |
| Rough loopback RTT, Python client, sequential (not the official bench) | WS ack p50 ~200 µs / p99 ~600 µs; HTTP `mouse/move` p50 ~270 µs / p99 ~870 µs |
| Clean build, both targets, warm crate cache | **92 s** wall (about 45 s per target) |
| First build including image build and crate download (amd64 only) | ~114 s |
| Incremental rebuild after a source edit (amd64) | ~22 s |

The Pi will show somewhat higher RSS: 4 KB pages are the same, but the kernel maps a little more for aarch64. It
should still be in the low single-digit MB. That hasn't been measured on hardware yet.

## Deployment on Raspberry Pi OS (arm64, Zero 2 W)

1. Copy `bin/crashcartd-arm64` to the Pi as `/usr/local/bin/crashcartd`. It is fully static, so it has no
   glibc/libssl dependency, needs no runtime, and runs on any arm64 kernel. Optionally put the keymap at
   `/usr/share/crashcart/keymap/us.json`, or rely on the embedded copy.
2. Configure the USB gadget (libcomposite/configfs: keyboard, rel mouse and abs mouse functions → `/dev/hidg0..2`)
   with `dtoverlay=dwc2` and `modules-load=dwc2,libcomposite`. That setup belongs to the image build (SPEC §11) and
   is not done by this binary.
3. systemd unit sketch:
   ```ini
   [Service]
   ExecStart=/usr/local/bin/crashcartd
   Environment=CRASHCART_LISTEN=0.0.0.0:8080
   EnvironmentFile=/etc/crashcart/env        # CRASHCART_TOKEN=...
   StateDirectory=crashcart                  # /var/lib/crashcart/audit
   SupplementaryGroups=plugdev               # or a udev rule granting /dev/hidg* access
   Restart=always
   NoNewPrivileges=yes
   ProtectSystem=strict
   ```
4. HID writes are non-blocking (contract v0.2): sinks open with `O_NONBLOCK`, and an `EAGAIN` is retried about every 1 ms
   (yielding to the runtime) for up to 100 ms per report. After that the action stops, a best-effort release is
   written, `hid.write_failed` is audited and the client gets `503 hid device not ready`. See `src/hid.rs` (`Hid::write`, `Hid::fail`).
5. The arm64 binary was **cross-built but not executed** here: the host has no qemu-user/binfmt. Smoke test on a
   Pi with `CRASHCART_TOKEN=x CRASHCART_HID_KEYBOARD=/tmp/k ... crashcartd` and `curl /api/v1/health`.

## Interpretations of ambiguous contract points

- WS `mouse_rel` writes the message's `buttons` in byte 0 of the rel report. The HTTP rel move always writes 0.
  WS `buttons` must be 0..7 and defaults to 0.
- WS `wheel` with `dy: 0` is accepted (0 reports, acked). The HTTP scroll endpoint rejects 0 as the contract says.
- WS key-down for a key that is already pressed rewrites the current state report. Releasing a modifier that
  isn't held writes nothing, the same as for normal keys. Messages that write nothing (7th key, unpressed release)
  are still audited and acked.
- `unknown key: <name>` echoes the name as sent, not lower-cased. `unmappable character: <repr>` uses a
  Python-style `repr()`, e.g. `'é'`, `"'"`, `'\x01'`.
- `|dx|`, `|dy|` and wheel amounts are capped at 1,000,000 (400 if larger). This is not in the contract. It keeps
  one request from queueing millions of reports.
- `delay_ms` is slept after every character, including the last, which follows the contract literally.
