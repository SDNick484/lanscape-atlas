"""App icons drawn in code.

The Home Screen icon is a PNG rendered here rather than a tracked image file: the repository
does not carry image files (scripts/check_leaks.py refuses them), and PNG is what phones
need for Add to Home Screen. The drawing is a small network graph: one hub, three nodes.
"""

from __future__ import annotations

import math
import struct
import zlib
from functools import cache

ICON_SIZES = (180, 192, 512)  # 180 is the iOS apple-touch-icon; 192 and 512 are the manifest's
BACKGROUND = (0x2B, 0x66, 0xD0)  # the light theme's --accent
FOREGROUND = (0xFF, 0xFF, 0xFF)

# Coordinates are fractions of the icon's side, so one drawing serves every size.
_HUB = (0.5, 0.5)
_NODES = tuple(
    (0.5 + 0.3 * math.cos(math.radians(a)), 0.5 + 0.3 * math.sin(math.radians(a)))
    for a in (-90, 30, 150)
)
_HUB_RADIUS = 0.14
_NODE_RADIUS = 0.07
_LINK_HALF_WIDTH = 0.03


def _chunk(kind: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(kind + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)


def _disc(buf: bytearray, n: int, cx: float, cy: float, r: float) -> None:
    for y in range(max(0, int(cy - r)), min(n, int(cy + r) + 2)):
        for x in range(max(0, int(cx - r)), min(n, int(cx + r) + 2)):
            if (x + 0.5 - cx) ** 2 + (y + 0.5 - cy) ** 2 <= r * r:
                buf[(y * n + x) * 3 : (y * n + x) * 3 + 3] = bytes(FOREGROUND)


def _link(buf: bytearray, n: int, a: tuple[float, float], b: tuple[float, float]) -> None:
    (ax, ay), (bx, by) = a, b
    half = _LINK_HALF_WIDTH * n
    dx, dy = bx - ax, by - ay
    length_sq = dx * dx + dy * dy
    for y in range(max(0, int(min(ay, by) - half)), min(n, int(max(ay, by) + half) + 2)):
        for x in range(max(0, int(min(ax, bx) - half)), min(n, int(max(ax, bx) + half) + 2)):
            px, py = x + 0.5, y + 0.5
            t = ((px - ax) * dx + (py - ay) * dy) / length_sq
            t = min(1.0, max(0.0, t))
            if (px - (ax + t * dx)) ** 2 + (py - (ay + t * dy)) ** 2 <= half * half:
                buf[(y * n + x) * 3 : (y * n + x) * 3 + 3] = bytes(FOREGROUND)


@cache
def png(size: int) -> bytes:
    """A square RGB PNG of ``size`` pixels. ``size`` must be one of ``ICON_SIZES``."""
    if size not in ICON_SIZES:
        raise ValueError(f"no icon of size {size}")
    n = size
    buf = bytearray(bytes(BACKGROUND) * (n * n))
    hub = (_HUB[0] * n, _HUB[1] * n)
    for node in _NODES:
        _link(buf, n, hub, (node[0] * n, node[1] * n))
    _disc(buf, n, hub[0], hub[1], _HUB_RADIUS * n)
    for node in _NODES:
        _disc(buf, n, node[0] * n, node[1] * n, _NODE_RADIUS * n)
    # Each scanline is prefixed with filter type 0 (none).
    rows = b"".join(b"\x00" + bytes(buf[y * n * 3 : (y + 1) * n * 3]) for y in range(n))
    header = struct.pack(">IIBBBBB", n, n, 8, 2, 0, 0, 0)  # 8-bit, RGB
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(rows, 9))
        + _chunk(b"IEND", b"")
    )
