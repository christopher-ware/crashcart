# CrashCart — Air-Gap KVM & User-Emulation Appliance

> Working name: **CrashCart**. Status: **DRAFT v0.1 (2026-11-27)** — for review.

## 1. Purpose

A Raspberry Pi appliance that plugs into a host that has **no network connection** (a "crash cart" situation), and:

- **Emulates a USB keyboard and mouse**, plus mass storage and a serial port, toward the host.
- **Captures the host's video output**, from HDMI through a capture device or a camera.
- Lets the host be driven by **a person (remote KVM), scripts, an AI agent, or recorded replays**.
- Keeps a **tamper-evident audit trail** and **session recordings** for chain of custody.

It ships as a flashable SD-card image (`crashcart-<ver>-arm64.img.xz`).

> **Note on "ISO".** Raspberry Pi boots from a raw disk image (`.img`), not an ISO-9660 optical image. The build output is a `.img.xz`, which you flash with Raspberry Pi Imager, balenaEtcher or `dd`. (Separately, the appliance *can present* ISO files to the host as a virtual USB CD/drive. See §5.3.)

### 1.1 Decisions captured (from requirements Q&A)

| Topic | Decision |
|---|---|
| Control modes | All four: remote KVM, scripted automation, AI agent, record & replay |
| Pi ↔ operator link | Configurable at boot: `off` / `wifi-ap` / `wifi-client` / `ethernet` |
| Build basis | Custom service, reusing proven components (Linux configfs gadget, ustreamer, ffmpeg) |
| Hardware targets | **Pi Zero 2 W** (HDMI→CSI bridge) **and Pi 4** (USB capture/webcam). One image, auto-detect |
| AI / OCR placement | **Off-Pi.** The Pi serves frames and accepts input. Agent, LLM and OCR run on the operator machine. The on-Pi runner supports only light checks (template and pixel) |
| USB gadget functions | Boot keyboard, relative mouse, absolute tablet, mass storage, ACM serial |
| Base OS | Raspberry Pi OS Lite (arm64) built with **pi-gen**. Read-only root (overlayfs) plus a data partition |
| Security | Auth + TLS, hash-chained audit log, session video recording |
| Video | 1080p MJPEG at 15–30 fps for live view, full-resolution JPEG/PNG stills for automation |
| Core language | **Rust** for `crashcartd` (bake-off result, `docs/adr/0001-core-service-language.md`). Python for the operator-side SDK/MCP |

## 2. Hardware

### 2.1 Profile A — Pi Zero 2 W ("pocket")

| Item | Notes |
|---|---|
| Raspberry Pi Zero 2 W | 512 MB RAM, quad A53, arm64 |
| HDMI→CSI-2 bridge, TC358743-based (e.g. Geekworm C779 / C790) | Max 1080p, captured at 1080p25/30 UYVY. Needs a 15→22-pin mini-CSI ribbon |
| Micro-USB **data** port → host (USB-A or USB-C cable) | This is the gadget link. It can also power the Pi from the host, if the host port supplies ≥500 mA. Otherwise use the PWR port |
| Network | **Wi-Fi only**, because the single data port is taken by the gadget |
| microSD ≥ 16 GB (A1/A2, high-endurance recommended) | Recordings live on the data partition |

**Constraint:** the Zero 2 W has one USB data port. It **cannot** use a USB capture dongle or webcam while acting as a gadget. That is why Profile A uses CSI only.

### 2.2 Profile B — Pi 4 Model B ("bench")

| Item | Notes |
|---|---|
| Raspberry Pi 4 (2 GB+) | |
| USB-C **power/data splitter** (data to host, power from a 5 V/3 A PSU) | The USB-C port is the gadget link (`dwc2`, `dr_mode=peripheral`). Without a splitter the Pi tries to draw power from the host |
| Capture: any **UVC** device on the USB-A ports | (a) HDMI→USB dongle (MS2109 = USB2 1080p30 MJPEG, MS2130 = USB3); (b) a webcam aimed at the screen; (c) an "HDMI-to-webcam" appliance. All appear as `/dev/videoN` UVC |
| Network | Ethernet and/or Wi-Fi |

