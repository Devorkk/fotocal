"""Genera los iconos PNG de la pantalla de inicio (sin librerías externas).
Uso: python make_icons.py  -> static/icon-180.png, icon-192.png, icon-512.png"""
import os
import struct
import zlib

TOMATO = (255, 90, 54)
WHITE = (255, 255, 255)
SS = 3  # submuestreo para bordes suaves


def rrect(x, y, x0, y0, x1, y1, r):
    cx = min(max(x, x0 + r), x1 - r)
    cy = min(max(y, y0 + r), y1 - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r and x0 <= x <= x1 and y0 <= y <= y1


def circle(x, y, cx, cy, r):
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def color_at(x, y):
    # Cámara blanca sobre fondo tomate (el sistema redondea las esquinas del icono).
    lens_c = (0.5, 0.55)
    if circle(x, y, *lens_c, 0.085):
        return WHITE
    if circle(x, y, *lens_c, 0.145):
        return TOMATO
    if rrect(x, y, 0.21, 0.33, 0.79, 0.75, 0.075) or rrect(x, y, 0.38, 0.26, 0.62, 0.36, 0.035):
        return WHITE
    return TOMATO


def render(size):
    rows = []
    for py in range(size):
        row = bytearray([0])
        for px in range(size):
            acc = [0, 0, 0]
            for sy in range(SS):
                for sx in range(SS):
                    c = color_at((px + (sx + .5) / SS) / size, (py + (sy + .5) / SS) / size)
                    acc[0] += c[0]; acc[1] += c[1]; acc[2] += c[2]
            n = SS * SS
            row += bytes((acc[0] // n, acc[1] // n, acc[2] // n))
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


if __name__ == "__main__":
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    for s in (180, 192, 512):
        with open(os.path.join(out, f"icon-{s}.png"), "wb") as f:
            f.write(render(s))
        print("ok", s)
