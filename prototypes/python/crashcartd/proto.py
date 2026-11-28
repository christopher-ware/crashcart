"""Minimal HTTP/1.1 + RFC 6455 WebSocket server primitives on asyncio streams.

Only what crashcartd needs: Content-Length or chunked request bodies, keep-alive, JSON/bytes
responses, server-side WebSockets (text frames, fragmentation, ping/pong, close), and a tiny
HTTP/1.0 GET client for the upstream snapshot.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import struct
from urllib.parse import parse_qs, urlsplit

MAX_HEAD = 16 * 1024
MAX_BODY = 64 * 1024
MAX_WS_MSG = 64 * 1024
WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
REASONS = {
    101: "Switching Protocols", 200: "OK", 400: "Bad Request", 401: "Unauthorized",
    404: "Not Found", 405: "Method Not Allowed", 413: "Payload Too Large",
    431: "Request Header Fields Too Large", 500: "Internal Server Error",
    501: "Not Implemented", 502: "Bad Gateway", 503: "Service Unavailable",
}


class ProtocolError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Request:
    __slots__ = ("method", "path", "query", "headers", "body", "keep_alive")

    def __init__(self, method, path, query, headers, body, keep_alive):
        self.method, self.path, self.query = method, path, query
        self.headers, self.body, self.keep_alive = headers, body, keep_alive

    def query_param(self, name: str) -> str | None:
        vals = parse_qs(self.query).get(name)
        return vals[0] if vals else None


async def read_request(reader: asyncio.StreamReader) -> Request | None:
    """Read one request; None on clean EOF. Raises ProtocolError on malformed input."""
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError:
        return None
    except asyncio.LimitOverrunError:
        raise ProtocolError(431, "request head too large")
    lines = head[:-4].decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise ProtocolError(400, "bad request line")
    method, target, version = parts
    headers = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep:
            raise ProtocolError(400, "bad header")
        headers[name.strip().lower()] = value.strip()
    path, _, query = target.partition("?")
    conn = headers.get("connection", "").lower()
    keep_alive = ("close" not in conn) if version == "HTTP/1.1" else ("keep-alive" in conn)
    body = await _read_body(reader, headers)
    return Request(method, path, query, headers, body, keep_alive)


async def _read_body(reader, headers) -> bytes:
    if "chunked" in headers.get("transfer-encoding", "").lower():
        out = bytearray()
        while True:
            size = int((await reader.readuntil(b"\r\n")).split(b";")[0], 16)
            if len(out) + size > MAX_BODY:
                raise ProtocolError(413, "body too large")
            if size == 0:
                while (await reader.readuntil(b"\r\n")) != b"\r\n":  # trailers
                    pass
                return bytes(out)
            out += await reader.readexactly(size)
            await reader.readexactly(2)
    try:
        n = int(headers.get("content-length", "0"))
    except ValueError:
        raise ProtocolError(400, "bad content-length")
    if n < 0 or n > MAX_BODY:
        raise ProtocolError(413, "body too large")
    return await reader.readexactly(n) if n else b""


def response(status: int, body: bytes, ctype: str, keep_alive: bool) -> bytes:
    head = (f"HTTP/1.1 {status} {REASONS.get(status, 'Unknown')}\r\n"
            f"Content-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
            f"Connection: {'keep-alive' if keep_alive else 'close'}\r\n\r\n")
    return head.encode("latin-1") + body


# ------------------------------------------------------------------------------- WebSocket

def is_ws_upgrade(req: Request) -> bool:
    return (req.method == "GET" and req.headers.get("upgrade", "").lower() == "websocket"
            and "upgrade" in req.headers.get("connection", "").lower())


class WebSocket:
    """Server side of an upgraded connection. recv() returns str messages, or None once closed."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader, self.writer = reader, writer
        self.closed = False

    @staticmethod
    def handshake(req: Request) -> bytes:
        key = req.headers.get("sec-websocket-key", "")
        if req.headers.get("sec-websocket-version") != "13" or not key:
            raise ProtocolError(400, "bad websocket handshake")
        accept = base64.b64encode(hashlib.sha1(key.encode() + WS_GUID).digest()).decode()
        return ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode()

    async def recv(self) -> str | bytes | None:
        r = self.reader
        op_msg, buf = None, bytearray()
        try:
            while True:
                b0, b1 = await r.readexactly(2)
                fin, op, n = b0 & 0x80, b0 & 0x0F, b1 & 0x7F
                if b0 & 0x70 or not b1 & 0x80:  # RSV bits set, or client frame not masked
                    return await self._fail(1002)
                if n == 126:
                    n = struct.unpack("!H", await r.readexactly(2))[0]
                elif n == 127:
                    n = struct.unpack("!Q", await r.readexactly(8))[0]
                if n > MAX_WS_MSG:
                    return await self._fail(1009)
                mask = await r.readexactly(4)
                data = _unmask(await r.readexactly(n), mask) if n else b""
                if op & 0x8:  # control frame
                    if not fin or n > 125:
                        return await self._fail(1002)
                    if op == 0x8:
                        await self.close(1000)
                        return None
                    if op == 0x9:
                        self._send(0xA, data)
                    continue
                if op > 0x2 or (op == 0) == (op_msg is None):  # reserved op, or bad fragmentation
                    return await self._fail(1002)
                if op:
                    op_msg = op
                buf += data
                if len(buf) > MAX_WS_MSG:
                    return await self._fail(1009)
                if fin:
                    if op_msg == 0x2:
                        return bytes(buf)
                    try:
                        return buf.decode("utf-8")
                    except UnicodeDecodeError:
                        return await self._fail(1007)
        except (asyncio.IncompleteReadError, ConnectionError):
            self.closed = True
            return None

    def _send(self, op: int, payload: bytes) -> None:
        if self.closed:
            return
        n = len(payload)
        if n < 126:
            head = bytes((0x80 | op, n))
        elif n < 65536:
            head = struct.pack("!BBH", 0x80 | op, 126, n)
        else:
            head = struct.pack("!BBQ", 0x80 | op, 127, n)
        self.writer.write(head + payload)

    async def send_text(self, text: str) -> None:
        self._send(0x1, text.encode("utf-8"))
        try:
            await self.writer.drain()
        except ConnectionError:
            self.closed = True

    async def close(self, code: int = 1000) -> None:
        if not self.closed:
            self._send(0x8, struct.pack("!H", code))
            self.closed = True
            try:
                await self.writer.drain()
            except ConnectionError:
                pass

    async def _fail(self, code: int) -> None:
        await self.close(code)
        return None


def _unmask(data: bytes, mask: bytes) -> bytes:
    n = len(data)
    m = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")


# ------------------------------------------------------------------------------- client

async def http_get(url: str, timeout: float) -> bytes:
    """GET url with HTTP/1.0 (no chunking); return the body of a 200 response or raise."""
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("unsupported url")
    port = u.port or (443 if u.scheme == "https" else 80)
    target = (u.path or "/") + (f"?{u.query}" if u.query else "")
    async with asyncio.timeout(timeout):
        reader, writer = await asyncio.open_connection(u.hostname, port, ssl=u.scheme == "https")
        try:
            writer.write(f"GET {target} HTTP/1.0\r\nHost: {u.netloc}\r\nConnection: close\r\n\r\n".encode())
            raw = await reader.read()
        finally:
            writer.close()
    head, sep, body = raw.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].split(b" ")
    if not sep or len(status) < 2 or status[1] != b"200":
        raise ValueError("upstream status not 200")
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            n = int(value)
            if len(body) < n:
                raise ValueError("truncated upstream body")
            body = body[:n]
    return body
