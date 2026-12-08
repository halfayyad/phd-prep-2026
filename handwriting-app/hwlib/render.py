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
import unicodedata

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
        interp = cv2.INTER_AREA if w < mask.shape[1] else cv2.INTER_LINEAR
        img = cv2.resize(mask, (w, h), interpolation=interp)
        if stroke and pen:
            src = stroke * mask.shape[0]                    # stroke width in mask pixels
            kx = int(round(0.8 * (src * w / mask.shape[1] - 1.25 * pen)))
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
        job = {"char": ch, "box": list(g["box"]), "ppem": g["ppem"], "y": g["y"],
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


def render_page(doc, index, profile, zoom, rng, mess, paper):
    """Return (RGB page image, ink coverage, stats dict) for one page."""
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

    def pick(ch):
        var = profile.variants(ch)
        if not var:
            return None
        g = rng.choice([g for g in var if g["id"] != last.get(ch)] or var)
        last[ch] = g["id"]
        return g

    def draw(g, cx, top, gw, gh, jitter=1.0):
        s = 1 + rng.gauss(0, 0.035 * mess * jitter)
        em = min(gh / max(g["asc"] + g["desc"], 1e-6), 1.5 * typical)
        canvas.glyph(profile.mask(g["id"]),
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
            bw, bh = base["w"] * ppem, (base["asc"] + base["desc"]) * ppem
            f = min(1.0, 1.2 * iw / bw)
            top = job["y"] - base["asc"] * ppem * f ** 0.5
            draw(base, cx, top, bw * f, bh * f ** 0.5)
            mw = min(mark["w"] * ppem, 0.6 * bw * f)
            mh = min(mw * (mark["asc"] + mark["desc"]) / mark["w"], 0.3 * ppem)
            draw(mark, cx + 0.05 * ppem, min(top - 0.06 * ppem, y0 + mh) - mh, mw, mh)
            return None

        if len(pieces) == 1:
            g = chosen[0]
            gw, gh = g["w"] * ppem, (g["asc"] + g["desc"]) * ppem
            if job["fit"] == "box" or (ch in STRETCHY and ih > 1.3 * gh):
                # tall delimiters and big operators fill the typeset box
                w = min(gw * (ih / gh) ** 0.5, 1.5 * iw) if ih > iw else iw
                return draw(g, cx, y0, max(w, 2.0), max(ih, 2.0), jitter=0.4)
            if ch in FIT_WIDTH:
                gh *= min(1.0, max(0.6, iw / gw))
                return draw(g, cx, (y0 + y1) / 2 - gh / 2, iw, gh, jitter=0.5)

        # ordinary characters: natural size on the baseline, centred on the typeset glyph
        total_w, start = sum(g["w"] for g in chosen), x0
        for g in chosen:
            gw, gh = g["w"] * ppem, (g["asc"] + g["desc"]) * ppem
            slot = iw * g["w"] / total_w
            centre, start = start + slot / 2, start + slot
            top = job["y"] - g["asc"] * ppem
            room = max(slot, job["adv"] / len(chosen)) * 1.18 + 0.06 * ppem
            if gw > room:
                f = room / gw
                gw, gh = gw * f, gh * f ** 0.5
                top = job["y"] - g["asc"] * ppem * f ** 0.5
            # accents and raised or lowered symbols: follow the typeset position
            if len(chosen) == 1 and abs((top + gh / 2) - (y0 + y1) / 2) > 0.3 * ppem:
                top = (y0 + y1) / 2 - gh / 2
            draw(g, centre, top, gw, gh)
        return None

    skip = False
    for job in jobs:
        if skip:
            skip = False
            continue
        partner = job.get("partner")
        if partner and profile.variants(partner[0]):
            # ≠, ↦ and friends exist as single handwritten symbols
            write(dict(job, char=partner[0], box=partner[1], adv=partner[2], fit=None))
            skip = True
            continue
        write(job)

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

    out = np.minimum(_paper((H, W), paper, zoom), background)
    # Text lighter than what is behind it (white on a dark box) cannot be
    # written with a pen, so it stays as typeset.
    light = cv2.subtract(full_grey, back_grey) > 40
    out[light] = full[light]
    return out, canvas.ink, counts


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


def convert_pdf(pdf_bytes, profile, ink="blue", paper="white", messiness=1.0,
                dpi=200, seed=None, max_pages=None, progress=None):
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
    report = {"pages": 0, "handwritten": 0, "kept": 0, "missing": {}}
    total = len(src) if max_pages is None else min(len(src), max_pages)
    for i in range(total):
        image, ink_layer, counts = render_page(src, i, profile, zoom, rng, messiness, paper)
        image = _apply_ink(image, ink_layer, colour, rng_np)
        buf = io.BytesIO()
        Image.fromarray(image).save(buf, "JPEG", quality=88, optimize=True)
        rect = src[i].rect
        page = out.new_page(width=rect.width, height=rect.height)
        page.insert_image(page.rect, stream=buf.getvalue())
        report["pages"] += 1
        report["handwritten"] += counts["handwritten"]
        report["kept"] += counts["kept"]
        for k, v in counts["missing"].items():
            report["missing"][k] = report["missing"].get(k, 0) + v
        if progress:
            progress(i + 1, total)
    report["missing"] = dict(sorted(report["missing"].items(), key=lambda kv: -kv[1]))
    return out.tobytes(deflate=True, garbage=3), report