Pi 5 is a candidate for a later profile. It has no hardware H.264 encoder, which affects recording (§6).

### 2.3 Capture source caveats

- **HDCP-protected output will not capture.** Crash-cart targets (BIOS, OS consoles, desktops) normally don't use HDCP.
- **Webcam pointed at a monitor:** frames are perspective-distorted and lower fidelity. A **4-corner calibration** (homography) maps camera pixels to normalized screen coordinates, so absolute-mouse clicks still land correctly (§5.2). OCR accuracy will be lower.
- **EDID:** the TC358743 needs an EDID loaded at boot (`v4l2-ctl --set-edid`). The image ships a 1080p-capable EDID. UVC dongles provide their own EDID.

## 3. System architecture

```
                 ┌──────────────────── Raspberry Pi (CrashCart image) ───────────────────┐
 Operator /      │                                                                        │
 Agent machine   │  ┌─────────────┐   HTTP(S)/WS   ┌──────────────────────────────┐       │   USB (gadget)   ┌───────────┐
 ┌───────────┐   │  │ Web UI      │◄──────────────►│ crashcartd  (core service)   │──────►│ /dev/hidg0 kbd ──►│           │
 │ Browser   │◄──┼─►│ (static)    │                │  • auth, TLS                 │       │ /dev/hidg1 rel ──►│  Air-     │
 │ SDK / CLI │   │  └─────────────┘                │  • HID engine + keymaps      │       │ /dev/hidg2 abs ──►│  gapped   │
 │ MCP server│   │                                 │  • MSD control (configfs)    │       │ mass storage   ──►│  host     │
 │ AI agent  │   │  ┌─────────────┐  /snapshot     │  • serial bridge (ttyGS0)    │       │ ACM serial     ◄─►│           │
 └───────────┘   │  │ ustreamer   │◄──────────────►│  • audit log (hash chain)    │       │                   │           │
    Wi-Fi /      │  │ MJPEG+stills│  /stream       │  • recorder control          │       │   HDMI out        │           │
    Ethernet /   │  └──────▲──────┘                │  • on-Pi script runner       │       │◄──────────────────┤           │
    none         │         │ V4L2                  └──────────────────────────────┘       │                   └───────────┘
                 │  ┌──────┴──────┐                ┌──────────────────────────────┐       │
                 │  │ CSI bridge  │                │ recorder (ffmpeg, HW H.264)  │       │
                 │  │ or UVC dev  │                └──────────────────────────────┘       │
                 │  └─────────────┘                                                       │
                 └────────────────────────────────────────────────────────────────────────┘
```

### 3.1 Processes (systemd units)

| Unit | Role | Language |
|---|---|---|
| `crashcart-firstboot.service` | One-shot: creates the data partition, ingests the boot config, generates secrets and TLS cert, enables overlayfs, reboots | shell + python3 |
| `crashcart-gadget.service` | One-shot: builds the USB composite gadget via configfs (§5) | shell |
| `crashcart-capture.service` | Detects the capture source, loads the EDID if CSI, runs `ustreamer` on `127.0.0.1:8081` | shell + ustreamer (C) |
| `crashcart-network.service` | Applies the network mode from config (AP / client / ethernet / off) | shell + NetworkManager |
| `crashcartd.service` | Core API, HID, MSD, serial, audit, recorder control, script runner | Rust |
| `crashcart-recorder@.service` | Session recording (ffmpeg) | ffmpeg |

`ustreamer` and ffmpeg do the video heavy lifting in native code, so the core service never touches raw frames on the hot path.

### 3.2 Storage layout

| Partition | FS | Mount | Contents |
|---|---|---|---|
| p1 boot | FAT32 | `/boot/firmware` | firmware, `config.txt`, **`crashcart.toml`** (user-editable on any PC) |
| p2 root | ext4 | `/` (read-only + overlayfs after firstboot) | OS + CrashCart |
| p3 data | ext4 | `/var/lib/crashcart` | `images/` (MSD), `recordings/`, `audit/`, `scripts/`, `secrets/` (0700), `tls/` |

Root auto-resize is disabled. Firstboot creates p3 across the remaining space instead.

## 4. Configuration (`/boot/firmware/crashcart.toml`)

