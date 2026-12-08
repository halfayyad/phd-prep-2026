"""Create synthetic test inputs (no real handwriting needed).

Fills the template with a distorted font and degrades it like a phone photo,
and writes a free-form sample image.  Usage: python tools/make_demo.py OUTDIR
"""
import io
import os
import random
import sys

import cv2
import numpy as np
import pymupdf
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from hwlib import template as T  # noqa: E402

DPI = 200
Z = DPI / 72
_FACES = [pymupdf.Font("math"), pymupdf.Font("notos")]     # bundled with pymupdf-fonts
_cache = {}


def _font(ch, size):
    """A PIL font that can draw ``ch`` (None if no bundled font has it)."""
    for i, face in enumerate(_FACES):
        if face.has_glyph(ord(ch)):
            if (i, size) not in _cache:
                _cache[i, size] = ImageFont.truetype(io.BytesIO(face.buffer), size)
            return _cache[i, size]
    return None


def _save(path, img, params=()):
    """cv2.imwrite cannot open non-ASCII paths on Windows; write via Python."""
    ok, buf = cv2.imencode(os.path.splitext(path)[1], img, list(params))
    with open(path, "wb") as fh:
        fh.write(buf.tobytes())


def wobble(img, rng, amp=1.6):
    """Elastic distortion so strokes look less mechanical."""
    h, w = img.shape[:2]
    dx = cv2.GaussianBlur(rng.normal(0, 1, (h, w)).astype(np.float32), (0, 0), 9) * amp * 14
    dy = cv2.GaussianBlur(rng.normal(0, 1, (h, w)).astype(np.float32), (0, 0), 9) * amp * 14
    xs, ys = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    return cv2.remap(img, xs + dx, ys + dy, cv2.INTER_LINEAR, borderValue=255)


def photo(img, rng, rot90=0):
    """Perspective, uneven light and sensor noise."""
    h, w = img.shape[:2]
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    j = lambda a: rng.uniform(0.02, a)
    dst = np.float32([[w * j(.07), h * j(.06)], [w * (1 - j(.06)), h * j(.08)],
                      [w * (1 - j(.05)), h * (1 - j(.06))], [w * j(.08), h * (1 - j(.05))]])
    out = cv2.warpPerspective(img, cv2.getPerspectiveTransform(src, dst), (w, h),
                              borderValue=(120, 105, 90))
    grad = np.linspace(0.72, 1.0, w, dtype=np.float32)[None, :, None] * \
        np.linspace(1.0, 0.85, h, dtype=np.float32)[:, None, None]
    out = out.astype(np.float32) * grad + rng.normal(0, 3, out.shape)
    out = cv2.GaussianBlur(np.clip(out, 0, 255).astype(np.uint8), (0, 0), 0.8)
    return np.rot90(out, rot90).copy()


def filled_template(outdir, seed=1):
    rnd, rng = random.Random(seed), np.random.default_rng(seed)
    doc = pymupdf.open(stream=T.build_template_pdf(), filetype="pdf")
    paths = []
    for p, page in enumerate(doc):
        pix = page.get_pixmap(dpi=DPI, alpha=False)
        base = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        layer = Image.new("L", base.size, 255)
        draw = ImageDraw.Draw(layer)
        for k, ch in enumerate(T.page_chars(p)):
            x0, y0, x1, y1 = [v * Z for v in T.cell_rect(k)]
            font = _font(ch, int(rnd.uniform(60, 70)))
            by = y0 + T.CELL_H * Z * T.BASELINE_FRAC + rnd.uniform(-2, 2)
            cx = (x0 + x1) / 2 + rnd.uniform(-8, 8)
            if font is not None:
                draw.text((cx, by), ch, font=font, fill=0, anchor="ms")
        ink = wobble(np.array(layer), rng)
        ink = cv2.erode(ink, np.ones((2, 2), np.uint8))          # thicker pen
        img = np.array(base)[:, :, ::-1].copy()
        a = (255 - ink)[..., None] / 255.0
        img = (img * (1 - a) + np.array([110, 50, 30]) * a).astype(np.uint8)   # blue pen (BGR)
        path = os.path.join(outdir, f"template_photo_{p + 1}.jpg")
        _save(path, photo(img, rng, rot90=p % 2), [cv2.IMWRITE_JPEG_QUALITY, 88])
        paths.append(path)
    return paths


def freeform_sample(outdir, seed=2):
    rng = np.random.default_rng(seed)
    lines = ["the quick brown fox jumps", "over a lazy dog 0123456789",
             "E = mc² and ∫ f(x) dx ≤ ∑ aᵢ", "α + β → γ, ∀ x ∈ ℝ"]
    img = Image.new("L", (1700, 760), 255)
    draw = ImageDraw.Draw(img)
    for i, text in enumerate(lines):
        x = 80
        for ch in text:
            font = _font(ch, 72)
            if font is None:
                continue
            if ch != " ":
                draw.text((x, 160 + i * 165), ch, font=font, fill=30, anchor="ls")
            x += draw.textlength(ch, font=font) + 14
    out = wobble(np.array(img), rng, amp=1.0)
    path = os.path.join(outdir, "freeform_sample.png")
    _save(path, out)
    return path


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "demo"
    os.makedirs(out, exist_ok=True)
    print("\n".join(filled_template(out) + [freeform_sample(out)]))
