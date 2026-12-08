"""Turn scans / photos of handwriting into labelled glyph masks."""
import os
import shutil

import numpy as np
import cv2
import pymupdf

from . import template as T
from .charset import ON_BASELINE
from .profile import px_per_em

SCALE = 4.0            # pixels per template point after rectification
INK_DARK, INK_LIGHT = 105.0, 165.0   # normalised grey: fully ink / fully paper


class ExtractError(Exception):
    pass


def load_images(data, filename=""):
    """Decode an upload into a list of BGR images (PDF scans give one per page)."""
    if data[:5] == b"%PDF-" or filename.lower().endswith(".pdf"):
        doc = pymupdf.open(stream=data, filetype="pdf")
        out = []
        for page in doc:
            pix = page.get_pixmap(dpi=250, alpha=False)
            img = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)
            out.append(cv2.cvtColor(img, cv2.COLOR_RGB2BGR))
        return out
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ExtractError(f"Could not read '{filename}' as an image or PDF.")
    return [img]


def normalise(img, max_side=3000):
    """Greyscale with uneven lighting divided out: paper ~255, ink dark."""
    grey = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    s = max_side / max(grey.shape)
    if s < 1:
        grey = cv2.resize(grey, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    k = max(31, int(max(grey.shape) / 25) | 1)
    small = cv2.resize(grey, None, fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA)
    ks = max(3, (k // 4) | 1)
    bg = cv2.medianBlur(cv2.dilate(small, np.ones((ks, ks), np.uint8)), ks)
    bg = cv2.resize(bg, (grey.shape[1], grey.shape[0]), interpolation=cv2.INTER_LINEAR)
    out = grey.astype(np.float32) / np.maximum(bg.astype(np.float32), 1) * 255
    return np.clip(out, 0, 255).astype(np.uint8)


def ink_alpha(grey):
    """Soft ink mask (0-255) from a normalised greyscale image."""
    a = (INK_LIGHT - grey.astype(np.float32)) / (INK_LIGHT - INK_DARK)
    return (np.clip(a, 0, 1) * 255).astype(np.uint8)


def despeckle(alpha, min_area):
    n, lab, stats, _ = cv2.connectedComponentsWithStats((alpha > 100).astype(np.uint8), 8)
    keep = np.zeros(n, bool)
    keep[1:] = stats[1:, cv2.CC_STAT_AREA] >= min_area
    solid = keep[lab]
    # keep the soft edge around surviving strokes
    near = cv2.dilate(solid.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    return np.where(near, alpha, 0).astype(np.uint8)


# ---------------------------------------------------------------- template

def _find_markers(grey):
    """Locate the four corner squares; returns centres ordered TL, TR, BR, BL
    in *template* orientation (using the orientation square)."""
    h, w = grey.shape
    binary = (grey < 110).astype(np.uint8)
    n, _, stats, cents = cv2.connectedComponentsWithStats(binary, 8)
    min_side = 0.012 * min(h, w)
    squares = []
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if bw < min_side or bh < min_side or bw > 0.12 * w or bh > 0.12 * h:
            continue
        if not 0.6 < bw / bh < 1.67 or area < 0.72 * bw * bh:
            continue
        squares.append((cents[i][0], cents[i][1], float(np.sqrt(area))))
    if len(squares) < 4:
        raise ExtractError("Could not find the four black corner squares. "
                           "Make sure the whole page is in the picture.")
    big = max(s[2] for s in squares)
    corners_img = np.array([[0, 0], [w, 0], [w, h], [0, h]], np.float32)
    large = [s for s in squares if s[2] > 0.65 * big]
    if len(large) < 4:
        raise ExtractError("Could not find all four corner squares on the page.")
    picked = []
    for c in corners_img:
        best = min(large, key=lambda s: (s[0] - c[0]) ** 2 + (s[1] - c[1]) ** 2)
        picked.append(best)
    if len({(p[0], p[1]) for p in picked}) < 4:
        raise ExtractError("Could not find all four corner squares on the page.")
    pts = np.array([[p[0], p[1]] for p in picked], np.float32)
    # The orientation square sits beside the template's top-left marker.
    side = float(np.mean([p[2] for p in picked]))
    smalls = [s for s in squares if 0.3 * side < s[2] < 0.7 * side]
    best_rot, best_d = 0, 1e18
    for s in smalls:
        d = np.hypot(pts[:, 0] - s[0], pts[:, 1] - s[1])
        i = int(np.argmin(d))
        if d[i] < 3 * side and d[i] < best_d:
            best_rot, best_d = i, d[i]
    return np.roll(pts, -best_rot, axis=0)


def rectify_template(img):
    """Warp a template photo to canonical geometry; returns (grey, page_no)."""
    grey = normalise(img)
    src = _find_markers(grey)
    dst = np.array(T.MARK_CENTRES, np.float32) * SCALE
    # A page photographed in landscape may give a mirrored order; try both windings.
    best = None
    for cand in (src, src[[0, 3, 2, 1]]):
        M = cv2.getPerspectiveTransform(cand, dst)
        warped = cv2.warpPerspective(grey, M, (int(T.PAGE_W * SCALE), int(T.PAGE_H * SCALE)),
                                     flags=cv2.INTER_LINEAR, borderValue=255)
        x0, y0, x1, y1 = [int(v * SCALE) for v in T.ORIENT_RECT]
        score = 255 - warped[y0:y1, x0:x1].mean()
        if best is None or score > best[0]:
            best = (score, warped)
    if best[0] < 90:
        raise ExtractError("The page orientation mark was not found; is this the template?")
    warped = best[1]
    page_no = 0
    for i in range(T.BITS):
        x0, y0, x1, y1 = [int(v * SCALE) for v in T.bit_rect(i)]
        m = int(2 * SCALE / 2)
        if warped[y0 + m:y1 - m, x0 + m:x1 - m].mean() < 128:
            page_no |= 1 << i
    if not 1 <= page_no <= T.n_pages():
        raise ExtractError("Could not read the template page number.")
    return warped, page_no - 1


def extract_template(img):
    """Return (page_no, [(char, mask, baseline_row)]) and the px/em estimate
    inputs for one template photo."""
    warped, page_no = rectify_template(img)
    inset = int(2.5 * SCALE)
    out = []
    for k, ch in enumerate(T.page_chars(page_no)):
        x0, y0, x1, y1 = [int(round(v * SCALE)) for v in T.cell_rect(k)]
        cell = warped[y0 + inset:y1 - inset, x0 + inset:x1 - inset].copy()
        cell[:int(T.LABEL_H * SCALE) - inset, :int(T.LABEL_W * SCALE) - inset] = 255
        alpha = despeckle(ink_alpha(cell), min_area=int(1.2 * SCALE * SCALE))
        ys, xs = np.nonzero(alpha > 100)
        if len(xs) < 3 * SCALE * SCALE:
            continue
        ys, xs = np.nonzero(alpha > 30)
        t, b, l, r = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
        baseline = T.CELL_H * T.BASELINE_FRAC * SCALE - inset
        out.append((ch, alpha[t:b, l:r], float(baseline - t)))
    return page_no, out


def add_template_glyphs(profile, images):
    """Extract every template page in ``images`` into ``profile``.
    Returns a summary dict."""
    pages, warnings, batch = [], [], []
    for idx, img in enumerate(images):
        try:
            page_no, glyphs = extract_template(img)
        except ExtractError as exc:
            warnings.append(f"Image {idx + 1}: {exc}")
            continue
        pages.append(page_no + 1)
        batch += glyphs
    ppem = px_per_em([(c, m.shape[0]) for c, m, _ in batch], fallback=T.CELL_H * SCALE * 0.5)
    for ch, mask, base in batch:
        profile.add(ch, mask, base, ppem, "template")
    if batch:
        profile.save()
    return {"added": len(batch), "pages": sorted(pages), "warnings": warnings}


# ---------------------------------------------------------------- free-form

def segment_freeform(img):
    """Split a free-form handwriting sample into glyph candidates.

    Returns (alpha, glyphs) where each glyph is a dict with ``box``
    (x0, y0, x1, y1), ``line`` and ``suggestion``.
    """
    grey = normalise(img, max_side=2600)
    alpha = ink_alpha(grey)
    binary = (alpha > 100).astype(np.uint8)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(binary, 8)
    comps = [tuple(int(v) for v in stats[i]) for i in range(1, n)]
    if not comps:
        raise ExtractError("No handwriting found in the image.")
    heights = sorted(c[3] for c in comps if c[4] >= 12)
    if not heights:
        raise ExtractError("No handwriting found in the image.")
    typical = heights[int(len(heights) * 0.6)]
    H, W = grey.shape
    boxes = []
    for i, (x, y, w, h, area) in enumerate(comps, start=1):
        if area < max(6, 0.004 * typical * typical):
            continue                                  # dust
        if w > 0.5 * W or h > 0.5 * H or h > 6 * typical:
            continue                                  # page edges, ruled lines
        boxes.append([x, y, x + w, y + h, [i]])

    # Group into text lines by vertical overlap with the line's core band.
    boxes.sort(key=lambda b: -(b[3] - b[1]))
    lines = []
    for b in boxes:
        cy, placed = (b[1] + b[3]) / 2, False
        for ln in lines:
            if ln["top"] <= cy <= ln["bot"]:
                ln["items"].append(b)
                placed = True
                break
        if not placed:
            if b[3] - b[1] >= 0.45 * typical:
                lines.append({"top": b[1], "bot": b[3], "items": [b]})
            else:
                b.append("orphan")
    for b in [b for b in boxes if b[-1] == "orphan"]:
        b.pop()
        cy = (b[1] + b[3]) / 2
        if lines:
            ln = min(lines, key=lambda l: min(abs(cy - l["top"]), abs(cy - l["bot"])))
            if min(abs(cy - ln["top"]), abs(cy - ln["bot"])) < 1.2 * typical:
                ln["items"].append(b)
    lines.sort(key=lambda l: l["top"])

    # Within a line, merge pieces stacked on top of each other (i, j, =, :, !, ≤ ...).
    glyphs = []
    for li, ln in enumerate(lines):
        items = sorted(ln["items"], key=lambda b: b[0])
        merged = []
        for b in items:
            if merged:
                m = merged[-1]
                overlap = min(m[2], b[2]) - max(m[0], b[0])
                if overlap > 0.5 * min(m[2] - m[0], b[2] - b[0]):
                    m[0], m[1] = min(m[0], b[0]), min(m[1], b[1])
                    m[2], m[3] = max(m[2], b[2]), max(m[3], b[3])
                    m[4] += b[4]
                    continue
            merged.append(list(b))
        for m in merged:
            sel = np.isin(lab[m[1]:m[3], m[0]:m[2]], m[4])
            near = cv2.dilate(sel.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
            mask = np.where(near, alpha[m[1]:m[3], m[0]:m[2]], 0).astype(np.uint8)
            glyphs.append({"box": m[:4], "line": li, "mask": mask, "suggestion": ""})
    _suggest_labels(grey, glyphs)
    return glyphs


def _find_tesseract():
    """Path of the Tesseract program, or None to let pytesseract look on PATH.

    The Windows installer does not add Tesseract to PATH, so its usual
    install folders are checked as well."""
    if shutil.which("tesseract"):
        return None
    if os.name == "nt":
        roots = [os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                 os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")]
        for root in roots:
            exe = os.path.join(root or "", "Tesseract-OCR", "tesseract.exe")
            if root and os.path.isfile(exe):
                return exe
    return None


def _suggest_labels(grey, glyphs):
    """Pre-fill labels using Tesseract character boxes, when it is installed."""
    try:
        import pytesseract
        exe = _find_tesseract()
        if exe:
            pytesseract.pytesseract.tesseract_cmd = exe
        raw = pytesseract.image_to_boxes(grey, config="--psm 6")
    except Exception:
        return
    H = grey.shape[0]
    ocr = []
    for row in raw.splitlines():
        parts = row.split(" ")
        if len(parts) >= 5 and len(parts[0]) == 1:
            x0, y0, x1, y1 = map(int, parts[1:5])
            ocr.append((parts[0], x0, H - y1, x1, H - y0))
    for g in glyphs:
        x0, y0, x1, y1 = g["box"]
        best, best_iou = "", 0.35
        for ch, a0, b0, a1, b1 in ocr:
            iw, ih = min(x1, a1) - max(x0, a0), min(y1, b1) - max(y0, b0)
            if iw <= 0 or ih <= 0:
                continue
            inter = iw * ih
            iou = inter / ((x1 - x0) * (y1 - y0) + (a1 - a0) * (b1 - b0) - inter)
            if iou > best_iou:
                best, best_iou = ch, iou
        g["suggestion"] = best


def add_freeform_glyphs(profile, glyphs, labels):
    """Store the glyphs the user labelled. ``labels`` maps glyph index -> char."""
    chosen = [(g, labels[i]) for i, g in enumerate(glyphs) if labels.get(i)]
    if not chosen:
        return {"added": 0}
    all_h = [(c, g["box"][3] - g["box"][1]) for g, c in chosen]
    global_ppem = px_per_em(all_h, fallback=float(np.median([h for _, h in all_h])) / 0.55)
    by_line = {}
    for g, c in chosen:
        by_line.setdefault(g["line"], []).append((g, c))
    for items in by_line.values():
        ppem = px_per_em([(c, g["box"][3] - g["box"][1]) for g, c in items], fallback=global_ppem)
        # Don't let one odd line stray far from the writer's overall size.
        ppem = float(np.clip(ppem, 0.75 * global_ppem, 1.33 * global_ppem))
        bottoms = [g["box"][3] for g, c in items if c in ON_BASELINE]
        if bottoms:
            baseline = float(np.median(bottoms))
        else:
            baseline = float(np.median([g["box"][3] for g, _ in items]))
        for g, c in items:
            profile.add(c, g["mask"], baseline - g["box"][1], ppem, "freeform")
    profile.save()
    return {"added": len(chosen)}
