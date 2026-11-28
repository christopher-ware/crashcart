# ADR 0001 — Core service (`crashcartd`) language: Rust

- **Status:** Accepted (2026-11-27)
- **Context:** SPEC.md §10 bake-off. Python, Go and Rust prototypes were built in parallel against `api/CONTRACT.md` v0.1.

## Decision

`crashcartd` is written in **Rust** (tokio current-thread + axum, static musl binaries).
Operator-side tooling (client SDK, MCP server, OCR/vision scripting) stays in **Python** (SPEC §8).

## Evidence (x86_64 dev host, `bench/bench.py`; Pi Zero 2 W numbers pending)

| | Python (stdlib only) | Go (net/http + coder/websocket) | Rust (axum) |
|---|---|---|---|
| Contract v0.1 | 24/24 | 24/24 | 24/24 |
| Idle / loaded RSS | 18.2 / 18.3 MB | 6.5 / 12.4 MB | **1.4 / 1.4 MB** |
| HTTP press p50/p99 | 0.39 / 1.17 ms | 0.27–0.66 / 0.58–1.00 ms | 0.59–0.64 / 0.94–1.07 ms* |
| HTTP CPU% (sequential) | 57 | 76–81 | **38** |
| WS 200 ev/s p50/p99 | 1.15 / 1.49 ms | 0.72 / 0.96 ms | **0.68 / 0.88 ms** |
| WS CPU% | 13 | 7 | **4** |
| arm64 artifact | system python3 | 6.2 MB | **1.2 MB** |
| LOC | 690 (+ hand-rolled HTTP/WS) | 1219 | 818 |

\* Initially 1.97/2.26 ms: `keyboard/press` called `tokio::time::sleep(0)`, which parks until the next 1 ms timer tick.
Fixed by skipping zero-length sleeps.

## Rationale

- The Zero 2 W (512 MB, 4×A53) also runs ustreamer, ffmpeg recording and NetworkManager. Rust's footprint
  (~1.4 MB, ~4% CPU at 200 input events/s on x86) leaves the most headroom, and its WebSocket path, which carries live KVM
  input, had the best latency.
- Static musl binary, no runtime to ship or patch in the image; memory safety for a device that bridges into air-gapped hosts.
- Costs accepted: slower builds (~90 s clean via Docker), steeper contributor ramp than Go.
- Go was a close second and remains the fallback if Rust velocity becomes a problem.

## Consequences

- `api/CONTRACT.md` → v0.2. Rust is the reference implementation. The Python and Go prototypes are frozen at v0.1 (reference only).
- `image/build.sh` defaults to `CRASHCART_IMPL=rust`.
- v0.2 adds non-blocking HID writes (100 ms deadline, `503 hid device not ready`, `hid.write_failed` audit), which all three
  prototypes lacked. Without it, a host that stopped polling would freeze a single-threaded server.

## Follow-ups

1. Re-run `bench/bench.py` on a real Pi Zero 2 W. The arm64 binary has not been executed yet (no qemu-user on the dev host).
2. Move the prototype to its permanent home (`crashcartd/`) when M2 work starts.
