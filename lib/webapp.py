#!/usr/bin/env python3
"""The dashboard as an installed app: its manifest and icons. A browser reads both without the
login cookie. launch_handler keeps one window: the link of a ping goes to the open one."""
import functools
import math
import struct
import zlib

import palette

ICONS = {"icon-192.png": 192, "icon-512.png": 512, "apple-touch-icon.png": 180}


def _hex(name):
    return dict(palette._flat(palette.read(palette.HERE)))["pal-" + name]


def _rgb(name):
    return tuple(bytes.fromhex(_hex(name)[1:]))


def manifest():
    bg = _hex("bg-dim")
    return {
        "id": "/", "name": "Clanker", "short_name": "Clanker",
        "start_url": "/", "scope": "/", "display": "standalone",
        "launch_handler": {"client_mode": ["focus-existing", "auto"]},
        "background_color": bg, "theme_color": bg,
        "icons": [{"src": f"/vendor/{n}", "sizes": f"{s}x{s}", "type": "image/png", "purpose": p}
                  for n, s in ICONS.items() if n.startswith("icon-") for p in ("any", "maskable")],
    }


@functools.lru_cache(maxsize=None)
def icon(name):
    """PNG bytes: a C in a square. It stays inside the circle that a phone may cut out."""
    n, bg, fg = ICONS[name], _rgb("bg-dim"), _rgb("orange")
    mid, radius, half = n / 2, n * 0.235, n * 0.055        # the C: a ring, open to the right
    rows = bytearray()
    for y in range(n):
        rows.append(0)
        dy = y + 0.5 - mid
        for x in range(n):
            dx = x + 0.5 - mid
            on = half + 0.5 - abs(math.hypot(dx, dy) - radius)
            if on > 0 and dx > 0:
                on = min(on, (abs(dy) - dx * 0.8) * 0.78 + 0.5)
            on = min(1.0, max(0.0, on))
            rows += bytes(round(b + (f - b) * on) for b, f in zip(bg, fg))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b""))
