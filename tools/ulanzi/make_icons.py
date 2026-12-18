"""Draw the Ulanzi plugin's key images as 144x144 PNGs (claunch-h2fou).

Ulanzi Studio 3.1.9 left keys blank with SVG state images, so the plugin
ships PNGs. No imaging library is needed: each image is a rounded square
and one simple shape drawn into an RGBA buffer, written with zlib.
The plugin draws its text over the lower half of the key, so the shape sits
in the upper half.

    uv run --no-sync python tools/ulanzi/make_icons.py
"""
import struct
import zlib
from pathlib import Path

SIZE = 144
ASSETS = Path(__file__).resolve().parent / "com.ulanzi.claunch.ulanziPlugin" / "assets"
FG = (159, 180, 255, 255)


def hexrgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5)) + (255,)


def canvas(bg):
    px = [[(0, 0, 0, 0)] * SIZE for _ in range(SIZE)]
    r = 20
    for y in range(SIZE):
        for x in range(SIZE):
            cx = min(max(x, r), SIZE - 1 - r)
            cy = min(max(y, r), SIZE - 1 - r)
            if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
                px[y][x] = bg
    return px


def rect(px, x0, y0, x1, y1, c=FG):
    for y in range(y0, y1):
        for x in range(x0, x1):
            px[y][x] = c


def frame(px, x0, y0, x1, y1, t=5, c=FG):
    rect(px, x0, y0, x1, y0 + t, c)
    rect(px, x0, y1 - t, x1, y1, c)
    rect(px, x0, y0, x0 + t, y1, c)
    rect(px, x1 - t, y0, x1, y1, c)


def ring(px, cx, cy, r, t=6, c=FG):
    for y in range(SIZE):
        for x in range(SIZE):
            d = (x - cx) ** 2 + (y - cy) ** 2
            if (r - t) ** 2 <= d <= r * r:
                px[y][x] = c


def triangle(px, pts, c=FG):
    (ax, ay), (bx, by), (cx, cy) = pts

    def side(px_, py_, x1, y1, x2, y2):
        return (px_ - x2) * (y1 - y2) - (x1 - x2) * (py_ - y2)

    for y in range(SIZE):
        for x in range(SIZE):
            d1 = side(x, y, ax, ay, bx, by)
            d2 = side(x, y, bx, by, cx, cy)
            d3 = side(x, y, cx, cy, ax, ay)
            if not ((d1 < 0 or d2 < 0 or d3 < 0) and (d1 > 0 or d2 > 0 or d3 > 0)):
                px[y][x] = c


def png(px):
    raw = b"".join(b"\x00" + bytes(v for p in row for v in p) for row in px)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", SIZE, SIZE, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def draw(name, bg, shape):
    px = canvas(hexrgb(bg))
    shape(px)
    (ASSETS / f"{name}.png").write_bytes(png(px))


ICONS = {
    "category": ("#2b2f3a", lambda p: ring(p, 72, 72, 34, 10)),
    "status": ("#3a2b2b", lambda p: ring(p, 72, 42, 24)),
    "daemon": ("#2b3a2f", lambda p: [rect(p, 44, y, 100, y + 9) for y in (20, 36, 52)]),
    "browser": ("#2b333a", lambda p: (frame(p, 40, 18, 104, 66), rect(p, 40, 18, 104, 30))),
    "prev": ("#33303a", lambda p: triangle(p, [(52, 42), (90, 20), (90, 64)])),
    "next": ("#33303a", lambda p: triangle(p, [(92, 42), (54, 20), (54, 64)])),
    "pane": ("#3a372b", lambda p: (frame(p, 40, 18, 104, 66), rect(p, 80, 18, 85, 66))),
}

if __name__ == "__main__":
    for name, (bg, shape) in ICONS.items():
        draw(name, bg, shape)
        print(ASSETS / f"{name}.png")
