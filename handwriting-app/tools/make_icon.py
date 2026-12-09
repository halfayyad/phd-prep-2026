"""Draw the application icon (static/icon.ico and static/icon.png).

Only needed when the icon design changes: the generated files are committed.
Usage: python tools/make_icon.py
"""
import io
import math
import os

import pymupdf
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "..", "static")
N = 1024                                   # drawn large, then scaled down


def draw():
    # rounded ink-blue tile with a soft top-to-bottom gradient
    grad = Image.new("RGB", (1, N))
    top, bottom = (58, 96, 214), (30, 52, 142)
    for y in range(N):
        t = y / (N - 1)
        grad.putpixel((0, y), tuple(round(a + (b - a) * t) for a, b in zip(top, bottom)))
    tile = grad.resize((N, N))
    mask = Image.new("L", (N, N), 0)
    ImageDraw.Draw(mask).rounded_rectangle((24, 24, N - 24, N - 24), radius=210, fill=255)
    icon = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    icon.paste(tile, (0, 0), mask)

    # a white integral sign, leaning like handwriting
    font = ImageFont.truetype(io.BytesIO(pymupdf.Font("math").buffer), 760)
    glyph = Image.new("L", (N, N), 0)
    ImageDraw.Draw(glyph).text((N * 0.40, N * 0.47), "∫", font=font, fill=255, anchor="mm")
    glyph = glyph.filter(ImageFilter.MaxFilter(13))            # a thicker pen
    glyph = glyph.rotate(-8, resample=Image.BICUBIC, center=(N * 0.40, N * 0.47))

    # and a pen stroke: a wavy underline with a flourish
    stroke = Image.new("L", (N, N), 0)
    d = ImageDraw.Draw(stroke)
    for i in range(900):                                       # overlapping dots make a smooth line
        t = i / 899
        x = N * (0.50 + 0.36 * t)
        y = N * (0.66 - 0.05 * math.sin(t * math.pi * 2.6) - 0.10 * t)
        d.ellipse((x - 24, y - 24, x + 24, y + 24), fill=255)

    ink = ImageChops.lighter(glyph, stroke)
    ink = ImageChops.multiply(ink, mask)                       # keep inside the tile
    icon.paste(Image.new("RGBA", (N, N), (255, 255, 255, 255)), (0, 0), ink)
    return icon


if __name__ == "__main__":
    icon = draw()
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    icon.resize((256, 256), Image.LANCZOS).save(os.path.join(OUT, "icon.png"))
    icon.save(os.path.join(OUT, "icon.ico"), sizes=[(s, s) for s in sizes])
    print("wrote icon.ico and icon.png to", os.path.normpath(OUT))
