# crashcartd contract (v0.3)

> **v0.3 (2026-11-28):** the API token can also come from a file of SHA-256 hashes, so the device never stores
> plaintext tokens (`CRASHCART_TOKENS_FILE`, §1 and §4). Rules new in v0.3 are marked **[v0.3]**.

> **v0.2 (2026-11-27):** Rust was selected as the core-service language (see `docs/adr/0001-core-service-language.md`).
> `prototypes/rust` is the reference implementation and MUST pass `bench/contract_test.py`. The Python and Go prototypes
> were frozen at v0.1 and are kept for reference only. They aren't updated for v0.2 rules (marked **[v0.2]** below).

The implementation MUST behave **exactly** as this
document says. `bench/contract_test.py` checks it byte for byte. 


## 1. Process configuration (environment variables)

| Var | Default | Meaning |
|---|---|---|
| `CRASHCART_LISTEN` | `127.0.0.1:8080` | host:port to bind (plain HTTP for the bake-off) |
| `CRASHCART_TOKEN` | unset | bearer token (plaintext; dev/tests) |
| `CRASHCART_TOKENS_FILE` **[v0.3]** | unset | path to a file of accepted tokens' SHA-256 hashes (see below) |
| `CRASHCART_HID_KEYBOARD` | `/dev/hidg0` | keyboard report sink |
| `CRASHCART_HID_MOUSE_REL` | `/dev/hidg1` | relative mouse report sink |
| `CRASHCART_HID_MOUSE_ABS` | `/dev/hidg2` | absolute mouse report sink |
| `CRASHCART_SNAPSHOT_URL` | `http://127.0.0.1:8081/snapshot` | upstream ustreamer snapshot |
| `CRASHCART_SNAPSHOT_FILE` | unset | if set, serve this file as the snapshot instead of using the URL (dev mode) |
| `CRASHCART_AUDIT_DIR` | `/var/lib/crashcart/audit` | audit directory (created if missing) |
| `CRASHCART_KEYMAP` | `common/keymap/us.json` resolved relative to the repo; implementations may embed a copy | keymap |

**[v0.3] Tokens.** At least one of `CRASHCART_TOKEN` / `CRASHCART_TOKENS_FILE` must supply a token; otherwise exit
with code 2. Both may be set: their tokens are combined. The tokens file has one entry per line:
`<sha256 hex of the token> [role]`. The hex is case-insensitive, the role is optional and ignored for now, and blank
lines and lines starting with `#` are skipped. If the file can't be read, has a line whose first field isn't 64 hex
characters, or has no entries while `CRASHCART_TOKEN` is unset, exit with code 2. On the device, first boot writes
this file to `/var/lib/crashcart/secrets/tokens.sha256`.

HID sinks: open each with `O_WRONLY|O_APPEND|O_CREAT|O_NONBLOCK` (so a plain file works in dev/CI). Write **each report in a
single `write()` call**. Don't buffer across reports. Open lazily or at startup; if the open fails, HID endpoints
return 503 `{"error":"hid unavailable"}`.

**[v0.2] Writes never block the server.** A real `/dev/hidgN` stops accepting reports when the host isn't polling
(unplugged, asleep, still in POST). If a report write returns `EAGAIN`/`EWOULDBLOCK`, retry it about every 1 ms, yielding to
other work between tries, for up to **100 ms per report**. If it still fails:
1. Stop the action. Write no further reports for it except the best-effort release below.
2. Make one non-blocking attempt to write the zero/release report to each sink this action touched. The result is ignored.
   This prevents stuck keys or buttons when the host comes back.
3. Respond `503 {"error":"hid device not ready"}`. Over WS, send an error reply and keep the connection open.
4. Audit `hid.write_failed`, params `{"action":<the action name it would have had>,"device":"kbd"|"rel"|"abs","written":<reports written before the failure>}`.
   Don't write the action's normal record.

While a write is waiting, endpoints that don't need HID (`/health`, `/screen/snapshot`) MUST keep responding.

**[v0.2] Serialization.** All HID actions, across HTTP and every WS connection, are serialized by one lock held for
the whole action, including `delay_ms`/`hold_ms` waits and the audit append. So a long `hold_ms` delays other input,
and the audit order always matches the order reports were written.

## 2. HID report formats

- **Keyboard** (8 bytes): `[modifiers, 0x00, k1, k2, k3, k4, k5, k6]`. Unused slots are 0.
- **Relative mouse** (4 bytes): `[buttons, dx:i8, dy:i8, wheel:i8]`
- **Absolute mouse** (6 bytes): `[buttons, x_lo, x_hi, y_lo, y_hi, wheel:i8]`, with x/y as u16 little-endian in 0..32767.
- Buttons bitmask: left=1, right=2, middle=4.
- Normalized → logical: `round_half_away_from_zero(clamp(v,0,1) * 32767)`.

