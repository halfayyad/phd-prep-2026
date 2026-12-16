"""Redraw a typeset PDF with the glyphs of a handwriting profile.

Each page is rendered twice: as-is, and with its text removed.  The
difference isolates the typeset ink, so every character's true ink box is
known.  A handwritten glyph is then drawn in place of each character, at the
size and position LaTeX chose, which keeps fractions, limits, superscripts
and matrices laid out correctly.
"""
import io
import math
import random
import re
import unicodedata
from collections import Counter

import cv2
import numpy as np
import pymupdf
from PIL import Image
from pymupdf import mupdf

from .charset import FIT_WIDTH, LIGATURES, STRETCHY

INKS = {
    "blue": (28, 46, 140), "black": (25, 25, 30),
    "pencil": (85, 85, 90), "red": (170, 30, 35), "green": (20, 105, 60),
}

# Computer Modern's extension font carries no Unicode mapping in PDFs made by
# pdfLaTeX; this is its encoding (big delimiters and operators).
_CMEX = {}
for _codes, _chars in [
    (range(0x00, 0x10), "()[]⌊⌋⌈⌉{}⟨⟩|‖/\\"),
    (range(0x10, 0x20), "()()[]⌊⌋⌈⌉{}⟨⟩/\\"),
    (range(0x20, 0x30), "()[]⌊⌋⌈⌉{}⟨⟩/\\/\\"),
    (range(0x44, 0x60), "⟨⟩⊔⊔∮∮⊙⊙⊕⊕⊗⊗∑∏∫∪∩⊎∧∨∑∏∫∪∩⊎∧∨"),
    (range(0x60, 0x74), "∐∐^^^~~~[]⌊⌋⌈⌉{}√√√√"),
]:
    _CMEX.update(zip(_codes, _chars))
# Pieces that TeX stacks to build delimiters taller than any ready-made one.
_PIECES = {0x30: "(t", 0x40: "(b", 0x42: "(x", 0x31: ")t", 0x41: ")b", 0x43: ")x",
           0x32: "[t", 0x34: "[b", 0x36: "[x", 0x33: "]t", 0x35: "]b", 0x37: "]x",
           0x38: "{t", 0x3A: "{b", 0x3C: "{m", 0x39: "}t", 0x3B: "}b", 0x3D: "}m",
           0x3E: "?x", 0x74: "√x", 0x75: "√b", 0x76: "√t",
           # the same pieces as MuPDF reports them when the font names its glyphs
           0xF8EB: "(t", 0xF8EC: "(x", 0xF8ED: "(b", 0xF8EE: "[t", 0xF8EF: "[x", 0xF8F0: "[b",
           0xF8F1: "{t", 0xF8F2: "{m", 0xF8F3: "{b", 0xF8F4: "?x", 0xF8F6: ")t", 0xF8F7: ")x",
           0xF8F8: ")b", 0xF8F9: "]t", 0xF8FA: "]x", 0xF8FB: "]b", 0xF8FC: "}t", 0xF8FD: "}m",
           0xF8FE: "}b", 0xF8E5: "√x"}
_MAPSTO_BAR = "\ue000"            # internal marker for the bar of ↦
_DRAWING_FONTS = ("LINE", "LCIRCLE", "LASY")
_BLACKBOARD = {"C": "ℂ", "H": "ℍ", "N": "ℕ", "P": "ℙ", "Q": "ℚ", "R": "ℝ", "Z": "ℤ"}
LETTER_GAP = 0.07                 # em between the letters of a handwritten word, before narrowing
WORD_INSET = 0.05                 # em a handwritten word keeps inside the typeset one, on each side
LEAST_NARROWING = 0.5             # a word narrowed more than this borrows a little room beside it

# Accents TeX sets as glyphs of their own over a letter (or, the cedilla, under it).
_ACCENTS = set("´`¨ˆ˜¯˘ˇ˙˚˝¸\u20d7")
_BARS = set("|∣‖∥")


def _pixmap(page, zoom):
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False, colorspace=pymupdf.csRGB)
    return np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3).copy()


def _textless_copy(doc, index):
    """A one-page document holding page ``index`` with all text removed."""
    tmp = pymupdf.open()
    tmp.insert_pdf(doc, from_page=index, to_page=index)
    page = tmp[0]
    page.add_redact_annot(page.rect, fill=False)
    page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                          graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
    return tmp


def _rules(page):
    """Thin straight rules (fraction bars, radical bars, table lines) as
    (x0, y0, x1, y1, thickness) in points."""
    out = []
    for d in page.get_drawings():
        colour = d.get("fill") or d.get("color")
        if colour is None or sum(colour) / len(colour) > 0.6:
            continue
        for item in d["items"]:
            if item[0] == "re":
                r = item[1]
                if d.get("fill") is None:
                    continue
                if r.height <= 2.0 and r.width >= 2.5:
                    out.append((r.x0, (r.y0 + r.y1) / 2, r.x1, (r.y0 + r.y1) / 2, r.height))
                elif r.width <= 2.0 and r.height >= 2.5:
                    out.append(((r.x0 + r.x1) / 2, r.y0, (r.x0 + r.x1) / 2, r.y1, r.width))
            elif item[0] == "l" and d.get("color") is not None and len(d["items"]) == 1:
                p, q = item[1], item[2]
                if (abs(p.x - q.x) < 0.5 or abs(p.y - q.y) < 0.5) and abs(p - q) >= 2.5:
                    out.append((p.x, p.y, q.x, q.y, d.get("width") or 0.4))
    return out


def _paper(shape, kind, zoom):
    h, w = shape
    page = np.full((h, w, 3), 255, np.uint8)
    if kind == "cream":
        page[:] = (253, 250, 240)
    elif kind in ("lined", "grid"):
        page[:] = (254, 253, 249)
        step, colour = 20.0 * zoom, (196, 212, 235)
        y = 60.0 * zoom
        while y < h:
            cv2.line(page, (0, int(y)), (w, int(y)), colour, max(1, int(zoom * 0.35)))
            y += step
        if kind == "grid":
            x = step
            while x < w:
                cv2.line(page, (int(x), 0), (int(x), h), colour, max(1, int(zoom * 0.35)))
                x += step
        else:
            cv2.line(page, (int(54 * zoom), 0), (int(54 * zoom), h), (236, 170, 170), max(1, int(zoom * 0.5)))
    return page