```toml
[device]
hostname = "crashcart"

[network]
mode = "wifi-ap"            # off | wifi-ap | wifi-client | ethernet
[network.wifi_ap]
ssid = "crashcart-{serial}" # {serial} = last 6 of CPU serial
passphrase = ""             # empty => generated, written to crashcart-credentials.txt on boot partition
channel = 6
[network.wifi_client]
ssid = ""
passphrase = ""

[auth]
admin_password = ""         # plaintext here ONLY for provisioning; hashed + scrubbed from FAT on first boot
api_tokens = []             # optional pre-provisioned bearer tokens (also scrubbed)

[tls]
mode = "self-signed"        # self-signed | provided (place cert/key on boot partition; moved to /var/lib/crashcart/tls)

[gadget]
profile = "full"            # full | bios (kbd + rel mouse only, max compatibility) | custom
functions = ["keyboard", "mouse_rel", "mouse_abs", "mass_storage", "serial"]  # for profile=custom
keyboard_layout = "us"      # host's layout: us | uk | de | fr ...

[capture]
source = "auto"             # auto | csi | uvc
device = ""                 # override, e.g. /dev/video0
resolution = "1920x1080"
fps = 30
quality = 80                # MJPEG quality
webcam_calibration = ""     # "x0,y0;x1,y1;x2,y2;x3,y3" normalized corners (TL,TR,BR,BL) or set via UI

[recording]
enabled = true
fps = 5                     # recording fps (H.264 HW encode where available)
on_input_snapshot = true    # store a still at every input action (cheap, great for audit)
retention_days = 30

[audit]
enabled = true              # cannot be disabled via API; only via boot config (and that change is itself logged)
```

**Provisioning flow:** edit `crashcart.toml` on a PC, then flash or insert the card. On first boot, secrets are moved to `/var/lib/crashcart/secrets` and blanked in the FAT copy. Generated values (Wi-Fi passphrase, initial API token) are written to `crashcart-credentials.txt` on the boot partition, so the operator can read them by putting the card back in a PC. The operator should delete that file after reading.

## 5. USB gadget

A composite gadget built with **configfs** (`libcomposite`) in `os/gadget/crashcart-gadget.sh`. Default identity is the Linux Foundation multifunction composite gadget, `1d6b:0104`, with manufacturer/product strings "CrashCart". The device presents itself honestly as a composite KVM gadget.

| Function | Device | Report | Notes |
|---|---|---|---|
| Keyboard (boot protocol) | `/dev/hidg0` | 8 B: mods, rsvd, 6×keycode. Output report: LEDs | Works in BIOS, UEFI, GRUB and pre-boot unlock screens |
| Mouse, relative (boot protocol) | `/dev/hidg1` | 4 B: buttons, dx, dy, wheel | BIOS / legacy fallback |
| Mouse, absolute (tablet) | `/dev/hidg2` | 6 B: buttons, X(u16 0–32767), Y(u16), wheel | Exact positioning for AI and scripts. Native in Windows, Linux, macOS |
| Mass storage | `mass_storage.usb0` lun0 | — | Attach or eject an image at runtime. `cdrom=1` for ISOs, `ro` switch, removable |
| Serial (CDC-ACM) | `/dev/ttyGS0` | — | Host sees `/dev/ttyACM0` / `COMx`. Bridged to WebSocket |

**Profiles:** `full` (all five) and `bios` (keyboard + relative mouse only). Some firmware rejects large composites, so `bios` is the fallback. A runtime profile switch re-enumerates the gadget.

### 5.1 Keyboard engine
- Text → HID: per-layout keymap (`common/keymap/<layout>.json`). The **host's** layout must be configured.
- Named keys and chords: `ctrl+alt+delete`, `win+r`, `f12`, … with configurable hold, inter-key delay and per-character delay (BIOS screens often drop fast input).
- `release_all` safety: on API disconnect or error the engine always sends an all-zero report. That prevents stuck keys.
- The LED output report (Caps/Num/Scroll lock) is read back and exposed in the API (useful for "is caps lock on?" checks).

