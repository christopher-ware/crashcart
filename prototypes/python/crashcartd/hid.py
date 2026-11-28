"""HID report encoding, keymap, and report sinks (CONTRACT.md §1-3)."""
from __future__ import annotations

import json
import os
import struct

BUTTONS = {"left": 1, "right": 2, "middle": 4}
KBD_RELEASE = bytes(8)
REL_RELEASE = bytes(4)


class HidUnavailable(Exception):
    pass


class Keymap:
    def __init__(self, path: str):
        with open(path, encoding="utf-8") as f:
            km = json.load(f)
        self.modifiers: dict[str, int] = {k.lower(): v for k, v in km["modifiers"].items()}
        self.keys: dict[str, int] = {k.lower(): v for k, v in km["keys"].items()}
        # Pre-encode the press report for every typeable character.
        self.chars: dict[str, bytes] = {c: keyboard_report(m, (u,)) for c, (m, u) in km["chars"].items()}


def keyboard_report(mods: int, keys) -> bytes:
    k = list(keys)[:6]
    return bytes((mods, 0, *k, *(0,) * (6 - len(k))))


def abs_report(buttons: int, x: int, y: int, wheel: int = 0) -> bytes:
    return struct.pack("<BHHb", buttons, x, y, wheel)


def rel_report(buttons: int, dx: int, dy: int) -> bytes:
    return struct.pack("<Bbbb", buttons, dx, dy, 0)


def logical(v: float) -> int:
    """Normalized 0..1 -> 0..32767, round half away from zero (v is non-negative after clamping)."""
    return int(min(max(v, 0.0), 1.0) * 32767 + 0.5)


def chunks(dx: int, dy: int = 0):
    """Split a delta into steps of at most +-127 per axis until both remainders are 0."""
    while dx or dy:
        cx, cy = max(-127, min(127, dx)), max(-127, min(127, dy))
        yield cx, cy
        dx, dy = dx - cx, dy - cy


class Sink:
    """A HID gadget endpoint (or plain file). One os.write() per report, no buffering."""

    def __init__(self, path: str):
        self.path = path
        self.fd: int | None = None

    def ensure(self) -> None:
        if self.fd is None:
            try:
                self.fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            except OSError as e:
                raise HidUnavailable(f"{self.path}: {e.strerror}") from e

    def write(self, report: bytes) -> None:
        try:
            os.write(self.fd, report)
        except OSError as e:  # e.g. ESHUTDOWN when the host detaches; reopen next time
            os.close(self.fd)
            self.fd = None
            raise HidUnavailable(f"{self.path}: {e.strerror}") from e


class Hid:
    """The three sinks plus the shared device state (abs position, WS pressed keys)."""

    def __init__(self, kbd: str, rel: str, abs_: str):
        self.kbd, self.rel, self.abs = Sink(kbd), Sink(rel), Sink(abs_)
        self.x = self.y = 0
        self.mods = 0
        self.pressed: list[int] = []
        for s in (self.kbd, self.rel, self.abs):
            try:
                s.ensure()
            except HidUnavailable:
                pass  # retried lazily per request

    @staticmethod
    def ensure(*sinks: Sink) -> None:
        for s in sinks:
            s.ensure()

    def key_state_report(self) -> bytes:
        return keyboard_report(self.mods, self.pressed)

    def release_all(self) -> None:
        self.ensure(self.kbd, self.abs, self.rel)
        self.mods, self.pressed = 0, []
        self.kbd.write(KBD_RELEASE)
        self.abs.write(abs_report(0, self.x, self.y))
        self.rel.write(REL_RELEASE)