class _Canvas:
    """Accumulates ink coverage (0-255) for one page."""

    def __init__(self, h, w):
        self.ink = np.zeros((h, w), np.uint8)

    def stamp(self, mask, x, y):
        """Blend ``mask`` in with its top-left corner at (x, y)."""
        x, y = int(round(x)), int(round(y))
        h, w = mask.shape
        H, W = self.ink.shape
        x0, y0, x1, y1 = max(x, 0), max(y, 0), min(x + w, W), min(y + h, H)
        if x1 <= x0 or y1 <= y0:
            return
        sub = mask[y0 - y:y1 - y, x0 - x:x1 - x]
        np.maximum(self.ink[y0:y1, x0:x1], sub, out=self.ink[y0:y1, x0:x1])

    def glyph(self, mask, cx, top, w, h, angle=0.0, stroke=0.0, pen=0.0):
        """Draw ``mask`` scaled to w x h, horizontally centred on cx.

        ``stroke`` is the mask's stroke width as a fraction of its height.  A
        pen keeps its width however large the writing is, so strokes that
        scaling made much wider than ``pen`` pixels are thinned back.
        """
        w, h = max(1, int(round(w))), max(1, int(round(h)))
        src = stroke * mask.shape[0]                        # stroke width in mask pixels
        if stroke and pen:
            # Squeezed sideways, a letter keeps the weight of its upright
            # strokes, as it does when a hand writes it narrower.
            grow = int(round(min(src * h / mask.shape[0], 1.25 * pen) * mask.shape[1] / w - src))
            if grow > 0:
                mask = cv2.dilate(mask, np.ones((1, grow + 1), np.uint8))
                src_x = src + grow
            else:
                src_x = src
        interp = cv2.INTER_AREA if w < mask.shape[1] else cv2.INTER_LINEAR
        img = cv2.resize(mask, (w, h), interpolation=interp)
        if stroke and pen:
            kx = int(round(0.8 * (src_x * w / mask.shape[1] - 1.25 * pen)))
            ky = int(round(0.8 * (src * h / mask.shape[0] - 1.25 * pen)))
            if kx > 0 or ky > 0:
                img = cv2.erode(img, np.ones((max(ky, 0) + 1, max(kx, 0) + 1), np.uint8))
        if abs(angle) > 0.2:
            pad = int(max(w, h) * 0.12) + 2
            img = cv2.copyMakeBorder(img, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0)
            M = cv2.getRotationMatrix2D((img.shape[1] / 2, img.shape[0] / 2), angle, 1.0)
            img = cv2.warpAffine(img, M, (img.shape[1], img.shape[0]), flags=cv2.INTER_LINEAR)
            self.stamp(img, cx - w / 2 - pad, top - pad)
        else:
            self.stamp(img, cx - w / 2, top)

    def hand_line(self, p, q, thickness, rng, wobble):
        """A ruler-less straight line: slightly bowed and uneven."""
        p, q = np.array(p, float), np.array(q, float)
        length = float(np.hypot(*(q - p)))
        if length < 1:
            return
        n = max(2, int(length / max(6.0, 4 * thickness)))
        normal = np.array([-(q - p)[1], (q - p)[0]]) / length
        bow = rng.gauss(0, 0.012 * wobble) * length
        tilt = rng.gauss(0, 0.006 * wobble) * length
        pts = []
        for i in range(n + 1):
            t = i / n
            off = bow * 4 * t * (1 - t) + tilt * (t - 0.5) + rng.gauss(0, 0.12 * wobble) * thickness
            pts.append(p + (q - p) * t + normal * off)
        pts = np.round(np.array(pts) * 8).astype(np.int32)
        cv2.polylines(self.ink, [pts], False, 235, max(1, int(round(thickness))), cv2.LINE_AA, shift=3)


class _TextDevice(mupdf.FzDevice2):
    """Collects every glyph MuPDF paints, with the exact box of its outline."""

    def __init__(self):
        super().__init__()
        self.use_virtual_fill_text()
        self.use_virtual_stroke_text()
        self.glyphs = []

    def _collect(self, text, ctm):
        ctm = mupdf.FzMatrix(ctm)
        span = text.head
        while span:
            sp = mupdf.FzTextSpan(span)
            font, trm = sp.font(), sp.trm()
            name = mupdf.fz_font_name(font)
            kept = False
            for i in range(span.len):
                item = sp.items(i)
                if item.gid < 0:
                    # the further letters of a ligature (fi, ffl) carry no glyph
                    if kept and item.ucs >= 32:
                        self.glyphs[-1]["more"] += chr(item.ucs)
                    continue
                kept = False
                m = mupdf.fz_concat(mupdf.FzMatrix(trm.a, trm.b, trm.c, trm.d, item.x, item.y), ctm)
                r = mupdf.fz_bound_glyph(font, item.gid, m)
                if r.x1 - r.x0 < 0.3 or r.y1 - r.y0 < 0.3:
                    continue                                   # spaces
                size = math.hypot(m.a, m.b)
                self.glyphs.append({
                    "ucs": item.ucs, "cid": getattr(item, "cid", item.ucs), "font": name,
                    "ppem": size, "x": m.e, "y": m.f,
                    "adv": mupdf.fz_advance_glyph(font, item.gid, 0) * size,
                    "box": [r.x0, r.y0, r.x1, r.y1],
                    "upright": abs(m.b) < 0.02 * size and m.a > 0, "more": "",
                })
                kept = True
            span = span.next

    def fill_text(self, ctx, text, ctm, colorspace, color, alpha, color_params):
        self._collect(text, ctm)

    def stroke_text(self, ctx, text, stroke, ctm, colorspace, color, alpha, color_params):
        self._collect(text, ctm)