### 5.2 Mouse engine
- Absolute coordinates are **normalized floats 0.0–1.0** in screen space. They map to 0–32767 HID logical.
- Pixel coordinates are accepted against the current capture resolution.
- Webcam mode: a homography from the 4 calibrated corners converts frame pixels to screen coordinates.
- Relative mode for BIOS, with chunking (±127 per report) and optional acceleration-free "precise" stepping.

### 5.3 Mass storage
- Images are stored in `/var/lib/crashcart/images` and uploaded through the API/UI, or copied onto the data partition offline.
- `attach(image, cdrom, readonly)` / `eject()`. Read-only is the default. Every attach, eject and image hash (SHA-256) is audited.
- Note: many air-gapped hosts run USB device-control policies that block mass storage. HID usually still works. This is expected and isn't worked around.

## 6. Video capture & recording

- `ustreamer` captures from V4L2 and serves `GET /stream` (MJPEG) and `GET /snapshot` (latest JPEG) on localhost. Hardware JPEG is used where available (`--encoder=m2m-image` on CSI/UYVY). UVC dongles already deliver MJPEG, which is passed through.
- `crashcartd` proxies these under auth: `/api/v1/screen/stream`, `/api/v1/screen/snapshot?format=jpeg|png&scale=…`.
- Snapshots for AI are full resolution. An optional `scale` reduces token cost for the agent.
- **Recording:** ffmpeg reads the ustreamer stream at `recording.fps` and encodes H.264 with `h264_v4l2m2m` (Zero 2 W and Pi 4 have HW encoders) into 10-minute segmented MKV files. Each segment's SHA-256 goes into the audit log. Optional per-input-action stills.
- Budget: 1080p H.264 at 5 fps ≈ 0.5–1 Mbit/s ≈ 0.3 GB/hour.

## 7. API (core service)

Base path `/api/v1`. HTTPS only (except during the bake-off). Auth via `Authorization: Bearer <token>`, or a session cookie for the UI. The normative behavior contract is `api/CONTRACT.md` (an OpenAPI document will be generated from it in M3).

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | liveness + versions + capture/gadget state |
| GET | `/screen/snapshot` | JPEG/PNG still (`format`, `scale`) |
| GET | `/screen/stream` | MJPEG multipart stream |
| POST | `/hid/keyboard/type` | `{text, delay_ms}` |
| POST | `/hid/keyboard/press` | `{keys:["ctrl","alt","delete"], hold_ms}` chord |
| GET | `/hid/keyboard/leds` | caps/num/scroll state |
| POST | `/hid/mouse/move` | `{x,y}` normalized absolute, or `{dx,dy,relative:true}` |
| POST | `/hid/mouse/click` | `{button, x?, y?, count}` |
| POST | `/hid/mouse/scroll` | `{dy}` |
| POST | `/hid/release_all` | panic button |
| GET/POST/DELETE | `/msd/images`, `/msd/attach`, `/msd/eject` | mass storage |
| WS | `/ws` | low-latency input events in; status, LED and serial events out |
| WS | `/serial` | raw bridge to `/dev/ttyGS0` |
| POST | `/recording/start`, `/recording/stop`, GET `/recording/segments` | session recording |
| GET | `/audit/tail`, `/audit/verify`, `/audit/export` | audit trail |
| POST | `/scripts/run`, GET `/scripts/{id}` | on-Pi script runner (standalone mode) |

## 8. Control modes

### 8.1 Remote KVM (person)
A static web UI served by `crashcartd`: live MJPEG view, keyboard capture (browser keydown events → WS key events, using physical `code` values so layout issues are minimized), absolute mouse from canvas clicks, a chord toolbar (Ctrl-Alt-Del, Win, F-keys), paste-as-typing, MSD panel, serial console, a recording indicator, and an audit viewer.

### 8.2 Scripted automation
- **Client SDK** (Python, `crashcart-sdk`) runs on the operator machine: `cc.type()`, `cc.press()`, `cc.click(x,y)`, `cc.screenshot()`, `cc.wait_for_text("Login:", timeout=30)` with OCR run client-side (Tesseract or other), and `cc.wait_for_image(template)`.
- **On-Pi runner** for **standalone (network off)** mode: scripts are dropped in `/var/lib/crashcart/scripts`, or on a USB stick on the Pi 4. A restricted YAML DSL with `type`, `press`, `click`, `sleep`, `screenshot`, `wait_for_image` (OpenCV template match on downscaled frames), `wait_for_pixel`, and optional `wait_for_text` (Tesseract, slow: about 2–5 s per frame on a Zero). Can be triggered at boot by config, or by a GPIO button.

