"""Read photos / scans of the filled-in template into labelled glyph masks."""
import numpy as np
import cv2

from . import template as T
from .imageops import ExtractError, despeckle, ink_alpha, normalise
from .profile import px_per_em

SCALE = 4.0            # pixels per template point after rectification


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