def _page_glyphs(page, zoom):
    """Every visible glyph on the page, in pixel coordinates at ``zoom``."""
    dev = _TextDevice()
    mupdf.fz_run_page(page.this, dev, mupdf.FzMatrix(zoom, 0, 0, zoom, 0, 0), mupdf.FzCookie())
    mupdf.fz_close_device(dev)
    return dev.glyphs


def _resolve(g):
    """The Unicode character a painted glyph depicts, or None if unknown."""
    font, ucs, cid = g["font"].upper(), g["ucs"], g["cid"]
    if any(tag in font for tag in _DRAWING_FONTS):
        return None                    # picture-mode lines and circles are fonts too
    if "CMEX" in font:
        return _CMEX.get(cid)
    if "CMSY" in font and cid == 0x36:
        return "̸"                                        # \not
    if "CMSY" in font and cid == 0x37:
        return _MAPSTO_BAR
    if ucs < 32 or ucs == 0xFFFD or 0xE000 <= ucs <= 0xF8FF:
        return None
    ch = chr(ucs)
    if "MSBM" in font and ch in _BLACKBOARD:
        return _BLACKBOARD[ch]
    return ch


def _built_delimiter(codes):
    """The delimiter a stack of extension-font pieces forms, e.g. '(' or '⌈'."""
    parts = [_PIECES[c] for c in codes]
    kinds = {p[0] for p in parts} - {"?"}
    if len(kinds) != 1:
        return None
    kind, roles = kinds.pop(), {p[1] for p in parts}
    if kind in "[]" and "t" not in roles:
        return "⌊" if kind == "[" else "⌋"
    if kind in "[]" and "b" not in roles:
        return "⌈" if kind == "[" else "⌉"
    return kind


# Accented letters without a sample are written as base letter + accent mark.
_MARKS = {"\u0301": "´", "\u0300": "`", "\u0302": "^", "\u0303": "~", "\u0308": "¨",
          "\u030c": "ˇ", "\u0304": "¯", "\u0307": "˙", "\u030b": "¨"}


def _union(a, b):
    return [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]


def _group(glyphs):
    """Turn painted glyphs into drawing jobs.

    TeX composes some symbols from several glyphs (tall delimiters from
    stacked pieces, ≠ from = and a slash, ↦ from a bar and an arrow); those
    are joined back into one job here.  A job's ``char`` is None for shapes
    that have to stay typeset.
    """
    jobs, i = [], 0
    while i < len(glyphs):
        g = glyphs[i]
        ch = _resolve(g)
        if ch and g["more"]:
            ch += g["more"]
        job = {"char": ch, "box": list(g["box"]), "ppem": g["ppem"], "x": g["x"], "y": g["y"],
               "adv": g["adv"], "fit": None, "font": g["font"], "upright": g["upright"]}
        i += 1
        if "CMEX" in g["font"].upper():
            # a stack of pieces shares an x origin and touches vertically
            codes, chars = [g["cid"]], {ch}
            while i < len(glyphs) and glyphs[i]["font"] == g["font"] \
                    and abs(glyphs[i]["x"] - g["x"]) < 0.05 * g["ppem"] \
                    and glyphs[i]["box"][1] <= job["box"][3] + 0.15 * g["ppem"] \
                    and glyphs[i]["box"][3] >= job["box"][1] - 0.15 * g["ppem"]:
                job["box"] = _union(job["box"], glyphs[i]["box"])
                codes.append(glyphs[i]["cid"])
                chars.add(_resolve(glyphs[i]))
                i += 1
            if len(codes) > 1:
                if all(c in _PIECES for c in codes):
                    job["char"] = _built_delimiter(codes)
                elif len(chars) != 1:
                    job["char"] = None
                job["fit"] = "box"
            elif ch in ("^", "~"):
                job["fit"] = "box"                             # \widehat, \widetilde
        elif ch in ("̸", _MAPSTO_BAR):
            job["char"], job["fit"] = ("/" if ch == "̸" else "|"), "box"
            if i < len(glyphs):
                nxt, other = glyphs[i], _resolve(glyphs[i])
                if ch == _MAPSTO_BAR:
                    joined = "↦" if other == "→" else None
                else:
                    joined = unicodedata.normalize("NFC", other + ch) if other else None
                if joined and len(joined) == 1:
                    job["partner"] = (joined, _union(g["box"], nxt["box"]), nxt["adv"])
        jobs.append(job)
    return jobs


