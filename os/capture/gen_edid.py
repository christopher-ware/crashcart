#!/usr/bin/env python3
"""Generate a minimal EDID 1.3 (128 B) advertising 1920x1080@30 (preferred) and 1280x720@60.

The TC358743 HDMI->CSI-2 bridge on a 2-lane Pi CSI port can't reliably sustain 1080p60 UYVY,
so we steer the host to 1080p30. Output is hex for `v4l2-ctl --set-edid=file=...,format=hex`.
"""
import pathlib

def dtd(pclk_khz, ha, hb, hfp, hsw, va, vb, vfp, vsw, hmm=527, vmm=296):
    p = pclk_khz // 10
    return bytes([
        p & 0xFF, p >> 8,
        ha & 0xFF, hb & 0xFF, ((ha >> 8) << 4) | (hb >> 8),
        va & 0xFF, vb & 0xFF, ((va >> 8) << 4) | (vb >> 8),
        hfp & 0xFF, hsw & 0xFF, ((vfp & 0xF) << 4) | (vsw & 0xF),
        ((hfp >> 8) << 6) | ((hsw >> 8) << 4) | ((vfp >> 4) << 2) | (vsw >> 4),
        hmm & 0xFF, vmm & 0xFF, ((hmm >> 8) << 4) | (vmm >> 8),
        0, 0, 0x1E,  # no border; digital separate sync, +H +V
    ])

def descriptor(tag, text=b""):
    body = (text + b"\n").ljust(13, b" ")[:13] if text else bytes(13)
    return bytes([0, 0, 0, tag, 0]) + body

def range_limits():
    # vmin 24, vmax 75 Hz; hmin 15, hmax 80 kHz; max pclk 80 MHz (/10)
    return bytes([0, 0, 0, 0xFD, 0, 24, 75, 15, 80, 8, 0x00, 0x0A]) + b"      "

e = bytearray()
e += bytes([0, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0])
mfg = "CCK"  # PNP-style 3-letter code (unregistered, local use)
v = ((ord(mfg[0]) - 64) << 10) | ((ord(mfg[1]) - 64) << 5) | (ord(mfg[2]) - 64)
e += v.to_bytes(2, "big") + (0x0001).to_bytes(2, "little") + (1).to_bytes(4, "little")
e += bytes([1, 36])                 # week 1, year 1990+36 = 2026
e += bytes([1, 3])                  # EDID 1.3
e += bytes([0x80, 53, 30, 0x78, 0x0A])  # digital, 53x30 cm, gamma 2.2, RGB, preferred timing in DTD1
e += bytes([0xEE, 0x91, 0xA3, 0x54, 0x4C, 0x99, 0x26, 0x0F, 0x50, 0x54])  # sRGB-ish chromaticity
e += bytes([0x00, 0x00, 0x00])      # no established timings
e += bytes([0x01, 0x01] * 8)        # no standard timings
e += dtd(74250, 1920, 280, 88, 44, 1080, 45, 4, 5)   # 1080p30
e += dtd(74250, 1280, 370, 110, 40, 720, 30, 5, 5)   # 720p60
e += descriptor(0xFC, b"CrashCart")
e += range_limits()
e += bytes([0])                     # no extensions
e += bytes([(-sum(e)) & 0xFF])
assert len(e) == 128 and sum(e) % 256 == 0
out = pathlib.Path(__file__).with_name("crashcart-edid.hex")
out.write_text("\n".join(e[i:i + 16].hex() for i in range(0, 128, 16)) + "\n")
print(f"wrote {out}")