```yaml
# example: scripts/bios-boot-usb.yaml
name: boot-from-usb
steps:
  - press: f12
    repeat: 10
    interval_ms: 500
  - wait_for_image: {template: templates/boot-menu.png, timeout_s: 30}
  - press: down
  - press: enter
  - screenshot: after-boot-select
```

### 8.3 AI agent
- **MCP server** (`crashcart-mcp`, ships in the SDK and runs on the operator/agent machine) exposes these tools: `screenshot`, `type_text`, `press_keys`, `mouse_move`, `click`, `scroll`, `msd_attach`, `serial_read/write`, `wait`. It talks to the Pi API. The Pi stays thin.
- Optional "computer-use"-style adapter: maps the standard computer-use action schema onto the API, with screenshot scaling and coordinate mapping.
- Guardrails: per-session action rate limit, a configurable "confirm before" list (e.g. chords containing `delete`, MSD attach), and the audit log tags every action with `actor=agent:<id>`.

### 8.4 Record & replay
- Records input events (from the UI or API) with relative timestamps, plus **checkpoint screenshots** at configurable points.
- Replay re-issues events with timing (scalable). At each checkpoint it compares the live frame to the recorded one (perceptual hash / SSIM, with a threshold). On mismatch it can pause, abort, or retry with a wait.
- Recordings are stored as YAML in the same DSL as §8.2, so they're editable by hand.

## 9. Security