def render_page(doc, index, profile, zoom, rng, mess, paper, frame=None):
    """Return (RGB page image, ink coverage, stats dict) for one page.

    ``frame`` is (height, width, top, left, sheet zoom) in pixels: the page is
    then laid on a sheet of that size, at that place, with the paper drawn
    across the whole sheet at the sheet's own scale (ruled lines as far apart
    as on real paper, however much the page was enlarged)."""
    page = doc[index]
    full = _pixmap(page, zoom)
    background = _pixmap(_textless_copy(doc, index)[0], zoom)
    if background.shape != full.shape:
        background = cv2.resize(background, (full.shape[1], full.shape[0]))
    full_grey = cv2.cvtColor(full, cv2.COLOR_RGB2GRAY)
    back_grey = cv2.cvtColor(background, cv2.COLOR_RGB2GRAY)
    text_ink = cv2.subtract(back_grey, full_grey)             # typeset ink coverage
    H, W = text_ink.shape
    canvas = _Canvas(H, W)
    counts = {"handwritten": 0, "kept": 0, "missing": {}}
    last = {}

    jobs = _group(_page_glyphs(page, zoom))
    typical = float(np.median([j["ppem"] for j in jobs])) if jobs else 10 * zoom
    pen = max(1.0, profile.stroke_em() * typical)              # pen width in pixels

    def keep_typeset(job):
        """No handwriting for this shape: keep the typeset one, in ink."""
        x0, y0 = max(int(job["box"][0]) - 1, 0), max(int(job["box"][1]) - 1, 0)
        x1, y1 = min(int(job["box"][2]) + 2, W), min(int(job["box"][3]) + 2, H)
        if x1 <= x0 or y1 <= y0:
            return
        canvas.stamp(cv2.convertScaleAbs(text_ink[y0:y1, x0:x1], alpha=1.15), x0, y0)
        if any(tag in job["font"].upper() for tag in _DRAWING_FONTS):
            return                                             # picture-mode lines and circles
        key = job["char"] or "other symbols"
        counts["kept"] += 1
        counts["missing"][key] = counts["missing"].get(key, 0) + 1

    usual = {}

    def pick(ch):
        var = profile.variants(ch)
        if not var:
            return None
        g = rng.choice([g for g in var if g["id"] != last.get(ch)] or var)
        last[ch] = g["id"]
        # One sample written larger or smaller than the others of its
        # character is brought to their usual size, so that it does not stand
        # out: by its height above the line (a tail taken further below it,
        # as in a long-stemmed p or y, is not made smaller for that), by its
        # whole height for marks below or across the line, or by its width
        # for flat marks such as a dash.
        if ch not in usual:
            ma = float(np.median([v["asc"] for v in var]))
            mh = float(np.median([v["asc"] + v["desc"] for v in var]))
            mw = float(np.median([v["w"] for v in var]))
            usual[ch] = (None if max(mh, mw) < 0.15 else ("w", mw) if mh < 0.6 * mw
                         else ("a", ma) if ma >= max(0.5 * mh, 0.15) else ("h", mh))
        if usual[ch] is None:
            return g                                        # dots and commas: small anyway
        by, size = usual[ch]
        now = g["asc"] if by == "a" else g["asc"] + g["desc"] if by == "h" else g["w"]
        k = min(max(size / max(now, 1e-6), 0.75), 1.33)
        # ... and a character as a whole to about the height of the others of
        # its kind: capitals, digits, small letters (see profile.SIZE_KINDS).
        if unicodedata.normalize("NFKC", ch) == g["char"]:
            k *= profile.kind_scale(g["char"])
        if abs(k - 1) < 0.02:
            return g
        return dict(g, asc=g["asc"] * k, desc=g["desc"] * k, w=g["w"] * k, stroke=g["stroke"] * k)

    def draw(g, cx, top, gw, gh, jitter=1.0, mirror=False):
        s = 1 + rng.gauss(0, 0.035 * mess * jitter)
        em = min(gh / max(g["asc"] + g["desc"], 1e-6), 1.5 * typical)
        mask = profile.mask(g["id"])
        canvas.glyph(np.ascontiguousarray(mask[:, ::-1]) if mirror else mask,
                     cx + rng.gauss(0, 0.018 * mess * jitter) * em,
                     top + (1 - s) * gh / 2 + rng.gauss(0, 0.022 * mess * jitter) * em,
                     gw * s, gh * s, angle=rng.gauss(0, 1.8 * mess * jitter),
                     stroke=g["stroke"] / max(g["asc"] + g["desc"], 1e-6), pen=pen)
        counts["handwritten"] += 1

    def write(job):
        ch = job["char"]
        x0, y0, x1, y1 = job["box"]
        iw, ih, ppem = x1 - x0, y1 - y0, job["ppem"]
        cx = (x0 + x1) / 2
        seen = text_ink[max(int(y0), 0):int(y1) + 1, max(int(x0), 0):int(x1) + 1]
        if seen.size == 0 or seen.max() < 40:
            return None                # hidden, or lighter than its background
        if ch is None or not job["upright"]:
            return keep_typeset(job)
        pieces = LIGATURES.get(ch, ch)
        chosen = [pick(c) for c in pieces]
        if None in chosen:
            # é -> e + ´ when the accented letter itself was never written
            nfd = unicodedata.normalize("NFD", ch)
            base = pick(nfd[0]) if len(nfd) == 2 and nfd[1] in _MARKS else None
            mark = pick(_MARKS[nfd[1]]) if base else None
            if not (base and mark):
                return keep_typeset(job)
            job["marks"] = [(mark, None, _MARKS[nfd[1]])]
            return [base]              # written as part of its word, the mark over it

        if len(pieces) == 1:
            g = chosen[0]
            gw, gh = g["w"] * ppem, (g["asc"] + g["desc"]) * ppem
            big = "CMEX" in job["font"].upper()
            if job["fit"] == "box" or (ch in STRETCHY and (ih > 1.3 * gh or big or ch in _BARS)):
                # bars, tall delimiters and big operators fill the typeset box
                most = max(1.5 * iw, 0.15 * ppem) if ch in _BARS else 1.5 * iw
                w = min(gw * (ih / gh) ** 0.5, most) if ih > iw else iw
                return draw(g, cx, y0, max(w, 2.0), max(ih, 2.0), jitter=0.4)
            if ch in FIT_WIDTH:
                gh *= min(1.0, max(0.6, iw / gw))
                return draw(g, cx, (y0 + y1) / 2 - gh / 2, iw, gh, jitter=0.5)

        return chosen                  # an ordinary character: written as part of its word

    boxes = np.array([j["box"] for j in jobs], np.float32).reshape(-1, 4)

    def room_beside(word, x0, y0, x1, y1, ppem):
        """The free space left and right of a word's ink, up to 1.5 em."""
        overlap = np.minimum(y1, boxes[:, 3]) - np.maximum(y0, boxes[:, 1])
        near = overlap > 0.25 * np.minimum(y1 - y0, boxes[:, 3] - boxes[:, 1])
        near[[i for i, _, _ in word]] = False
        far = 1.5 * ppem
        left = near & (boxes[:, 0] < x0) & (boxes[:, 2] <= x0 + 0.05 * ppem)
        right = near & (boxes[:, 2] > x1) & (boxes[:, 0] >= x1 - 0.05 * ppem)
        gl = float((x0 - boxes[left, 2]).min()) if left.any() else far
        gr = float((boxes[right, 0] - x1).min()) if right.any() else far
        return min(max(gl, 0.0), far), min(max(gr, 0.0), far)

    def write_mark(mark, acc, want, base, bx0, bx1, btop, bbot):
        """Draw the accent ``want`` with the sample ``mark`` over (or under)
        the letter typeset as job ``base`` and written across bx0..bx1,
        btop..bbot.  ``acc`` is the typeset accent, or None when letter and
        accent were one glyph."""
        ppem = base["ppem"]
        mirror = want == "`" and mark["char"] != "`"          # an apostrophe, turned into a grave accent
        nw, nh = mark["w"] * ppem, (mark["asc"] + mark["desc"]) * ppem
        x0, y0, x1, y1 = base["box"]
        if acc is None:
            mw = min(nw, 0.6 * (bx1 - bx0))
            mh = min(mw * nh / max(nw, 1e-6), 0.3 * ppem)
            draw(mark, (bx0 + bx1) / 2 + 0.05 * ppem, min(btop - 0.06 * ppem, y0 + mh) - mh, mw, mh,
                 mirror=mirror)
            return
        ax0, ay0, ax1, ay1 = acc["box"]
        mw = min(nw, max(1.25 * (ax1 - ax0), 0.15 * ppem))
        mh = min(mw * nh / max(nw, 1e-6), max(1.3 * (ay1 - ay0), 0.12 * ppem), 0.3 * ppem)
        # it keeps its place over the letter: a little to the right on a slanted one
        cx = (bx0 + bx1) / 2 + (ax0 + ax1) / 2 - (x0 + x1) / 2
        if ay1 <= y0 + 0.25 * (y1 - y0):
            gap = min(max(y0 - ay1, 0.04 * ppem), 0.15 * ppem)
            top = min(btop - gap, ay1) - mh
        else:
            top = max(bbot - 0.03 * ppem, ay0)                 # a cedilla hangs from the letter
        draw(mark, cx, top, mw, mh, jitter=0.5, mirror=mirror)

    def plan_word(word):
        """Where a word goes: the space it may take, and how much its letters,
        at their own width, have to be narrowed to fit there.  Handwriting is
        wider than type: narrowing whole words keeps the spaces between them
        as wide as LaTeX made them."""
        ppem = word[0][1]["ppem"]
        x0 = min(j["box"][0] for _, j, _ in word)
        x1 = max(j["box"][2] for _, j, _ in word)
        y0 = min(j["box"][1] for _, j, _ in word)
        y1 = max(j["box"][3] for _, j, _ in word)
        gl, gr = room_beside(word, x0, y0, x1, y1, ppem)
        # Handwriting needs wider spaces between words than type does: next to
        # another word the handwritten one stays a little inside the typeset
        # one; at the end of a line it may lean out a little.
        inset = min(WORD_INSET * ppem, 0.08 * (x1 - x0))
        left = x0 + inset if gl < ppem else x0 - 0.05 * ppem
        right = x1 - inset if gr < ppem else x1 + 0.05 * ppem
        units = []
        for _, j, chosen in word:
            share = j["adv"] / len(chosen)
            for g in chosen:
                # one very wide letter should not narrow the whole word
                units.append((j, g, len(chosen), min(g["w"] * j["ppem"], 1.6 * share + 0.1 * j["ppem"])))
        gap = LETTER_GAP * ppem
        natural = sum(u[3] for u in units) + gap * (len(units) - 1)
        need = LEAST_NARROWING * natural - (right - left)
        if need > 0:
            # A lone narrow letter, such as an I: take up to a quarter of
            # the free space on either side.
            el = min(need / 2, gl / 4)
            er = min(need - el, gr / 4)
            el = min(need - er, gl / 4)
            left, right = left - el, right + er
        return {"units": units, "left": left, "right": right, "natural": natural, "gap": gap,
                "f": min(1.0, (right - left) / max(natural, 1e-6))}

    def write_word(plan, f):
        """Write the letters of a word one after the other, the way a hand
        does, narrowed by ``f``.  Only the width gives: every letter keeps its
        height, so that all words are written at one size."""
        x = (plan["left"] + plan["right"]) / 2 - plan["natural"] * f / 2
        drawn = {}
        for j, g, pieces, w in plan["units"]:
            gw = w * f
            nh = (g["asc"] + g["desc"]) * j["ppem"]
            jy0, jy1 = j["box"][1], j["box"][3]
            if pieces == 1 and j["char"] in STRETCHY:
                # a bracket reaches round what it holds: as tall as the typeset one, or a little more
                gh = min(max(nh, jy1 - jy0), 1.15 * (jy1 - jy0))
                top = (jy0 + jy1) / 2 - gh / 2
            else:
                gh, top = nh, j["y"] - g["asc"] * j["ppem"]
                # hyphens, dots and other raised or lowered marks: follow the typeset position
                if pieces == 1 and (j["char"] == "-" or abs((top + gh / 2) - (jy0 + jy1) / 2) > 0.3 * j["ppem"]):
                    top = (jy0 + jy1) / 2 - gh / 2
            draw(g, x + gw / 2, top, gw, gh)
            b = drawn.setdefault(id(j), [j, x, x + gw, top, top + gh])
            b[1:] = [min(b[1], x), max(b[2], x + gw), min(b[3], top), max(b[4], top + gh)]
            x += gw + plan["gap"] * f
        for j, bx0, bx1, btop, bbot in drawn.values():
            for mark, acc, want in j.get("marks", ()):
                write_mark(mark, acc, want, j, bx0, bx1, btop, bbot)

    def joins(prev, job):
        """Whether ``job`` continues the word that ``prev`` ends: the same line
        and size, and no space between them."""
        ppem = prev["ppem"]
        return (abs(job["ppem"] - ppem) < 0.03 * ppem and abs(job["y"] - prev["y"]) < 0.05 * ppem
                and job["x"] - (prev["x"] + prev["adv"]) < 0.12 * ppem
                and -0.3 * ppem < job["box"][0] - prev["box"][2] < 0.3 * ppem)

    def accent_on(acc, base):
        """Whether ``acc`` is an accent TeX set over (or under) ``base``."""
        if acc["char"] not in _ACCENTS or not base["char"] or base.get("partner"):
            return False
        ppem = base["ppem"]
        x0, y0, x1, y1 = base["box"]
        middle, q = (acc["box"][0] + acc["box"][2]) / 2, 0.25 * (y1 - y0)
        return (abs(acc["ppem"] - ppem) < 0.03 * ppem and x0 - 0.1 * ppem <= middle <= x1 + 0.1 * ppem
                and (acc["box"][3] <= y0 + q or acc["box"][1] >= y1 - q))

    # TeX sets most accents just before their letter; take the letter first,
    # so that the word goes on through it and the accent can follow it.
    order = list(range(len(jobs)))
    k = 0
    while k + 1 < len(order):
        if accent_on(jobs[order[k]], jobs[order[k + 1]]):
            order[k], order[k + 1] = order[k + 1], order[k]
            k += 1
        k += 1

    words, word, skip, prev = [], [], None, None
    for i in order:
        job, before, prev = jobs[i], prev, i
        if i == skip:
            continue
        if before is not None and accent_on(job, jobs[before]):
            if word and word[-1][0] == before:
                mark = pick(job["char"])
                if mark:
                    word[-1][1].setdefault("marks", []).append((mark, job, job["char"]))
                else:
                    keep_typeset(job)
                continue
            # its letter was not written by hand: the accent goes on its own
            chosen = write(job)
            if chosen is not None:
                words.append([(i, job, chosen)])
            continue
        partner = job.get("partner")
        if partner and profile.variants(partner[0]):
            # ≠, ↦ and friends exist as single handwritten symbols
            job = dict(job, char=partner[0], box=partner[1], adv=partner[2], fit=None)
            skip = i + 1
        chosen = write(job)
        if word and (chosen is None or not joins(word[-1][1], job)):
            words.append(word)
            word = []
        if chosen is not None:
            word.append((i, job, chosen))
    if word:
        words.append(word)

    # Every word on the page is narrowed at least as much as a typical one, so
    # that letters are as wide in one word as in the next; only words with
    # less room than that are narrowed further.
    plans = [plan_word(w) for w in words]
    fs = [p["f"] for p in plans if len(p["units"]) > 1]
    common = float(np.median(fs)) if fs else 1.0
    for p in plans:
        write_word(p, min(p["f"], common))

    # Rules are redrawn freehand; everything else that is not text
    # (figures, images, shading) is kept as it was.
    for x0, y0, x1, y1, thick in _rules(page):
        t = max(thick * zoom, 1.0)
        pad = int(np.ceil(t / 2 + 1))
        a = (int(min(x0, x1) * zoom) - pad, int(min(y0, y1) * zoom) - pad)
        b = (int(max(x0, x1) * zoom) + pad, int(max(y0, y1) * zoom) + pad)
        cv2.rectangle(background, a, b, (255, 255, 255), -1)
        canvas.hand_line((x0 * zoom, y0 * zoom), (x1 * zoom, y1 * zoom),
                         min(max(pen * 0.9, t), pen * 2.5), rng, mess)

    # Text lighter than what is behind it (white on a dark box) cannot be
    # written with a pen, so it stays as typeset.
    light = cv2.subtract(full_grey, back_grey) > 40
    if frame is None:
        out = np.minimum(_paper((H, W), paper, zoom), background)
        out[light] = full[light]
        return out, canvas.ink, counts
    FH, FW, top, left, sheet_zoom = frame
    out = _paper((FH, FW), paper, sheet_zoom)
    ink = np.zeros((FH, FW), np.uint8)
    h, w = min(H, FH - top), min(W, FW - left)
    area = out[top:top + h, left:left + w]
    np.minimum(area, background[:h, :w], out=area)
    area[light[:h, :w]] = full[:h, :w][light[:h, :w]]
    ink[top:top + h, left:left + w] = canvas.ink[:h, :w]
    return out, ink, counts


