"""Contract test suite for crashcartd implementations (see api/CONTRACT.md).

Usage:
    CRASHCART_IMPL=python pytest -q bench/contract_test.py
    CRASHCART_IMPL=go     pytest -q bench/contract_test.py
    CRASHCART_IMPL=rust   pytest -q bench/contract_test.py

Each implementation provides an executable `prototypes/<impl>/run.sh` that execs the server in the
foreground, configured purely from CRASHCART_* environment variables. The harness builds a sandbox
(file-backed HID sinks, audit dir, snapshot file), starts the server, and inspects the bytes written.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pathlib
import re
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request

import pytest
import websockets

ROOT = pathlib.Path(__file__).resolve().parents[1]
IMPL = os.environ.get("CRASHCART_IMPL", "python")
TOKEN = "test-token-0123456789abcdef"
ACTOR = "token:" + hashlib.sha256(TOKEN.encode()).hexdigest()[:8]
JPEG = b"\xff\xd8\xff\xe0" + b"CRASHCART-TEST-FRAME" * 50 + b"\xff\xd9"
ZERO8 = bytes(8)


def logical(v: float) -> int:
    return int(min(max(v, 0.0), 1.0) * 32767 + 0.5)


def abs_report(buttons: int, x: int, y: int, wheel: int = 0) -> bytes:
    return bytes([buttons]) + x.to_bytes(2, "little") + y.to_bytes(2, "little") + (wheel & 0xFF).to_bytes(1, "little")


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class Server:
    def __init__(self, sandbox: pathlib.Path):
        self.sb = sandbox
        self.port = self._free_port()
        self.proc: subprocess.Popen | None = None
        self.offsets = {"kbd": 0, "rel": 0, "abs": 0}
        self.env = dict(
            os.environ,
            CRASHCART_LISTEN=f"127.0.0.1:{self.port}",
            CRASHCART_TOKEN=TOKEN,
            CRASHCART_HID_KEYBOARD=str(sandbox / "kbd"),
            CRASHCART_HID_MOUSE_REL=str(sandbox / "rel"),
            CRASHCART_HID_MOUSE_ABS=str(sandbox / "abs"),
            CRASHCART_SNAPSHOT_FILE=str(sandbox / "snap.jpg"),
            CRASHCART_AUDIT_DIR=str(sandbox / "audit"),
            CRASHCART_KEYMAP=str(ROOT / "common/keymap/us.json"),
        )
        (sandbox / "snap.jpg").write_bytes(JPEG)

    @staticmethod
    def _free_port() -> int:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        run = ROOT / "prototypes" / IMPL / "run.sh"
        assert run.exists(), f"missing {run}"
        self.proc = subprocess.Popen([str(run)], env=self.env, cwd=ROOT / "prototypes" / IMPL,
                                     start_new_session=True)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(self.base + "/api/v1/health", timeout=0.5) as r:
                    if r.status == 200:
                        return
            except Exception:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"server exited with {self.proc.returncode}")
                time.sleep(0.1)
        raise RuntimeError("server did not become healthy")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()

    # --- HTTP helpers ---
    def req(self, method: str, path: str, body=None, token: str | None = TOKEN):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            r.add_header("Content-Type", "application/json")
        if token:
            r.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                raw = resp.read()
                return resp.status, resp.headers.get("Content-Type", ""), raw
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type", ""), e.read()

    def post(self, path, body, **kw):
        status, _, raw = self.req("POST", "/api/v1" + path, body, **kw)
        return status, json.loads(raw) if raw else None

    # --- sink helpers ---
    def new(self, sink: str) -> bytes:
        p = self.sb / sink
        data = p.read_bytes() if p.exists() else b""
        out = data[self.offsets[sink]:]
        self.offsets[sink] = len(data)
        return out

    def drain(self):
        for k in self.offsets:
            self.new(k)

    def audit(self) -> list[dict]:
        p = self.sb / "audit" / "audit.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    s = Server(tmp_path_factory.mktemp(f"cc-{IMPL}"))
    s.start()
    yield s
    s.stop()


@pytest.fixture(autouse=True)
def _drain(srv):
    srv.drain()
    yield


def chunks(reports: bytes, size: int) -> list[bytes]:
    assert len(reports) % size == 0, f"{len(reports)} bytes not a multiple of {size}"
    return [reports[i:i + size] for i in range(0, len(reports), size)]


# ---------------------------------------------------------------- basics

def test_health_no_auth(srv):
    status, ctype, raw = srv.req("GET", "/api/v1/health", token=None)
    assert status == 200
    body = json.loads(raw)
    assert body == {"status": "ok", "impl": IMPL, "version": "0.1.0"}


@pytest.mark.parametrize("token", [None, "wrong"])
def test_auth_required(srv, token):
    status, _, raw = srv.req("POST", "/api/v1/hid/keyboard/type", {"text": "a"}, token=token)
    assert status == 401
    assert json.loads(raw) == {"error": "unauthorized"}
    status, _, _ = srv.req("GET", "/api/v1/screen/snapshot", token=token)
    assert status == 401
    assert srv.new("kbd") == b""


def test_snapshot(srv):
    status, ctype, raw = srv.req("GET", "/api/v1/screen/snapshot")
    assert status == 200 and ctype.startswith("image/jpeg") and raw == JPEG
    assert srv.audit()[-1]["action"] == "screen.snapshot"
    assert srv.audit()[-1]["params"] == {"bytes": len(JPEG)}


def test_snapshot_unavailable(srv):
    p = srv.sb / "snap.jpg"
    p.rename(srv.sb / "snap.bak")
    try:
        status, _, raw = srv.req("GET", "/api/v1/screen/snapshot")
        assert status == 502 and json.loads(raw) == {"error": "snapshot unavailable"}
    finally:
        (srv.sb / "snap.bak").rename(p)


# ---------------------------------------------------------------- keyboard

def test_type_text(srv):
    status, body = srv.post("/hid/keyboard/type", {"text": "aA!\n"})
    assert status == 200 and body == {"ok": True, "reports": 8}
    r = chunks(srv.new("kbd"), 8)
    assert r == [
        bytes([0, 0, 0x04, 0, 0, 0, 0, 0]), ZERO8,
        bytes([2, 0, 0x04, 0, 0, 0, 0, 0]), ZERO8,
        bytes([2, 0, 0x1E, 0, 0, 0, 0, 0]), ZERO8,
        bytes([0, 0, 0x28, 0, 0, 0, 0, 0]), ZERO8,
    ]
    rec = srv.audit()[-1]
    assert rec["action"] == "keyboard.type" and rec["params"] == {"len": 4, "text": "aA!\n"}


def test_type_unmappable_writes_nothing(srv):
    status, body = srv.post("/hid/keyboard/type", {"text": "ok\u00e9"})
    assert status == 400 and "unmappable character" in body["error"]
    assert srv.new("kbd") == b""


def test_type_validation(srv):
    assert srv.post("/hid/keyboard/type", {"text": ""})[0] == 400
    assert srv.post("/hid/keyboard/type", {})[0] == 400
    assert srv.post("/hid/keyboard/type", {"text": "a", "delay_ms": 5000})[0] == 400
    assert srv.new("kbd") == b""


def test_press_chord(srv):
    status, body = srv.post("/hid/keyboard/press", {"keys": ["Ctrl", "alt", "DELETE"], "hold_ms": 10})
    assert status == 200 and body == {"ok": True, "reports": 2}
    assert chunks(srv.new("kbd"), 8) == [bytes([0x05, 0, 0x4C, 0, 0, 0, 0, 0]), ZERO8]
    assert srv.audit()[-1]["params"] == {"keys": ["ctrl", "alt", "delete"], "hold_ms": 10}


def test_press_default_hold_and_order(srv):
    status, _ = srv.post("/hid/keyboard/press", {"keys": ["b", "a", "shift"]})
    assert status == 200
    assert chunks(srv.new("kbd"), 8) == [bytes([0x02, 0, 0x05, 0x04, 0, 0, 0, 0]), ZERO8]
    assert srv.audit()[-1]["params"]["hold_ms"] == 50


def test_press_errors(srv):
    s, b = srv.post("/hid/keyboard/press", {"keys": ["nope"]})
    assert s == 400 and b["error"] == "unknown key: nope"
    assert srv.post("/hid/keyboard/press", {"keys": list("abcdefg")})[0] == 400
    assert srv.post("/hid/keyboard/press", {"keys": []})[0] == 400
    assert srv.new("kbd") == b""


# ---------------------------------------------------------------- mouse

def test_move_abs(srv):
    status, body = srv.post("/hid/mouse/move", {"x": 0.5, "y": 1})
    assert status == 200 and body == {"ok": True, "reports": 1}
    assert srv.new("abs") == abs_report(0, 16384, 32767)
    assert srv.audit()[-1]["params"] == {"x": 16384, "y": 32767}


def test_move_abs_out_of_range(srv):
    assert srv.post("/hid/mouse/move", {"x": 1.5, "y": 0})[0] == 400
    assert srv.post("/hid/mouse/move", {"x": -0.1, "y": 0})[0] == 400
    assert srv.new("abs") == b""


def test_move_rel_chunking(srv):
    status, body = srv.post("/hid/mouse/move", {"dx": 300, "dy": -10, "relative": True})
    assert status == 200 and body == {"ok": True, "reports": 3}
    assert chunks(srv.new("rel"), 4) == [
        bytes([0, 127, (-10) & 0xFF, 0]), bytes([0, 127, 0, 0]), bytes([0, 46, 0, 0])]


def test_click_with_position(srv):
    status, body = srv.post("/hid/mouse/click", {"x": 0.25, "y": 0.75, "count": 2})
    assert status == 200 and body == {"ok": True, "reports": 5}
    x, y = logical(0.25), logical(0.75)
    assert chunks(srv.new("abs"), 6) == [
        abs_report(0, x, y), abs_report(1, x, y), abs_report(0, x, y), abs_report(1, x, y), abs_report(0, x, y)]
    assert srv.audit()[-1]["params"] == {"button": "left", "count": 2, "x": x, "y": y}


def test_click_right_at_current_position(srv):
    srv.post("/hid/mouse/move", {"x": 0.1, "y": 0.2})
    srv.drain()
    status, body = srv.post("/hid/mouse/click", {"button": "right"})
    assert status == 200 and body["reports"] == 2
    x, y = logical(0.1), logical(0.2)
    assert chunks(srv.new("abs"), 6) == [abs_report(2, x, y), abs_report(0, x, y)]


def test_click_validation(srv):
    assert srv.post("/hid/mouse/click", {"button": "side"})[0] == 400
    assert srv.post("/hid/mouse/click", {"x": 0.5})[0] == 400
    assert srv.post("/hid/mouse/click", {"count": 4})[0] == 400
    assert srv.new("abs") == b""


def test_scroll(srv):
    srv.post("/hid/mouse/move", {"x": 0, "y": 0})
    srv.drain()
    status, body = srv.post("/hid/mouse/scroll", {"dy": -200})
    assert status == 200 and body["reports"] == 2
    assert chunks(srv.new("abs"), 6) == [abs_report(0, 0, 0, -127), abs_report(0, 0, 0, -73)]
    assert srv.post("/hid/mouse/scroll", {"dy": 0})[0] == 400


def test_release_all(srv):
    srv.post("/hid/mouse/move", {"x": 1, "y": 1})
    srv.drain()
    status, body = srv.post("/hid/release_all", {})
    assert status == 200 and body == {"ok": True, "reports": 3}
    assert srv.new("kbd") == ZERO8
    assert srv.new("abs") == abs_report(0, 32767, 32767)
    assert srv.new("rel") == bytes(4)


# ---------------------------------------------------------------- websocket

async def _ws(srv, msgs, via_query=False):
    url = f"ws://127.0.0.1:{srv.port}/api/v1/ws"
    kw = {}
    if via_query:
        url += f"?token={TOKEN}"
    else:
        kw["additional_headers"] = {"Authorization": f"Bearer {TOKEN}"}
    replies = []
    async with websockets.connect(url, **kw) as ws:
        for m in msgs:
            await ws.send(json.dumps(m))
            if "seq" in m:
                replies.append(json.loads(await asyncio.wait_for(ws.recv(), 5)))
    await asyncio.sleep(0.3)  # let close-time release_all land
    return replies


def test_ws_keys_and_ack(srv):
    replies = asyncio.run(_ws(srv, [
        {"type": "key", "key": "shift", "down": True, "seq": 1},
        {"type": "key", "key": "a", "down": True, "seq": 2},
        {"type": "key", "key": "a", "down": False, "seq": 3},
        {"type": "key", "key": "b", "down": False, "seq": 4},  # not pressed: no report
        {"type": "key", "key": "shift", "down": False, "seq": 5},
    ]))
    assert replies == [{"type": "ack", "seq": i} for i in range(1, 6)]
    r = chunks(srv.new("kbd"), 8)
    assert r[:4] == [bytes([2, 0, 0, 0, 0, 0, 0, 0]), bytes([2, 0, 4, 0, 0, 0, 0, 0]),
                     bytes([2, 0, 0, 0, 0, 0, 0, 0]), ZERO8]
    assert r[4:] == [ZERO8]  # release_all on close
    actions = [a["action"] for a in srv.audit()[-7:]]
    assert actions == ["ws.open"] + ["ws.key"] * 5 + ["ws.close"]
    assert srv.audit()[-6]["params"] == {"down": True, "key": "shift"}


def test_ws_mouse_and_errors(srv):
    replies = asyncio.run(_ws(srv, [
        {"type": "mouse_abs", "x": 0.5, "y": 0.5, "buttons": 1, "seq": 1},
        {"type": "bogus", "seq": 2},
        {"type": "mouse_rel", "dx": 200, "dy": 0, "buttons": 0, "seq": 3},
        {"type": "wheel", "dy": 3, "seq": 4},
    ], via_query=True))
    assert replies[0] == {"type": "ack", "seq": 1}
    assert replies[1]["type"] == "error" and replies[1]["seq"] == 2
    assert replies[2:] == [{"type": "ack", "seq": 3}, {"type": "ack", "seq": 4}]
    a = chunks(srv.new("abs"), 6)
    m = logical(0.5)
    assert a[0] == abs_report(1, m, m)
    assert a[1] == abs_report(0, m, m, 3)
    assert a[2] == abs_report(0, m, m)  # release_all
    assert chunks(srv.new("rel"), 4)[:2] == [bytes([0, 127, 0, 0]), bytes([0, 73, 0, 0])]
    recs = [r for r in srv.audit() if r["action"] == "ws.mouse_abs"]
    assert recs[-1]["params"] == {"buttons": 1, "x": m, "y": m}


def test_ws_requires_auth(srv):
    async def go():
        with pytest.raises(Exception):
            async with websockets.connect(f"ws://127.0.0.1:{srv.port}/api/v1/ws") as ws:
                await ws.send(json.dumps({"type": "key", "key": "a", "down": True, "seq": 1}))
                await asyncio.wait_for(ws.recv(), 2)
    asyncio.run(go())
    assert srv.new("kbd") == b""


# ---------------------------------------------------------------- audit

TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")


def verify_chain(records, raw_lines):
    prev = "0" * 64
    for i, (rec, line) in enumerate(zip(records, raw_lines), start=1):
        assert rec["seq"] == i
        assert rec["prev_hash"] == prev
        assert TS_RE.match(rec["ts"]), rec["ts"]
        assert rec["actor"] == ACTOR
        body = {k: v for k, v in rec.items() if k != "hash"}
        assert rec["hash"] == hashlib.sha256(canonical(body).encode()).hexdigest(), f"bad hash at seq {i}"
        assert line == canonical(rec), f"non-canonical line at seq {i}"
        prev = rec["hash"]


def test_audit_chain_and_escaping(srv):
    srv.post("/hid/keyboard/type", {"text": "<a&b> \"q\" \\ \t"})
    p = srv.sb / "audit" / "audit.jsonl"
    lines = p.read_text(encoding="utf-8").splitlines()
    verify_chain([json.loads(l) for l in lines], lines)


def test_audit_resume_after_restart(tmp_path):
    s = Server(tmp_path)
    s.start()
    try:
        s.post("/hid/keyboard/type", {"text": "x"})
    finally:
        s.stop()
    n = len(s.audit())
    s.start()
    try:
        s.post("/hid/keyboard/type", {"text": "y"})
    finally:
        s.stop()
    lines = (tmp_path / "audit" / "audit.jsonl").read_text().splitlines()
    recs = [json.loads(l) for l in lines]
    assert len(recs) == n + 1
    verify_chain(recs, lines)


# ---------------------------------------------------------------- v0.2 rules

def test_v02_error_texts(srv):
    s, b = srv.post("/hid/keyboard/type", {"text": "xé"})
    assert s == 400 and b == {"error": "unmappable character: 'é'"}
    s, b = srv.post("/hid/keyboard/press", {"keys": ["NoPe"]})
    assert s == 400 and b == {"error": "unknown key: NoPe"}


def test_v02_delta_limits(srv):
    assert srv.post("/hid/mouse/move", {"dx": 32768, "relative": True})[0] == 400
    assert srv.post("/hid/mouse/move", {"dy": -32768, "relative": True})[0] == 400
    assert srv.post("/hid/mouse/scroll", {"dy": 32768})[0] == 400
    assert srv.new("rel") == b"" and srv.new("abs") == b""
    s, b = srv.post("/hid/mouse/move", {"dx": 0, "dy": 0, "relative": True})
    assert s == 200 and b["reports"] == 0


def test_v02_ws_rules(srv):
    n_before = len(srv.audit())
    replies = asyncio.run(_ws(srv, [
        {"type": "mouse_abs", "x": 1.7, "y": -0.2, "buttons": 0, "seq": 1},   # clamped
        {"type": "mouse_rel", "dx": 0, "dy": 0, "buttons": 2, "seq": 2},      # button-only: 1 report
        {"type": "mouse_rel", "dx": 130, "dy": 0, "buttons": 1, "seq": 3},    # buttons in every chunk
        {"type": "wheel", "dy": 0, "seq": 4},                                 # accepted, no report
        {"type": "mouse_rel", "dx": 40000, "dy": 0, "seq": 5},                # over limit
        {"type": "nonsense", "seq": 6},                                       # invalid: not audited
    ]))
    assert [r["type"] for r in replies] == ["ack", "ack", "ack", "ack", "error", "error"]
    a = chunks(srv.new("abs"), 6)
    assert a[0] == abs_report(0, 32767, 0)
    assert a[1:] == [abs_report(0, 32767, 0)]  # only the close-time release
    assert chunks(srv.new("rel"), 4) == [bytes([2, 0, 0, 0]), bytes([1, 127, 0, 0]), bytes([1, 3, 0, 0]), bytes(4)]
    actions = [r["action"] for r in srv.audit()[n_before:]]
    assert actions == ["ws.open", "ws.mouse_abs", "ws.mouse_rel", "ws.mouse_rel", "ws.wheel", "ws.close"]


def test_v02_ws_key_state_shared_and_repeat(srv):
    async def go():
        url = f"ws://127.0.0.1:{srv.port}/api/v1/ws?token={TOKEN}"
        async with websockets.connect(url) as a, websockets.connect(url) as b:
            await a.send(json.dumps({"type": "key", "key": "shift", "down": True, "seq": 1}))
            await a.recv()
            await b.send(json.dumps({"type": "key", "key": "a", "down": True, "seq": 1}))
            await b.recv()
            await b.send(json.dumps({"type": "key", "key": "a", "down": True, "seq": 2}))
            await b.recv()
            await b.close()
            await asyncio.sleep(0.3)   # b's close clears the shared state
            await a.send(json.dumps({"type": "key", "key": "c", "down": True, "seq": 2}))
            await a.recv()
        await asyncio.sleep(0.3)
    asyncio.run(go())
    r = chunks(srv.new("kbd"), 8)
    assert r[:3] == [bytes([2, 0, 0, 0, 0, 0, 0, 0]), bytes([2, 0, 4, 0, 0, 0, 0, 0]), bytes([2, 0, 4, 0, 0, 0, 0, 0])]
    assert r[3] == ZERO8                                   # release on b close
    assert r[4] == bytes([0, 0, 0x06, 0, 0, 0, 0, 0])      # shift no longer held


def test_v02_nonblocking_hid(tmp_path):
    """A host that stops polling must yield 503 within ~100 ms per report, not hang the server."""
    import fcntl
    s = Server(tmp_path)
    fifo = tmp_path / "kbd"
    os.mkfifo(fifo)
    rfd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)   # a reader that never reads = host not polling
    try:
        cap = fcntl.fcntl(rfd, fcntl.F_GETPIPE_SZ) // 8  # reports that fit
        s.start()
        k = (cap - 2) // 2                                 # leave room for exactly 2 more reports
        assert k <= 4096
        assert s.post("/hid/keyboard/type", {"text": "a" * k})[0] == 200
        t = time.perf_counter()
        status, body = s.post("/hid/keyboard/type", {"text": "bcd"})
        elapsed = time.perf_counter() - t
        assert status == 503 and body == {"error": "hid device not ready"}
        assert elapsed < 1.0, f"took {elapsed:.2f}s"
        assert s.req("GET", "/api/v1/health", token=None)[0] == 200
        assert s.audit()[-1]["action"] == "hid.write_failed"
        assert s.audit()[-1]["params"] == {"action": "keyboard.type", "device": "kbd", "written": 2}
        data = b""
        while True:   # host resumes polling
            try:
                chunk = os.read(rfd, 65536)
            except BlockingIOError:
                break
            if not chunk:
                break
            data += chunk
        reps = chunks(data, 8)
        assert len(reps) == 2 * k + 2
        assert reps[-2:] == [bytes([0, 0, 0x05, 0, 0, 0, 0, 0]), ZERO8]
        assert s.post("/hid/keyboard/type", {"text": "z"})[0] == 200   # recovers
        lines = (tmp_path / "audit" / "audit.jsonl").read_text().splitlines()
        verify_chain([json.loads(l) for l in lines], lines)
    finally:
        s.stop()
        os.close(rfd)


# ---------------------------------------------------------------- v0.3: hashed tokens file

def _exit_code(s: "Server") -> int:
    run = ROOT / "prototypes" / IMPL / "run.sh"
    p = subprocess.run([str(run)], env=s.env, cwd=ROOT / "prototypes" / IMPL, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return p.returncode


def test_v03_tokens_file(tmp_path):
    """First boot stores only SHA-256 hashes; the service must accept any listed token and nothing else."""
    other = "second-token-xyz"
    tf = tmp_path / "tokens.sha256"
    tf.write_text("# written by crashcart-firstboot\n\n"
                  f"{hashlib.sha256(TOKEN.encode()).hexdigest()} admin\n"
                  f"{hashlib.sha256(other.encode()).hexdigest().upper()} control\n")
    s = Server(tmp_path)
    del s.env["CRASHCART_TOKEN"]
    s.env["CRASHCART_TOKENS_FILE"] = str(tf)
    s.start()
    try:
        assert s.post("/hid/keyboard/press", {"keys": ["a"]})[0] == 200
        assert s.post("/hid/keyboard/press", {"keys": ["a"]}, token=other)[0] == 200
        assert s.post("/hid/keyboard/press", {"keys": ["a"]}, token="wrong")[0] == 401
        assert s.post("/hid/keyboard/press", {"keys": ["a"]}, token=hashlib.sha256(TOKEN.encode()).hexdigest())[0] == 401
        recs = s.audit()
        assert [r["actor"] for r in recs] == [ACTOR, ACTOR]   # per-process actor = first configured token
    finally:
        s.stop()


def test_v03_token_and_file_combined(tmp_path):
    other = "second-token-xyz"
    tf = tmp_path / "tokens.sha256"
    tf.write_text(hashlib.sha256(other.encode()).hexdigest() + "\n")
    s = Server(tmp_path)
    s.env["CRASHCART_TOKENS_FILE"] = str(tf)
    s.start()
    try:
        assert s.post("/hid/keyboard/press", {"keys": ["a"]})[0] == 200
        assert s.post("/hid/keyboard/press", {"keys": ["a"]}, token=other)[0] == 200
        assert {r["actor"] for r in s.audit()} == {ACTOR}     # CRASHCART_TOKEN comes first
    finally:
        s.stop()


@pytest.mark.parametrize("case", ["neither", "missing_file", "bad_hex", "short_hash", "only_comments"])
def test_v03_token_config_errors(tmp_path, case):
    s = Server(tmp_path)
    del s.env["CRASHCART_TOKEN"]
    tf = tmp_path / "tokens.sha256"
    if case != "neither":
        s.env["CRASHCART_TOKENS_FILE"] = str(tf)
    content = {"bad_hex": "zz" * 32 + " admin\n", "short_hash": "ab" * 16 + "\n", "only_comments": "# none\n\n"}
    if case in content:
        tf.write_text(content[case])
    assert _exit_code(s) == 2
