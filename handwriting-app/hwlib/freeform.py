"""Ordinary handwriting (any page that is not the template): cut it into
separate characters, which the user then labels."""
import os
import shutil

import numpy as np
import cv2

from .charset import ON_BASELINE
from .imageops import ExtractError, ink_alpha, normalise
from .profile import px_per_em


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
