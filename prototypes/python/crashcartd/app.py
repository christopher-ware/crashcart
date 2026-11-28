"""crashcartd bake-off server: routing, validation, HID actions, WebSocket input channel."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import signal
import sys

from . import proto
from .audit import AuditLog
from .hid import BUTTONS, KBD_RELEASE, Hid, HidUnavailable, Keymap, abs_report, chunks, logical, rel_report

VERSION = "0.1.0"
HEALTH = json.dumps({"status": "ok", "impl": "python", "version": VERSION}, separators=(",", ":")).encode()
JSON = "application/json"
MAX_DELTA = 32767  # sanity bound on relative deltas / wheel (see README)


class BadRequest(Exception):
    pass


# ------------------------------------------------------------------------------- validation

def _int(body: dict, name: str, default=None, lo=None, hi=None) -> int:
    v = body.get(name, default)
    if type(v) is not int:  # rejects bool, float, None
        raise BadRequest(f"{name} must be an integer")
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise BadRequest(f"{name} out of range")
    return v


def _num(body: dict, name: str) -> float:
    v = body.get(name)
    if type(v) not in (int, float) or not math.isfinite(v):
        raise BadRequest(f"{name} must be a number")
    return v


def _norm(body: dict, name: str) -> int:
    v = _num(body, name)
    if not 0 <= v <= 1:
        raise BadRequest(f"{name} out of range")
    return logical(v)


def _xy(body: dict) -> tuple[int, int] | None:
    has_x, has_y = "x" in body, "y" in body
    if has_x != has_y:
        raise BadRequest("x and y must both be present or both absent")
    return (_norm(body, "x"), _norm(body, "y")) if has_x else None


class App:
    def __init__(self, env):
        self.token = env["CRASHCART_TOKEN"].encode()
        self.hid = Hid(env.get("CRASHCART_HID_KEYBOARD", "/dev/hidg0"),
                       env.get("CRASHCART_HID_MOUSE_REL", "/dev/hidg1"),
                       env.get("CRASHCART_HID_MOUSE_ABS", "/dev/hidg2"))
        default_km = os.path.join(os.path.dirname(__file__), "..", "..", "..", "common", "keymap", "us.json")
        self.km = Keymap(env.get("CRASHCART_KEYMAP") or default_km)
        self.snapshot_url = env.get("CRASHCART_SNAPSHOT_URL", "http://127.0.0.1:8081/snapshot")
        self.snapshot_file = env.get("CRASHCART_SNAPSHOT_FILE") or None
        actor = "token:" + hashlib.sha256(self.token).hexdigest()[:8]
        self.audit = AuditLog(env.get("CRASHCART_AUDIT_DIR", "/var/lib/crashcart/audit"), actor)
        self.hid_lock = asyncio.Lock()  # one HID action at a time, so sleeps can't interleave reports
        self.routes = {
            ("POST", "/api/v1/hid/keyboard/type"): self.kbd_type,
            ("POST", "/api/v1/hid/keyboard/press"): self.kbd_press,
            ("POST", "/api/v1/hid/mouse/move"): self.mouse_move,
            ("POST", "/api/v1/hid/mouse/click"): self.mouse_click,
            ("POST", "/api/v1/hid/mouse/scroll"): self.mouse_scroll,
            ("POST", "/api/v1/hid/release_all"): self.release_all,
        }
        self.paths = {p for _, p in self.routes} | {"/api/v1/health", "/api/v1/screen/snapshot", "/api/v1/ws"}

    def authorized(self, req: proto.Request, allow_query: bool = False) -> bool:
        auth = req.headers.get("authorization", "")
        if auth[:7].lower() == "bearer " and hmac.compare_digest(auth[7:].strip().encode(), self.token):
            return True
        if allow_query:
            tok = req.query_param("token")
            return tok is not None and hmac.compare_digest(tok.encode(), self.token)
        return False

    # --------------------------------------------------------------------------- connection

    async def handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                try:
                    req = await proto.read_request(reader)
                except proto.ProtocolError as e:
                    writer.write(_json_resp(e.status, {"error": e.message}, False))
                    break
                if req is None:
                    break
                if req.path == "/api/v1/ws" and proto.is_ws_upgrade(req):
                    await self.websocket(req, reader, writer)
                    break
                writer.write(await self.dispatch(req))
                await writer.drain()
                if not req.keep_alive:
                    break
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def dispatch(self, req: proto.Request) -> bytes:
        ka = req.keep_alive
        if req.path == "/api/v1/health" and req.method == "GET":
            return proto.response(200, HEALTH, JSON, ka)
        handler = self.routes.get((req.method, req.path))
        snapshot = req.path == "/api/v1/screen/snapshot" and req.method == "GET"
        if handler is None and not snapshot:
            status = 405 if req.path in self.paths else 404
            return _json_resp(status, {"error": "method not allowed" if status == 405 else "not found"}, ka)
        if not self.authorized(req):
            return _json_resp(401, {"error": "unauthorized"}, ka)
        if snapshot:
            return await self.snapshot(ka)
        try:
            body = json.loads(req.body) if req.body.strip() else {}
        except (ValueError, UnicodeDecodeError):
            return _json_resp(400, {"error": "invalid JSON"}, ka)
        if not isinstance(body, dict):
            return _json_resp(400, {"error": "body must be a JSON object"}, ka)
        try:
            reports = await handler(body)
        except BadRequest as e:
            return _json_resp(400, {"error": str(e)}, ka)
        except HidUnavailable:
            return _json_resp(503, {"error": "hid unavailable"}, ka)
        return _json_resp(200, {"ok": True, "reports": reports}, ka)

    # --------------------------------------------------------------------------- snapshot

    async def snapshot(self, ka: bool) -> bytes:
        try:
            if self.snapshot_file:
                with open(self.snapshot_file, "rb") as f:
                    data = f.read()
            else:
                data = await proto.http_get(self.snapshot_url, 2.0)
        except Exception:
            return _json_resp(502, {"error": "snapshot unavailable"}, ka)
        self.audit.record("screen.snapshot", {"bytes": len(data)})
        return proto.response(200, data, "image/jpeg", ka)

    # --------------------------------------------------------------------------- keyboard

    async def kbd_type(self, body: dict) -> int:
        text = body.get("text")
        if not isinstance(text, str) or not 1 <= len(text) <= 4096:
            raise BadRequest("text must be a string of 1..4096 characters")
        delay = _int(body, "delay_ms", 0, 0, 1000)
        chars = self.km.chars
        for c in text:
            if c not in chars:
                raise BadRequest(f"unmappable character: {c!r}")
        hid = self.hid
        hid.ensure(hid.kbd)
        async with self.hid_lock:
            for c in text:
                hid.kbd.write(chars[c])
                hid.kbd.write(KBD_RELEASE)
                if delay:
                    await asyncio.sleep(delay / 1000)
        self.audit.record("keyboard.type", {"len": len(text), "text": text})
        return 2 * len(text)

    async def kbd_press(self, body: dict) -> int:
        keys = body.get("keys")
        if not isinstance(keys, list) or not 1 <= len(keys) <= 10:
            raise BadRequest("keys must be a list of 1..10 key names")
        hold = _int(body, "hold_ms", 50, 0, 10000)
        mods, usages, names = 0, [], []
        for k in keys:
            if not isinstance(k, str):
                raise BadRequest("keys must be strings")
            name = k.lower()
            if name in self.km.modifiers:
                mods |= self.km.modifiers[name]
            elif name in self.km.keys:
                usages.append(self.km.keys[name])
            else:
                raise BadRequest(f"unknown key: {k}")
            names.append(name)
        if len(usages) > 6:
            raise BadRequest("at most 6 non-modifier keys")
        hid = self.hid
        hid.ensure(hid.kbd)
        async with self.hid_lock:
            hid.kbd.write(bytes((mods, 0, *usages, *(0,) * (6 - len(usages)))))
            if hold:
                await asyncio.sleep(hold / 1000)
            hid.kbd.write(KBD_RELEASE)
        self.audit.record("keyboard.press", {"keys": names, "hold_ms": hold})
        return 2

    # --------------------------------------------------------------------------- mouse

    async def mouse_move(self, body: dict) -> int:
        relative = body.get("relative", False)
        if type(relative) is not bool:
            raise BadRequest("relative must be a boolean")
        hid = self.hid
        if relative:
            dx = _int(body, "dx", 0, -MAX_DELTA, MAX_DELTA)
            dy = _int(body, "dy", 0, -MAX_DELTA, MAX_DELTA)
            hid.ensure(hid.rel)
            n = 0
            async with self.hid_lock:
                for cx, cy in chunks(dx, dy):
                    hid.rel.write(rel_report(0, cx, cy))
                    n += 1
            self.audit.record("mouse.move_rel", {"dx": dx, "dy": dy})
            return n
        if "x" not in body or "y" not in body:
            raise BadRequest("x and y are required (or dx, dy and relative: true)")
        x, y = _xy(body)
        hid.ensure(hid.abs)
        async with self.hid_lock:
            hid.abs.write(abs_report(0, x, y))
            hid.x, hid.y = x, y
        self.audit.record("mouse.move", {"x": x, "y": y})
        return 1

    async def mouse_click(self, body: dict) -> int:
        button = body.get("button", "left")
        if button not in BUTTONS:  # also rejects non-strings
            raise BadRequest("button must be left, right or middle")
        count = _int(body, "count", 1, 1, 3)
        pos = _xy(body)
        hid = self.hid
        hid.ensure(hid.abs)
        n = 0
        async with self.hid_lock:
            if pos:
                hid.x, hid.y = pos
                hid.abs.write(abs_report(0, *pos))
                n += 1
            down, up = abs_report(BUTTONS[button], hid.x, hid.y), abs_report(0, hid.x, hid.y)
            for _ in range(count):
                hid.abs.write(down)
                hid.abs.write(up)
            n += 2 * count
        self.audit.record("mouse.click", {"button": button, "count": count, "x": hid.x, "y": hid.y})
        return n

    async def mouse_scroll(self, body: dict) -> int:
        dy = _int(body, "dy", None, -MAX_DELTA, MAX_DELTA)
        if dy == 0:
            raise BadRequest("dy must be non-zero")
        hid = self.hid
        hid.ensure(hid.abs)
        n = 0
        async with self.hid_lock:
            for _, c in chunks(0, dy):
                hid.abs.write(abs_report(0, hid.x, hid.y, c))
                n += 1
        self.audit.record("mouse.scroll", {"dy": dy})
        return n

    async def release_all(self, body: dict) -> int:
        async with self.hid_lock:
            self.hid.release_all()
        self.audit.record("hid.release_all", {})
        return 3

    # --------------------------------------------------------------------------- websocket

    async def websocket(self, req: proto.Request, reader, writer) -> None:
        if not self.authorized(req, allow_query=True):
            writer.write(_json_resp(401, {"error": "unauthorized"}, False))
            return
        try:
            writer.write(proto.WebSocket.handshake(req))
        except proto.ProtocolError as e:
            writer.write(_json_resp(e.status, {"error": e.message}, False))
            return
        ws = proto.WebSocket(reader, writer)
        self.audit.record("ws.open", {})
        try:
            while (raw := await ws.recv()) is not None:
                reply = await self.ws_message(raw)
                if reply is not None:
                    await ws.send_text(json.dumps(reply, separators=(",", ":")))
        finally:
            await ws.close()
            try:
                async with self.hid_lock:
                    self.hid.release_all()
            except HidUnavailable:
                self.hid.mods, self.hid.pressed = 0, []
            self.audit.record("ws.close", {})

    async def ws_message(self, raw) -> dict | None:
        seq = None
        try:
            try:
                msg = json.loads(raw) if isinstance(raw, str) else None
            except ValueError:
                msg = None
            if not isinstance(msg, dict):
                raise BadRequest("message must be a JSON object")
            if "seq" in msg:
                if type(msg["seq"]) is not int:
                    raise BadRequest("seq must be an integer")
                seq = msg["seq"]
            handler = WS_HANDLERS.get(msg.get("type"))
            if handler is None:
                raise BadRequest(f"unknown message type: {msg.get('type')}")
            async with self.hid_lock:
                action, params = handler(self, msg)
            self.audit.record(action, params)
        except (BadRequest, HidUnavailable) as e:
            out = {"type": "error", "error": str(e) if isinstance(e, BadRequest) else "hid unavailable"}
            if seq is not None:
                out["seq"] = seq
            return out
        return {"type": "ack", "seq": seq} if seq is not None else None

    # Each WS handler validates fully before writing anything, and runs without awaiting.

    def ws_key(self, msg: dict):
        name, down = msg.get("key"), msg.get("down")
        if not isinstance(name, str) or type(down) is not bool:
            raise BadRequest("key must be a string and down a boolean")
        name = name.lower()
        hid, km = self.hid, self.km
        if name in km.modifiers:
            bit = km.modifiers[name]
            changed = down or bool(hid.mods & bit)
            if changed:
                hid.ensure(hid.kbd)
                hid.mods = hid.mods | bit if down else hid.mods & ~bit
        elif name in km.keys:
            usage = km.keys[name]
            if down:
                changed = usage in hid.pressed or len(hid.pressed) < 6
                if changed:
                    hid.ensure(hid.kbd)
                    if usage not in hid.pressed:
                        hid.pressed.append(usage)
            else:
                changed = usage in hid.pressed
                if changed:
                    hid.ensure(hid.kbd)
                    hid.pressed.remove(usage)
        else:
            raise BadRequest(f"unknown key: {msg['key']}")
        if changed:
            hid.kbd.write(hid.key_state_report())
        return "ws.key", {"down": down, "key": name}

    def ws_mouse_abs(self, msg: dict):
        x, y = logical(_num(msg, "x")), logical(_num(msg, "y"))
        buttons = _int(msg, "buttons", 0, 0, 7)
        hid = self.hid
        hid.ensure(hid.abs)
        hid.abs.write(abs_report(buttons, x, y))
        hid.x, hid.y = x, y
        return "ws.mouse_abs", {"buttons": buttons, "x": x, "y": y}

    def ws_mouse_rel(self, msg: dict):
        dx = _int(msg, "dx", 0, -MAX_DELTA, MAX_DELTA)
        dy = _int(msg, "dy", 0, -MAX_DELTA, MAX_DELTA)
        buttons = _int(msg, "buttons", 0, 0, 7)
        hid = self.hid
        hid.ensure(hid.rel)
        for cx, cy in chunks(dx, dy):
            hid.rel.write(rel_report(buttons, cx, cy))
        return "ws.mouse_rel", {"buttons": buttons, "dx": dx, "dy": dy}

    def ws_wheel(self, msg: dict):
        dy = _int(msg, "dy", None, -MAX_DELTA, MAX_DELTA)
        hid = self.hid
        hid.ensure(hid.abs)
        for _, c in chunks(0, dy):
            hid.abs.write(abs_report(0, hid.x, hid.y, c))
        return "ws.wheel", {"dy": dy}


WS_HANDLERS = {"key": App.ws_key, "mouse_abs": App.ws_mouse_abs,
               "mouse_rel": App.ws_mouse_rel, "wheel": App.ws_wheel}


def _json_resp(status: int, obj: dict, keep_alive: bool) -> bytes:
    return proto.response(status, json.dumps(obj, separators=(",", ":")).encode(), JSON, keep_alive)


def _parse_listen(s: str) -> tuple[str, int]:
    host, _, port = s.rpartition(":")
    return host.strip("[]") or "0.0.0.0", int(port)


async def serve(env) -> None:
    app = App(env)
    host, port = _parse_listen(env.get("CRASHCART_LISTEN", "127.0.0.1:8080"))
    conns: set[asyncio.Task] = set()

    async def on_conn(reader, writer):
        task = asyncio.current_task()
        conns.add(task)
        try:
            await app.handle_conn(reader, writer)
        finally:
            conns.discard(task)

    server = await asyncio.start_server(on_conn, host, port, limit=proto.MAX_HEAD, reuse_address=True)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    print(f"crashcartd (python) listening on {host}:{port}", file=sys.stderr, flush=True)
    await stop.wait()
    server.close()
    for t in list(conns):  # WS handlers run release_all + ws.close audit in their finally
        t.cancel()
    await asyncio.gather(*conns, return_exceptions=True)


def main() -> None:
    if not os.environ.get("CRASHCART_TOKEN"):
        print("crashcartd: CRASHCART_TOKEN is required", file=sys.stderr)
        sys.exit(2)
    asyncio.run(serve(os.environ))