## 3. Keymap (`common/keymap/us.json`)

`modifiers{name→bit}`, `keys{name→usage}`, `chars{char→[modbits, usage]}`. Key names are **case-insensitive**
(lower-case them before lookup). A name in `modifiers` is a modifier; otherwise it's looked up in `keys`.

## 4. Auth

Every endpoint except `GET /api/v1/health` requires `Authorization: Bearer <token>`, where `<token>` is any configured token **[v0.3]**. WebSocket clients may
use the header **or** the `?token=` query parameter. On failure, return `401` with `{"error":"unauthorized"}`. Use a constant-time compare.

`actor` (for audit) = `"token:" + sha256_hex(token)[0:8]`. **[v0.3]** It is fixed per process and uses the *first
configured* token: `CRASHCART_TOKEN` if set, otherwise the first entry in the tokens file. Per-request actors arrive
with roles (SPEC §14). Compare a presented token against **every** entry without an early exit.

## 5. Endpoints

All request and response bodies are JSON (`Content-Type: application/json`) unless noted. Errors use the shape `{"error":"<message>"}`.
Validation errors are `400` and **nothing is written to the HID sinks** (validate the whole request first). Success → `200`.

### GET /api/v1/health  (no auth)
`{"status":"ok","impl":"python"|"go"|"rust","version":"0.1.0"}`

### GET /api/v1/screen/snapshot
Returns the JPEG bytes with `Content-Type: image/jpeg`. If `CRASHCART_SNAPSHOT_FILE` is set, read that file per request.
Otherwise GET the upstream URL (2 s timeout). If upstream fails or the file is unreadable → `502 {"error":"snapshot unavailable"}`.
Audit action `screen.snapshot`, params `{"bytes":<int>}`.

### POST /api/v1/hid/keyboard/type
Body `{"text": str (required, 1..4096 chars), "delay_ms": int (default 0, 0..1000)}`.
For each character: look up `chars[c]` → write the press report `[mod,0,usage,0,0,0,0,0]`, then the release report (8 zero bytes),
then sleep `delay_ms`. Any char not in the keymap → 400 `{"error":"unmappable character: <repr>"}` and write nothing. **[v0.2]** `<repr>` is the
Python `repr()` of the character, e.g. `'é'`.
Response `{"ok":true,"reports":<2*len>}`. Audit `keyboard.type`, params `{"len":<int>,"text":<str>}`.

### POST /api/v1/hid/keyboard/press
Body `{"keys":[str] (required, 1..10 entries), "hold_ms": int (default 50, 0..10000)}`.
Modifiers OR into byte 0. Non-modifier keys fill slots k1..k6 in request order; more than 6 → 400. Unknown name → 400
`{"error":"unknown key: <name>"}`, with the name echoed exactly as sent. Write one press report, sleep `hold_ms`, then write the release report (zeros).
Response `{"ok":true,"reports":2}`. Audit `keyboard.press`, params `{"keys":[...lower-cased names],"hold_ms":<int>}`.

### POST /api/v1/hid/mouse/move
Either `{"x":num,"y":num}` (absolute, normalized 0..1; out of range → 400), or `{"dx":int,"dy":int,"relative":true}`
(missing dx/dy default to 0; **[v0.2]** |dx|,|dy| ≤ 32767, otherwise 400).
- Absolute: write one abs report `[buttons_held, x, y, 0]`. The server remembers the last abs position (initially 0,0)
  and the held buttons (always 0 in the bake-off). Audit `mouse.move`, params `{"x":<logical int>,"y":<logical int>}`.
- Relative: split into chunks of at most ±127 per axis. Emit chunks until both remainders are 0, each chunk taking
  `clamp(remaining,-127,127)` per axis. dx=dy=0 → 0 reports. Write to the rel sink `[0,dx,dy,0]`.
  Audit `mouse.move_rel`, params `{"dx":int,"dy":int}`.
Response `{"ok":true,"reports":N}`.

### POST /api/v1/hid/mouse/click
Body `{"button":"left"|"right"|"middle" (default "left"), "x":num?, "y":num?, "count":int (default 1, 1..3)}`.
x and y must both be present or both absent. If present, first write one abs move report (buttons 0) at the new
position. Then, `count` times: a down report `[bit, x, y, 0]` followed by an up report `[0, x, y, 0]` at the current
position. All on the **abs** sink. Response `{"ok":true,"reports":N}`.
Audit `mouse.click`, params `{"button":str,"count":int,"x":<logical int>,"y":<logical int>}` (current position).

