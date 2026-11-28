#!/usr/bin/env python3
"""Generate common/keymap/us.json — the shared US keymap used by every crashcartd implementation.

HID usage IDs: USB HID Usage Tables, Keyboard/Keypad page (0x07).
"""
import json, pathlib, string

MODS = {
    "ctrl": 0x01, "lctrl": 0x01, "control": 0x01,
    "shift": 0x02, "lshift": 0x02,
    "alt": 0x04, "lalt": 0x04, "option": 0x04,
    "meta": 0x08, "lmeta": 0x08, "win": 0x08, "super": 0x08, "cmd": 0x08, "gui": 0x08,
    "rctrl": 0x10, "rshift": 0x20, "ralt": 0x40, "altgr": 0x40, "rmeta": 0x80,
}

keys = {}
for i, c in enumerate(string.ascii_lowercase):
    keys[c] = 0x04 + i
for i, c in enumerate("1234567890"):
    keys[c] = 0x1E + i
named = {
    "enter": 0x28, "return": 0x28, "esc": 0x29, "escape": 0x29, "backspace": 0x2A,
    "tab": 0x2B, "space": 0x2C, "minus": 0x2D, "equal": 0x2E, "leftbrace": 0x2F,
    "rightbrace": 0x30, "backslash": 0x31, "semicolon": 0x33, "apostrophe": 0x34,
    "grave": 0x35, "comma": 0x36, "dot": 0x37, "period": 0x37, "slash": 0x38,
    "capslock": 0x39, "printscreen": 0x46, "sysrq": 0x46, "scrolllock": 0x47,
    "pause": 0x48, "insert": 0x49, "home": 0x4A, "pageup": 0x4B, "delete": 0x4C,
    "del": 0x4C, "end": 0x4D, "pagedown": 0x4E, "right": 0x4F, "left": 0x50,
    "down": 0x51, "up": 0x52, "numlock": 0x53, "menu": 0x65, "application": 0x65,
    "kp_divide": 0x54, "kp_multiply": 0x55, "kp_minus": 0x56, "kp_plus": 0x57,
    "kp_enter": 0x58, "kp_dot": 0x63,
}
keys.update(named)
for n in range(1, 13):
    keys[f"f{n}"] = 0x3A + n - 1
for n in range(1, 10):
    keys[f"kp_{n}"] = 0x59 + n - 1
keys["kp_0"] = 0x62

SHIFT = 0x02
chars = {}
for c in string.ascii_lowercase:
    chars[c] = [0, keys[c]]
    chars[c.upper()] = [SHIFT, keys[c]]
for c in "1234567890":
    chars[c] = [0, keys[c]]
for c, k in zip("!@#$%^&*()", "1234567890"):
    chars[c] = [SHIFT, keys[k]]
plain = {" ": "space", "\n": "enter", "\t": "tab", "-": "minus", "=": "equal",
         "[": "leftbrace", "]": "rightbrace", "\\": "backslash", ";": "semicolon",
         "'": "apostrophe", "`": "grave", ",": "comma", ".": "dot", "/": "slash"}
for c, k in plain.items():
    chars[c] = [0, keys[k]]
shifted = {"_": "minus", "+": "equal", "{": "leftbrace", "}": "rightbrace",
           "|": "backslash", ":": "semicolon", "\"": "apostrophe", "~": "grave",
           "<": "comma", ">": "dot", "?": "slash"}
for c, k in shifted.items():
    chars[c] = [SHIFT, keys[k]]

out = {"layout": "us", "modifiers": MODS, "keys": keys, "chars": chars}
p = pathlib.Path(__file__).with_name("us.json")
p.write_text(json.dumps(out, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
print(f"wrote {p}: {len(keys)} keys, {len(chars)} chars")