def _apply_ink(image, ink, colour, rng_np):
    """Composite ink coverage onto the page with slight pen-pressure variation."""
    a = ink.astype(np.float32) / 255.0
    if a.any():
        h, w = a.shape
        noise = rng_np.normal(0, 1, (h // 24 + 2, w // 24 + 2)).astype(np.float32)
        noise = cv2.resize(noise, (w, h), interpolation=cv2.INTER_CUBIC)
        a = np.clip(a * (0.9 + 0.07 * noise), 0, 1)
    a = a[..., None]
    out = image.astype(np.float32) * (1 - a) + np.array(colour, np.float32) * a
    return np.clip(out, 0, 255).astype(np.uint8)


SHEETS = {"letter": (612.0, 792.0), "a4": (595.28, 841.89)}
PAGE_SIZES = ("auto", "letter", "a4", "same")
LEAST_ENLARGEMENT = 1.19          # "auto" enlarges a page only if it gets at least this much bigger (1.2,
                                  # less rounding: the smallest step the size helper on the page offers)
SHAPE_TOLERANCE = 0.02            # ...and only a page of a sheet's shape: not slides or half-letter pages


def _sheet(width, height, page_size):
    """Where a page of this size goes: (sheet width, sheet height, scale).

    "same" keeps every page as it is, "letter" and "a4" fit every page to
    that sheet, and "auto" enlarges pages much smaller than a sheet and of
    its shape, which is how LaTeX is made to write large: on a small page."""
    if page_size not in SHEETS and page_size != "auto":
        return width, height, 1.0
    landscape = width > height

    def fit(name):
        sw, sh = SHEETS[name]
        if landscape:
            sw, sh = sh, sw
        return sw, sh, min(sw / width, sh / height)
    if page_size in SHEETS:
        return fit(page_size)
    # the sheet whose shape is nearer the page's
    ratio = max(width, height) / max(min(width, height), 1e-6)
    name = min(SHEETS, key=lambda n: abs(ratio - max(SHEETS[n]) / min(SHEETS[n])))
    shape = max(SHEETS[name]) / min(SHEETS[name])
    sw, sh, k = fit(name)
    if k >= LEAST_ENLARGEMENT and abs(ratio - shape) <= SHAPE_TOLERANCE * shape:
        return sw, sh, k
    return width, height, 1.0


def body_size(doc, pages=6):
    """The size, in points, of most of the text in the first pages: the size
    the document is set in (10.95 for an 11pt LaTeX document)."""
    sizes = {}
    for page in list(doc)[:pages]:
        try:
            blocks = page.get_text("dict")["blocks"]
        except Exception:
            continue
        for b in blocks:
            for line in b.get("lines", ()):
                for span in line["spans"]:
                    n = len(span["text"].strip())
                    if n:
                        key = round(span["size"], 1)
                        sizes[key] = sizes.get(key, 0) + n
    return max(sizes, key=sizes.get) if sizes else None


def _rows(page):
    """The page's words, and its lines grouped into rows side by side:
    [top, bottom, the keys of their lines], from the top down."""
    if page.rotation:
        return [], []
    # TEXTFLAGS_WORDS holds TEXT_CLIP (TEXT_MEDIABOX_CLIP before PyMuPDF 1.26): text the
    # PDF clips is left out; the infinite rectangle keeps the words outside the page.
    words = page.get_text("words", clip=pymupdf.INFINITE_RECT(), flags=pymupdf.TEXTFLAGS_WORDS)
    lines = {}                                      # (block, line) -> its top and bottom
    for w in words:
        top, bottom = lines.get((w[5], w[6]), (w[1], w[3]))
        lines[(w[5], w[6])] = (min(top, w[1]), max(bottom, w[3]))
    rows = []
    for key, (top, bottom) in sorted(lines.items(), key=lambda kv: kv[1][0]):
        if rows and top < rows[-1][1]:
            rows[-1][1] = max(rows[-1][1], bottom)
            rows[-1][2].add(key)
        else:
            rows.append([top, bottom, {key}])
    return words, rows


def _row_text(words, keys):
    return " ".join(w[4] for w in sorted((w for w in words if (w[5], w[6]) in keys), key=lambda w: (w[1], w[0])))


def _unnumbered(text):
    """A row's text without its numbers: a running head or foot, whose page number changes."""
    return " ".join(re.sub(r"\d+", "", text).split()).lower()


_PAGE_WORDS = {"page", "p.", "of", "-", "\u2013", "\u2014", "|", "/"}


def _page_number(text):
    """Whether a row is only a page number: 2, ii, Page 2, Page 2 of 7, - 2 -."""
    tokens = text.lower().split()
    numbers = [t for t in tokens if re.fullmatch(r"\d+|[ivxlc]{1,6}", t)]
    return 0 < len(tokens) <= 5 and bool(numbers) and all(t in numbers or t in _PAGE_WORDS for t in tokens)


def _edge_blocks(rows, top):
    """Where a header (``top``) or a footer could be: the highest (or lowest)
    one, two and three rows of the page, each as (the keys of its lines, see
    _rows; its row nearest the text).  The rest of the page is always left:
    a page of one row has none."""
    order = rows if top else rows[::-1]
    blocks, keys = [], set()
    for row in order[:min(3, len(order) - 1)]:
        keys = keys | row[2]
        blocks.append((frozenset(keys), row))
    return blocks


def _running(pages):
    """How many pages begin, and how many end, with each text of one, two or
    three lines (its numbers left out): headers and footers are the same on
    page after page.  ``pages``: (words, rows) of each page (see _rows)."""
    heads, feet = Counter(), Counter()
    for words, rows in pages:
        for top, seen in ((True, heads), (False, feet)):
            for keys, _ in _edge_blocks(rows, top):
                seen[_unnumbered(_row_text(words, keys))] += 1
    return heads, feet


def _off_page(page, words, rows, running):
    """Where words run past the edge of the page, as counts: (in the text,
    past a side; in the text, past the top or bottom; in a header or footer
    line, such as the page number).  They are cut off on the sheet too.  In
    LaTeX a line too wide for the page (often a long equation, written larger
    than it was planned for) sticks out into the margin and, when the margin
    is narrow, beyond it; a heading or a figure too tall for a small page
    runs past its bottom; and a header or footer too long for a small page,
    or a page number put farther below the text than a small page's margin
    is (LaTeX's own footskip), lies past its edge.  Text the PDF itself clips
    away (the part of a picture trimmed off with \\includegraphics[clip]) is
    not counted: it is not shown anyway.

    A header or a footer is the highest or lowest lines on the page (up to
    three) that are either only a page number, or the same (but for their
    numbers) as on another page (``running``, see _running) and begin on the
    page: a page's last line of text, or a display ending it, is neither,
    nor is text that runs off the page below the page number."""
    if page.rotation:
        return 0, 0, 0
    r = page.rect
    furniture = set()
    for top, seen in zip((True, False), running):
        for keys, inner in reversed(_edge_blocks(rows, top)):   # the most lines that are one
            text = _row_text(words, keys)
            begins = inner[1] > r.y0 if top else inner[0] < r.y1
            if _page_number(text) or (begins and seen[_unnumbered(text)] > 1):
                furniture |= keys
                break
    side = end = edge = 0
    for w in words:
        across = w[2] > r.x1 + 1 or w[0] < r.x0 - 1
        down = w[3] > r.y1 + 1 or w[1] < r.y0 - 1
        if (across or down) and (w[5], w[6]) in furniture:
            edge += 1
        else:
            side += across
            end += down and not across
    return side, end, edge


def _crowded(page, words):
    """Whether words are written over each other, or a rule runs through them,
    near the top or the bottom of the page: a header or a footer too long for
    the page.  fancyhdr sets the parts of one that do not fit side by side over
    each other, and a part that takes two lines pushes the header, with the
    rule under it, onto the text.  Only words of two letters or more count
    (not the marks and limits of formulas), and not a word drawn twice over
    itself (bold made so); and a page number written over the text (a page
    holding more than fits, such as a chapter's first page on a small page)."""
    if page.rotation:
        return False
    r = page.rect
    near = (r.y0 + 0.25 * r.height, r.y1 - 0.25 * r.height)       # the top and the bottom quarter

    def edgeward(top, bottom):
        return bottom < near[0] or top > near[1]
    boxes = sorted((w for w in words if sum(c.isalpha() for c in w[4]) >= 2 and w[2] > w[0] and w[3] > w[1]
                    and edgeward(w[1], w[3])), key=lambda w: w[0])
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            if b[0] >= a[2]:
                break
            across = min(a[2], b[2]) - b[0]
            down = min(a[3], b[3]) - max(a[1], b[1])
            if across <= 0 or down <= 0:
                continue
            small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
            both = across * down
            if both >= 0.25 * small and not (a[4] == b[4] and both >= 0.8 * small):
                return True
    for n in words:
        if not (re.fullmatch(r"\d+|[ivxlc]{2,6}", n[4]) and edgeward(n[1], n[3])):
            continue                                # only a page number
        size = max((n[2] - n[0]) * (n[3] - n[1]), 1e-6)
        for w in words:
            if w is n or not any(c.isalnum() for c in w[4]):
                continue
            across = min(n[2], w[2]) - max(n[0], w[0])
            down = min(n[3], w[3]) - max(n[1], w[1])
            if across > 0 and down > 0 and across * down >= 0.4 * size:
                return True
    try:
        drawings = page.get_drawings()
    except Exception:                               # noqa: BLE001 - only this check is skipped
        return False
    for d in drawings:
        for item in d.get("items", ()):
            if item[0] == "l":
                (x0, x1), (y0, y1) = sorted((item[1].x, item[2].x)), sorted((item[1].y, item[2].y))
            elif item[0] == "re":
                x0, y0, x1, y1 = item[1].x0, item[1].y0, item[1].x1, item[1].y1
            else:
                continue
            if y1 - y0 > 2 or x1 - x0 < 0.3 * r.width or not edgeward(y0, y1):
                continue                            # only long, thin, level rules
            y = (y0 + y1) / 2
            through = [w for w in boxes if w[0] < x1 and w[2] > x0
                       and w[1] + 0.3 * (w[3] - w[1]) < y < w[3] - 0.3 * (w[3] - w[1])]
            if len(through) >= 2:
                return True
    return False


def convert_pdf(pdf_bytes, profile, ink="blue", paper="white", messiness=1.0,
                dpi=200, seed=None, max_pages=None, progress=None, page_size="auto"):
    """Convert a PDF. Returns (pdf bytes, report dict)."""
    src = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    if src.needs_pass:
        raise ValueError("The PDF is password protected.")
    if not profile.glyphs:
        raise ValueError("The handwriting profile has no glyphs yet.")
    colour = INKS.get(ink, INKS["blue"])
    zoom = dpi / 72.0
    rng = random.Random(seed)
    rng_np = np.random.default_rng(seed)
    out = pymupdf.open()
    report = {"pages": 0, "handwritten": 0, "kept": 0, "missing": {}, "enlarged": 0, "shrunk": 0,
              "scale": 1.0, "other_scale": 0, "off_page": [], "off_page_side": [],
              "off_page_end": [], "off_page_furniture": [], "off_page_more": 0,
              "crowded": [], "crowded_more": 0}
    scales = {}                                     # scale -> pages written at it
    total = len(src) if max_pages is None else min(len(src), max_pages)
    texts = [_rows(src[i]) for i in range(total)]
    running = _running(texts)
    for i in range(total):
        rect = src[i].rect
        sw, sh, scale = _sheet(rect.width, rect.height, page_size)
        frame = None
        if (sw, sh) != (rect.width, rect.height):
            FH, FW = int(round(sh * zoom)), int(round(sw * zoom))
            frame = (FH, FW, max(0, int(round((FH - rect.height * scale * zoom) / 2))),
                     max(0, int(round((FW - rect.width * scale * zoom) / 2))), zoom)
        image, ink_layer, counts = render_page(src, i, profile, zoom * scale, rng, messiness, paper, frame)
        image = _apply_ink(image, ink_layer, colour, rng_np)
        buf = io.BytesIO()
        Image.fromarray(image).save(buf, "JPEG", quality=88, optimize=True)
        page = out.new_page(width=sw, height=sh)
        page.insert_image(page.rect, stream=buf.getvalue())
        report["enlarged"] += scale > 1.01
        report["shrunk"] += scale < 0.99
        scale = round(scale, 2) if abs(scale - 1) > 0.01 else 1.0
        scales[scale] = scales.get(scale, 0) + 1
        report["pages"] += 1
        words, rows = texts[i]
        side, end, furniture = _off_page(src[i], words, rows, running)
        if _crowded(src[i], words):
            if len(report["crowded"]) < 50:
                report["crowded"].append(i + 1)
            else:
                report["crowded_more"] += 1
        if side or end or furniture:
            # Page numbers, as people count them: the first 50, and how many more.
            if len(report["off_page"]) < 50:
                report["off_page"].append(i + 1)
                if side:
                    report["off_page_side"].append(i + 1)          # past a side
                if end:
                    report["off_page_end"].append(i + 1)           # past the top or bottom
                if furniture:
                    report["off_page_furniture"].append(i + 1)     # a header or the page number
            else:
                report["off_page_more"] += 1
        report["handwritten"] += counts["handwritten"]
        report["kept"] += counts["kept"]
        for char, n in counts["missing"].items():
            report["missing"][char] = report["missing"].get(char, 0) + n
        if progress:
            progress(i + 1, total)
    report["missing"] = dict(sorted(report["missing"].items(), key=lambda kv: -kv[1]))
    if scales:
        # The size most pages are written at; pages of another size are counted.
        report["scale"] = max(scales, key=lambda s: (scales[s], s))
        report["other_scale"] = report["pages"] - scales[report["scale"]]
    size = body_size(src)
    if size:
        report["text_size"] = size                                     # as typeset
        report["written_size"] = round(size * report["scale"], 1)      # on the sheet
    return out.tobytes(deflate=True, garbage=3), report