### POST /api/v1/hid/mouse/scroll
Body `{"dy":int}` (non-zero, |dy| ≤ 32767 **[v0.2]**; positive = wheel up). Split into chunks of at most ±127. Each chunk is an abs report
`[0, x, y, chunk]` at the current position. Response `{"ok":true,"reports":N}`. Audit `mouse.scroll`, params `{"dy":int}`.

### POST /api/v1/hid/release_all
Write, in order: keyboard zeros (8 B), abs `[0,x,y,0]` at the current position, rel zeros (4 B). This also clears the WS key state.
Response `{"ok":true,"reports":3}`. Audit `hid.release_all`, params `{}`.

### WS /api/v1/ws
Text frames, one JSON object each. The server keeps **one** pressed-key state (modifier byte + up to 6 keys, insertion
order), shared by all WS connections and cleared by `release_all` **[v0.2]**. HTTP `type`/`press` write their own reports and
don't change it. `buttons` is an int 0..7 (default 0).
- `{"type":"key","key":<name>,"down":bool}`: update state, then write the keyboard report for the new state. A 7th
  non-modifier key is ignored (no report). Releasing a key that isn't pressed writes no report. Pressing a key that's already
  down writes the unchanged report again **[v0.2]**.
- `{"type":"mouse_abs","x":num,"y":num,"buttons":int}`: write the abs report `[buttons,x,y,0]` and update the position.
  **[v0.2]** Out-of-range x/y are **clamped** to 0..1 (not an error), because browser drags past the video's edge are routine.
- `{"type":"mouse_rel","dx":int,"dy":int,"buttons":int}`: chunk as above, write to the rel sink. **[v0.2]** `buttons` goes in
  byte 0 of every chunk. dx=dy=0 writes exactly **one** report `[buttons,0,0,0]` (a button-only change). |dx|,|dy| ≤ 32767.
- `{"type":"wheel","dy":int}`: chunk as above, abs sink, buttons byte 0. **[v0.2]** dy=0 is accepted: 0 reports, still acked
  and audited. |dy| ≤ 32767.
- If a message has `"seq":<int>`, the server replies `{"type":"ack","seq":<int>}` **after** the reports are written.
- An invalid message → reply `{"type":"error","error":"<msg>"}` (plus `seq` if given), write nothing, keep the connection open.
  **[v0.2]** Invalid messages are **not** audited.
- On close (any reason) → write the same 3 reports as `release_all` and clear the key state, then audit `ws.close` (no separate `hid.release_all` record).
- Audit: one record per input message (actions `ws.key`, `ws.mouse_abs`, `ws.mouse_rel`, `ws.wheel`, with params mirroring the
  message minus `type` and `seq`, with x/y converted to logical ints and key names lower-cased: e.g. `{"down":true,"key":"a"}`,
  `{"buttons":0,"x":16384,"y":0}`, `{"buttons":0,"dx":5,"dy":-3}`, `{"dy":2}`), plus `ws.open` / `ws.close` (params `{}`).

Order guarantee: for a single connection, reports are written in message order.

## 6. Audit log

File: `$CRASHCART_AUDIT_DIR/audit.jsonl`, one record per line:

```json
{"action":"keyboard.type","actor":"token:1a2b3c4d","hash":"<hex64>","params":{"len":2,"text":"hi"},"prev_hash":"<hex64>","seq":1,"ts":"2026-11-27T12:00:00.123Z"}
```

- `seq` starts at 1. `prev_hash` for seq 1 is 64 `"0"` characters.
- `ts`: UTC, RFC 3339 with **exactly 3** fractional digits and a `Z` suffix.
- **Params contain only strings, integers, booleans, arrays and objects. Never floats.**
- `hash = sha256_hex( canonical_json(record_without_the_hash_key) )`.
- **canonical_json** = keys sorted lexicographically by UTF-16/bytes (all keys are ASCII), no whitespace (`,` and `:` separators),
  UTF-8 output, non-ASCII characters emitted raw (not `\u` escaped), and `<`, `>`, `&` **not** escaped. Standard JSON
  escapes for `"`, `\` and control chars; control chars < 0x20 other than `\b \f \n \r \t` written as lowercase `\u00XX`. U+2028/U+2029 and
  U+007F are emitted raw (note: Go's encoding/json escapes U+2028/2029 by default, so don't use it as-is).
  (Python reference: `json.dumps(obj, sort_keys=True, separators=(",",":"), ensure_ascii=False)`.)
- The line written to the file is `canonical_json(full_record_including_hash)` + `\n`.
- On startup, if the file exists, resume from its last line (seq + hash). Writes are serialized (a single writer).
- An audit record is written **after** the HID reports for that action succeed. Flush per record. fsync is not required.

## 7. Non-goals for the bake-off
TLS, MSD, serial, recording, UI, streaming endpoint, LEDs. (Measured separately later.)