| Control | Design |
|---|---|
| No default credentials | Admin password and tokens come from `crashcart.toml` or are generated at firstboot. The API refuses to start remote listeners until auth is provisioned |
| TLS | Self-signed cert generated at firstboot (SAN = hostname + IPs), or a provided cert/key. HSTS on the UI |
| Tokens | Random 256-bit bearer tokens, stored as SHA-256 (high-entropy tokens don't need a slow hash). The admin password is stored as scrypt. Scoped: `view`, `control`, `admin` |
| Audit log | Append-only JSONL at `/var/lib/crashcart/audit/YYYY-MM-DD.jsonl`. Each record holds `seq, ts, actor, action, params, prev_hash, hash`, where `hash = SHA-256(prev_hash ‖ canonical_json(record))`. Every N records or minutes a **checkpoint** is written, signed with a device Ed25519 key generated at firstboot. `/audit/verify` recomputes the chain. Typed text is logged (configurable to redact as `len` + hash, for password entry) |
| Recording integrity | Segment hashes are chained into the audit log |
| Network exposure | Listens only on the configured interface. `off` mode means no IP listeners at all. The SSH server is disabled by default and enabled only by config |
| Host isolation | The Pi never routes between the operator network and the host. The only host link is USB HID/MSD/ACM and HDMI-in. No USB-Ethernet gadget function by default |
| Physical | The SD card holds secrets: use the full image on an encrypted card if required (future: LUKS data partition, with the key from a TPM-less passphrase at boot) |

## 10. Core language bake-off

> **Result (2026-11-27): Rust.** See `docs/adr/0001-core-service-language.md` for numbers and rationale.

Three prototypes implement the **same minimal contract** (`api/CONTRACT.md`) in `prototypes/{python,go,rust}`:

**Bake-off scope:** `/health`, `/screen/snapshot` (proxy to an upstream ustreamer URL, or a file in dev mode), keyboard `type` + `press`, mouse `move` + `click` + `scroll`, `release_all`, the `/ws` input channel, bearer auth, and the hash-chained audit log. HID devices are configurable paths, so dev/CI can use regular files or FIFOs and read the reports back. Shared keymap from `common/keymap/us.json`.

**Measured by `bench/bench.py` (same harness for all):**

| Criterion | Weight | How |
|---|---|---|
| Idle RSS memory on Zero 2 W | 20% | `/proc/<pid>/status` VmRSS |
| HID latency p50/p99 (HTTP request → bytes written) | 20% | bench client + timestamps in report sink |
| WS input latency p99 under 200 events/s | 15% | bench |
| Snapshot proxy throughput / latency | 10% | bench |
| CPU % under load (Zero 2 W) | 10% | `pidstat` |
| Correctness (contract test suite passes) | gate | `bench/contract_test.py` |
| Code size / clarity, build + cross-compile complexity, deploy size | 15% | review |
| Ecosystem fit (SDK/MCP/script runner/OpenCV reuse) | 10% | review |

## 11. Image build

- `image/` contains a **pi-gen** custom stage (`stage-crashcart`) on top of `stage0–stage2` (Lite), arm64.
- `image/build.sh` clones pinned pi-gen, links the stage, and runs `build-docker.sh`. Output: `deploy/crashcart-<ver>-arm64.img.xz` + SHA-256.
- The stage installs packages (`ustreamer`, `v4l-utils`, `ffmpeg`, `python3`, `network-manager`, `hostapd`/NM AP, `tesseract-ocr` optional), the CrashCart files, `config.txt` overlays (`dtoverlay=dwc2,dr_mode=peripheral`; Zero: `dtoverlay=tc358743`, `cma=128M`; `[pi4]` / `[pi02]` conditional sections), and enables the units. It disables root auto-resize.
- CI (GitHub Actions, arm64 runner or qemu): build the image, run the contract tests against crashcartd in a container, publish artifacts.

## 12. Test plan

1. **Unit / contract:** keymap and report-encoding tests, audit-chain tests, API contract tests with file-backed HID sinks (CI, no hardware).
2. **Gadget smoke on hardware:** host-side test tool (Linux, `evtest`/`hid-tools`) verifies each report. Windows/macOS manual checklist.
3. **Compatibility matrix:** Windows 10/11, RHEL/Ubuntu, macOS, plus BIOS/UEFI from Dell, HP, Lenovo and Supermicro, and a VM via USB passthrough. Record keyboard-in-BIOS, abs mouse, MSD boot.
4. **Capture:** CSI at 1080p30/60 sources; MS2109/MS2130 dongles; a webcam with calibration; resolution-change handling (host reboot → mode switch).
5. **Soak:** 24 h stream + recording + periodic input on a Zero 2 W. Watch memory, temperature and SD writes.
6. **Security:** auth bypass tests, audit tamper detection, `off` mode has no listening sockets (`ss -tlnp`).

## 13. Milestones

| # | Milestone | Exit criteria |
|---|---|---|
| M0 | Spec sign-off + scaffolding | This doc reviewed. Repo skeleton, gadget + capture scripts, pi-gen stage |
| M1 | Language bake-off ✅ (Zero 2 W bench pending) | 3 prototypes pass the contract tests. Decision recorded (ADR 0001: Rust) |
| M2 | Bootable image v0.1 | Flash → gadget enumerates → snapshot over Wi-Fi AP → type in host BIOS |
| M3 | Full API + web UI + audit + recording | §7 complete, UI usable for remote KVM |
| M4 | SDK + MCP + script runner + record/replay | AI agent completes a scripted login on a test host |
| M5 | Hardening + compat matrix + docs | §12 green, v1.0 image |

## 14. Open questions / risks

1. **Default network mode when no config is provided:** `wifi-ap` with a generated passphrase (current proposal), or `off`?
2. **Typed-text logging:** log plaintext by default, or redact by default (length + hash)? Proposed: plaintext, with a `redact` flag on each request.
3. **Pi 4 USB-C gadget + splitter** power sequencing. Validate with the specific splitter. Some hosts don't enumerate until the Pi is fully booted (≈15–25 s). Consider a faster boot target.
4. **TC358743 board sourcing** and 1080p60-source handling (the bridge must downscale or the source must be 30 Hz; EDID advertises 1080p30 preferred).
5. **Host USB device-control policies** may block MSD and ACM. The `bios` profile is the minimal fallback.
6. **Pi 5 profile** later (no HW H.264 → software or MJPEG recording).
7. **Authorization:** intended for systems the operator is authorized to administer. The audit trail supports that accountability.
