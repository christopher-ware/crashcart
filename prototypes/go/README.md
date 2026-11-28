# crashcartd: Go prototype

Go implementation of the CrashCart core service for the language bake-off. It implements
`api/CONTRACT.md` v0.1 and passes `bench/contract_test.py` (24/24).

## Dependencies

| Dependency | Why |
|---|---|
| Go standard library (`net/http`, `crypto/*`, `syscall`, `encoding/json` for *parsing only*) | HTTP server, upstream snapshot client, SHA-256, constant-time compare, raw HID fds |
| [`github.com/coder/websocket`](https://github.com/coder/websocket) v1.8.15 | The only third-party module. It has no transitive dependencies, it is small (~3k LOC), it is context-aware and it plugs straight into `net/http` handlers. It is the maintained successor of `nhooyr.io/websocket`. `gorilla/websocket` would also work, but its API is older (manual deadlines, one concurrent writer) and it is larger. |

No cgo. Binaries are fully static (`CGO_ENABLED=0`).

Design notes:
- **HID writes**: each sink is a raw fd opened with `O_WRONLY|O_APPEND|O_CREAT|O_CLOEXEC` via `syscall.Open`. Every
  report is exactly one `syscall.Write` call, with no Go buffering or netpoller. Each sink has a mutex that is held
  for the whole action (including `delay_ms`/`hold_ms` sleeps), so reports from concurrent requests never interleave.
  A failed open or write returns 503. A failed write closes the fd so it is reopened next time (the gadget may have
  re-enumerated). Sinks are opened at startup and retried lazily.
- **Audit**: `internal/audit` is a single mutex-serialized writer. Each line is one `write()` on an `O_APPEND` fd, so
  it is flushed per record. The record is built directly in sorted-key order, hashed, and the `hash` field is spliced
  in. On startup it reads the file backwards from the end to find the last valid record. If the last line is torn
  (no trailing newline), it terminates that line and chains from the last good record.
- **Canonical JSON**: `internal/cjson` is a ~100-line encoder that matches Python
  `json.dumps(sort_keys=True, separators=(",",":"), ensure_ascii=False)`: no HTML escaping, raw U+2028/2029/U+007F,
  lowercase `\u00xx`. `encoding/json` is never used for output. `cjson_test.go` checks it against Python output.
- **Request validation** follows Python-like strictness. Integers must be integer literals (`1.0` and `1e2` are
  rejected), `null` counts as absent, and the whole request is validated before any report is written.
- **WS key state** is global (one physical keyboard), so HTTP `release_all` and any WS close clear it.

## Build

```sh
./build.sh          # docker golang:1.25-alpine -> bin/crashcartd (amd64) + bin/crashcartd-arm64
```
Module and build caches live in the docker volumes `crashcart-go-mod` and `crashcart-go-build`. Without Docker:
`CGO_ENABLED=0 GOARCH=arm64 go build -trimpath -ldflags="-s -w" -o bin/crashcartd-arm64 ./cmd/crashcartd`.

## Run

```sh
CRASHCART_TOKEN=secret ./run.sh   # builds if bin/ is missing; picks the arm64 binary on aarch64 hosts
```
It is configured only from `CRASHCART_*` env vars (CONTRACT §1). It exits with code 2 if `CRASHCART_TOKEN` is unset.
If `CRASHCART_KEYMAP` is unset, the keymap is looked up at `<exe>/../../../common/keymap/us.json` (the repo layout),
then at `common/keymap/us.json` and `../../common/keymap/us.json` relative to the cwd, then at
`/usr/share/crashcart/keymap/us.json`.

Contract suite: `CRASHCART_IMPL=go pytest -q bench/contract_test.py` from the repo root.

## Numbers (measured 2026-11-27 on an x86-64 Linux dev host)

| Metric | Value |
|---|---|
| LOC (non-blank, non-comment Go, excluding tests) | 1219 (main 88, server 605, hid 251, audit 117, cjson 96, keymap 62); plus 21 lines of shell |
| Binary size amd64 (`-s -w`, static) | 6,631,608 B (6.3 MiB) |
| Binary size arm64 (`-s -w`, static) | 6,226,104 B (5.9 MiB) |
| Idle RSS, amd64 (start, wait 2 s, `VmRSS`) | 6.2 to 6.3 MB (3 runs: 6336, 6212, 6300 kB) |
| RSS after 200 HTTP presses + 2000 WS messages | 8.3 to 10.8 MB |
| WS ack round trip, localhost, sequential (rough) | p50 ≈ 230 µs, p99 ≈ 580 µs |

Idle RSS on a Pi Zero 2 W (arm64) has not been measured here yet. Expect it to be similar (about 5 to 7 MB). Use
`bench/bench.py` on the device for the official numbers.

## Deploying on Raspberry Pi OS (64-bit / arm64)

1. Copy `bin/crashcartd-arm64` to `/usr/local/bin/crashcartd` and `common/keymap/us.json` to
   `/usr/share/crashcart/keymap/us.json` (or set `CRASHCART_KEYMAP`). No runtime packages are needed: the binary is
   static and has no libc dependency.
2. Set up the USB gadget (configfs: `dtoverlay=dwc2,dr_mode=peripheral`, the HID functions for keyboard, rel mouse
   and abs mouse) so that `/dev/hidg0..2` exist before the service starts. If they are missing, HID endpoints return
   503 until they appear, and no restart is needed.
3. Example systemd unit:
   ```ini
   [Unit]
   Description=CrashCart core service
   After=crashcart-gadget.service
   Wants=crashcart-gadget.service
   [Service]
   EnvironmentFile=/etc/crashcart/crashcartd.env   # CRASHCART_TOKEN=..., CRASHCART_LISTEN=0.0.0.0:8080
   ExecStart=/usr/local/bin/crashcartd
   StateDirectory=crashcart
   Environment=GOMAXPROCS=4 GOGC=100
   Restart=on-failure
   User=crashcart
   SupplementaryGroups=input
   [Install]
   WantedBy=multi-user.target
   ```
   Give the service user write access to `/dev/hidg*` with a udev rule, for example
   `KERNEL=="hidg[0-9]*", GROUP="input", MODE="0660"`.
4. Optional: on the 512 MB Zero 2 W, `GOMEMLIMIT=32MiB` puts a soft cap on the heap if bursty snapshot traffic ever
   inflates RSS. At idle it is not needed.
