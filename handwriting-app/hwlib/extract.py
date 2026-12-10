"""Read photos / scans of the filled-in template into labelled glyph masks.

How a picture is read:

1. The picture is brought to a working size and uneven light is divided out.
2. Dark, roughly square blobs standing on light ground are collected, at any rotation.
3. Sets of four that sit like the sheet's corner squares (511 x 758 pt apart, 24 pt
   big) are tried in every orientation, mirrored ones included.  A layout is believed
   only if the small orientation square and the page-number squares are where they
   belong, so a picture is never read turned round or under the wrong page number.
4. The corner squares are measured again in the full-size picture and the sheet is
   warped flat.  The printed box borders and guide lines are then looked up, so that
   every box is cut out relative to its own border (curved paper, small errors of the
   corners) and the printed lines do not end up in the glyphs.
5. The ink threshold follows the pen: a light pen is read with a lighter threshold
   than a black one.  Writing no darker than the printed guide lines is refused
   with a message instead of being read in fragments.

A picture that shows the sheet but cannot be read (a corner square outside the
picture or covered, glare on the page-number squares, too small, too blurred, too
faint) raises ExtractError with a message that says what to change.
"""
import numpy as np
import cv2

from . import template as T
from .imageops import INK_DARK, INK_LIGHT, ExtractError
from .profile import px_per_em

SCALE = 4.0            # pixels per template point after rectification
_WORK = 1600           # long side of the picture while looking for the corner squares
_MAX_SIDE = 4000       # larger pictures are shrunk first (the flat sheet is 3368 px tall)
_DARK = 165            # once the light is divided out (paper = 255): darker than this is "dark"
_SIZE_FIT = 0.12       # see _size_fit: true corner squares agree within 0.03, a stray blob is off by 0.18 or more
# Distance between corner squares across / down the sheet, in square sizes.
_SHORT = (T.MARK_CENTRES[1][0] - T.MARK_CENTRES[0][0]) / T.MARK
_LONG = (T.MARK_CENTRES[2][1] - T.MARK_CENTRES[1][1]) / T.MARK

_NOT_TEMPLATE = ("This picture does not show the printed template sheet: its four black corner squares "
                 "were not found. If it is a page of your normal handwriting, add it as a handwriting "
                 "sample instead. If it is the template sheet, take the picture again with the whole "
                 "sheet in view, lying flat, in good light.")
_THREE = ("Only three of the four black corner squares of the template sheet can be seen: one corner is "
          "{where}. Take the picture again with the whole sheet inside the picture and nothing lying "
          "on its corners.")
_TWO = ("Only part of the template sheet is in this picture: two of its four black corner squares are "
        "missing. Take the picture again from a little further away, so that the whole sheet with all "
        "four corner squares is inside the picture.")
_NO_ORIENT = ("The four corner squares of the template sheet were found, but not the small black square "
              "next to the top left one. Keep the top of the sheet free of fingers, deep shadow and "
              "glare, and take the picture again.")
_NO_PAGE = ("The row of small squares at the top right of the template sheet, which tells the three "
            "sheets apart, could not be read. Keep that corner free of shadow, glare and pen marks and "
            "take the picture again. If you wrote over those squares, print that sheet again.")
_TOO_SMALL = ("The template sheet is too small in this picture to read the handwriting. Move closer, so "
              "that the sheet fills most of the picture, and take it again.")
_TOO_FAINT = ("The writing on this template sheet is too faint to read: it is no darker than the printed "
              "guide lines. Go over the characters with a dark pen (a black or blue ballpoint, gel pen or "
              "fineliner), or take the picture closer and in brighter light, and upload it again.")
_BLURRED = ("This picture is not sharp enough to read the handwriting on the template sheet. Hold the "
            "camera still, let it focus on the sheet, move closer so that the sheet fills the picture, "
            "and take it again.")
_EMPTY = ("No handwriting was found on this template sheet: its boxes look empty. If you did write in "
          "them, in pencil or with a light pen, go over the characters with a dark pen. If the sheet was "
          "scanned in black and white, scan it again in grey or colour.")
_BROKEN = ("The template sheet was found but could not be read. Take the picture again: sheet lying "
           "flat, whole sheet in view, even light, camera held still.")
_NOT_FLAT = ("The template sheet is not lying flat in this picture: it is curled or bent, so its boxes are "
             "not where they should be and the characters would be cut off. Flatten the sheet (lay it on a "
             "table and weigh down or hold its edges, away from the corner squares), take the picture from "
             "straight above, and upload it again. A scanner also works.")


class _NotTemplate(ExtractError):
    """The picture does not show the template sheet at all."""


def _grey(img):
    """Any decoded picture as 8-bit grey, plus the factor it was shrunk by."""
    if not isinstance(img, np.ndarray) or img.ndim not in (2, 3) or img.size == 0:
        raise _NotTemplate("This file could not be read as a picture.")
    a = img
    if a.dtype == np.bool_:
        a = a.astype(np.uint8) * 255
    elif a.dtype != np.uint8:
        a = np.nan_to_num(a.astype(np.float32))
        top = float(a.max())
        if top > 255 or 0 < top <= 1:
            a = a * (255.0 / top)
        a = np.clip(a, 0, 255).astype(np.uint8)
    if a.ndim == 3:
        ch = a.shape[2]
        if ch == 1:
            a = a[:, :, 0]
        elif ch == 3:
            a = cv2.cvtColor(np.ascontiguousarray(a), cv2.COLOR_BGR2GRAY)
        elif ch == 4:                                   # see-through pictures are laid on white
            alpha = a[:, :, 3].astype(np.float32) / 255
            g = cv2.cvtColor(np.ascontiguousarray(a[:, :, :3]), cv2.COLOR_BGR2GRAY).astype(np.float32)
            a = (g * alpha + 255 * (1 - alpha)).astype(np.uint8)
        else:
            a = a.mean(axis=2).astype(np.uint8)
    a = np.ascontiguousarray(a)
    h, w = a.shape
    if min(h, w) < 200:
        raise _NotTemplate(f"This picture is too small ({w} x {h} pixels) to read handwriting from. "
                           "Use the original photo or scan, not a preview of it.")
    shrink = min(1.0, _MAX_SIDE / max(h, w))
    if shrink < 1:
        a = cv2.resize(a, (max(1, int(round(w * shrink))), max(1, int(round(h * shrink)))),
                       interpolation=cv2.INTER_AREA)
    return a, shrink


def _flatten(grey, k):
    """Divide out uneven light and shadows: paper becomes 255.  Dark things narrower
    than ``k`` pixels stay dark; wider ones count as background."""
    h, w = grey.shape
    f = max(1, int(k // 10))
    small = cv2.resize(grey, (max(1, w // f), max(1, h // f)), interpolation=cv2.INTER_AREA) if f > 1 else grey
    ks = max(3, int(round(k / f)) | 1)
    bg = cv2.morphologyEx(small, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ks, ks)))
    bg = cv2.GaussianBlur(bg, (0, 0), max(1.0, ks / 5))
    bg = cv2.resize(bg, (w, h), interpolation=cv2.INTER_LINEAR)
    out = cv2.divide(grey, bg, scale=255)
    out[bg < 24] = 255                                  # too dark to be paper: not our business
    return out


def _squares(norm, level=_DARK):
    """Dark, roughly square blobs on light ground, at any rotation.
    Rows of (x, y, side, darkness 0-255, squareness, roundness: about 1 for a
    square even when seen at a slant, 1.3 and more for a dot)."""
    dark = (norm < level).astype(np.uint8)
    n, lab, stats, cents = cv2.connectedComponentsWithStats(dark, 8)
    H, W = norm.shape
    bw, bh, area = stats[:, cv2.CC_STAT_WIDTH], stats[:, cv2.CC_STAT_HEIGHT], stats[:, cv2.CC_STAT_AREA]
    ok = ((bw >= 8) & (bh >= 8) & (bw <= 130) & (bh <= 130) & (bw < 2 * bh) & (bh < 2 * bw)
          & (area > 0.33 * bw * bh))
    ok[0] = False
    idx = np.nonzero(ok)[0]
    if len(idx) > 1500:
        idx = idx[np.argsort(-area[idx])[:1500]]
    out = []
    k3 = np.ones((3, 3), np.uint8)
    for i in idx:
        x, y, w, h, a = (int(v) for v in stats[i])
        own = (lab[y:y + h, x:x + w] == i).astype(np.uint8)
        cnts = cv2.findContours(own, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)[-2]
        outline = max(cnts, key=len)
        (_, (rw, rh), _) = cv2.minAreaRect(outline)
        rw, rh = rw + 1, rh + 1
        if min(rw, rh) < 0.6 * max(rw, rh) or a < 0.78 * rw * rh:
            continue
        side = float(np.sqrt(a))
        p = int(round(0.45 * side)) + 1                 # a square stands alone: light ground around it
        x0, y0, x1, y1 = max(0, x - p), max(0, y - p), min(W, x + w + p), min(H, y + h + p)
        mine = np.zeros((y1 - y0, x1 - x0), np.uint8)
        mine[y - y0:y - y0 + h, x - x0:x - x0 + w] = own
        around = cv2.dilate(mine, k3, iterations=max(1, int(0.12 * side))) == 0
        if not around.any() or dark[y0:y1, x0:x1][around].mean() > 0.22:
            continue
        level = float(norm[y:y + h, x:x + w][own > 0].mean())
        corners = cv2.approxPolyDP(outline, 0.08 * cv2.arcLength(outline, True), True)
        round_ = 9.0                                    # outline area / area of its best four-cornered shape
        if len(corners) == 4 and cv2.isContourConvex(corners) and cv2.contourArea(corners) > 0:
            round_ = cv2.contourArea(outline) / cv2.contourArea(corners)
        out.append((cents[i][0], cents[i][1], side, level, a / (rw * rh), round_))
    out.sort(key=lambda s: -s[4])
    return np.array(out[:90], np.float64).reshape(-1, 6)


def _layouts(c):
    """Squares placed like the corner squares of the sheet.
    Returns (fours, threes): index tuples (i, j, k, l) going round the sheet with
    i-j a short side, best first; and (i, j, k) with j at the corner of an L."""
    n = len(c)
    if n < 3:
        return [], []
    xy, side = c[:, :2], c[:, 2]
    d = np.hypot(xy[:, None, 0] - xy[None, :, 0], xy[:, None, 1] - xy[None, :, 1])
    r = d / np.sqrt(side[:, None] * side[None, :])
    alike = np.maximum(side[:, None], side[None, :]) < 1.9 * np.minimum(side[:, None], side[None, :])
    short = alike & (r > 0.6 * _SHORT) & (r < 1.5 * _SHORT)
    long_ = alike & (r > 0.6 * _LONG) & (r < 1.5 * _LONG)
    fours, threes = {}, []
    for j in range(n):
        I, K = np.nonzero(short[j])[0], np.nonzero(long_[j])[0]
        if not len(I) or not len(K):
            continue
        v1, v2 = xy[I] - xy[j], xy[K] - xy[j]
        l1, l2 = d[j, I], d[j, K]
        cosang = (v1[:, None, :] * v2[None, :, :]).sum(-1) / (l1[:, None] * l2[None, :])
        ratio = l2[None, :] / l1[:, None]
        a, b = np.nonzero((np.abs(cosang) < 0.6) & (ratio > 1.05) & (ratio < 2.1) & (I[:, None] != K[None, :]))
        if not len(a):
            continue
        i, k = I[a], K[b]
        pred = xy[i] + v2[b]                             # where the fourth square would be
        e = np.hypot(pred[:, None, 0] - xy[None, :, 0], pred[:, None, 1] - xy[None, :, 1]) / l2[b][:, None]
        rows = np.arange(len(a))
        e[rows, i] = e[rows, k] = e[:, j] = 9
        l = e.argmin(1)
        el = e[rows, l]
        good = (el < 0.4) & short[k, l] & long_[l, i]
        for t in np.nonzero(good)[0]:
            key = tuple(sorted((int(i[t]), j, int(k[t]), int(l[t]))))
            if el[t] < fours.get(key, (9,))[0]:
                fours[key] = (float(el[t]), (int(i[t]), j, int(k[t]), int(l[t])))
        q = np.abs(cosang[a, b]) + np.abs(ratio[a, b] / (_LONG / _SHORT) - 1)
        for t in np.nonzero(~good & (q < 0.45))[0]:
            threes.append((float(q[t]), (int(i[t]), j, int(k[t]))))
    return [f[1] for f in sorted(fours.values())[:40]], [t[1] for t in sorted(threes)[:60]]


def _probe(norm, M, rects, n=4):
    """Brightness on an n x n grid of points inside rectangles given in template
    points (``M`` maps template points to picture pixels)."""
    pts = []
    for x0, y0, x1, y1 in rects:
        gx, gy = np.meshgrid(np.linspace(x0, x1, n), np.linspace(y0, y1, n))
        pts.append(np.stack([gx.ravel(), gy.ravel()], 1))
    pts = cv2.perspectiveTransform(np.concatenate(pts)[None].astype(np.float64), M)[0].astype(np.float32)
    vals = cv2.remap(norm, pts[None, :, 0].copy(), pts[None, :, 1].copy(), cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_CONSTANT, borderValue=255)
    return vals.reshape(len(rects), n, n).astype(np.float32)


def _head(norm, corners):
    """Read the top of the sheet for one assumed placing of the corner squares
    (TL, TR, BR, BL in picture pixels).  Returns None if the squares are not dark,
    else (score, orientation square found, page number or None)."""
    M = cv2.getPerspectiveTransform(np.float32(T.MARK_CENTRES), np.float32(corners)).astype(np.float64)
    ox0, oy0, ox1, oy1 = T.ORIENT_RECT
    rects = [(cx - 6, cy - 6, cx + 6, cy + 6) for cx, cy in T.MARK_CENTRES]
    for cx, cy in T.MARK_CENTRES:                        # white paper on all four sides of a corner square
        rects += [(cx - 19, cy - 8, cx - 15, cy + 8), (cx + 15, cy - 8, cx + 19, cy + 8),
                  (cx - 8, cy - 19, cx + 8, cy - 15), (cx - 8, cy + 15, cx + 8, cy + 19)]
    rects += [(ox0 + 3, oy0 + 3, ox1 - 3, oy1 - 3),                              # the orientation square
              (T.MARK_INSET + T.MARK + 2.5, oy0, ox0 - 2.5, oy1),                # white gap on its left
              (ox1 + 2.5, oy0, ox1 + 6, oy1)]                                    # white on its right
    squares = []
    for b in range(T.BITS):
        x0, y0, x1, y1 = T.bit_rect(b)
        squares.append((x0 + 2.5, y0 + 2.5, x1 - 2.5, y1 - 2.5))
    v = _probe(norm, M, rects + squares)
    mark = float(v[:4].mean())
    if mark > 190:
        return None
    rel = (255 - v) / (255 - mark)                       # 0 = paper, 1 = as dark as the corner squares
    if rel[:4].min() < 0.4 or rel[4:20].mean(axis=(1, 2)).max() > 0.3:
        return None                                      # not four solid squares standing free
    orient, gap = float(rel[20].mean()), float(max(rel[21].mean(), rel[22].mean()))
    found = orient > 0.45 and gap < 0.3 and float(rel[20].min()) > 0.3

    def number(bits):
        """Page number from the row of squares, and by how much the least clear square is clear."""
        quarters = bits.reshape(T.BITS, 2, 2, 2, 2).mean(axis=(2, 4)).reshape(T.BITS, 4).min(axis=1)
        mean = bits.mean(axis=(1, 2))
        on = quarters > 0.42                             # a printed square is dark all over
        off = mean < 0.28                                # a pen mark crossing an empty one is not
        value = int(sum(1 << b for b in range(T.BITS) if on[b]))
        if not bool(np.all(on | off)) or not 1 <= value <= T.n_pages():
            return None, 0.0
        return value - 1, float(np.where(on, quarters - 0.42, 0.28 - mean).min())
    page = number(rel[23:])[0]
    if page is None and found:
        # On a sheet that is not flat the row of squares, far from the corner squares, is not quite
        # where the four corners say.  Look a little to each side: at most 7.5 pt, less than half
        # the way to the next square of the row, so that one square is never taken for another.
        clear, steps = 0.0, (-7.5, -5.0, -2.5, 0.0, 2.5, 5.0, 7.5)
        for dy in steps:
            for dx in steps:
                if dx or dy:
                    moved = _probe(norm, M, [(x0 + dx, y0 + dy, x1 + dx, y1 + dy) for x0, y0, x1, y1 in squares])
                    p, c = number((255 - moved) / (255 - mark))
                    if p is not None and c > clear:
                        page, clear = p, c
    return orient - gap, found, page


def _size_fit(cand, order):
    """Do the four squares have the sizes this placing says they should?  Seen at a
    slant, a square further away is smaller by a known amount.  Returns the largest
    disagreement (as a log ratio; 0 = perfect) once what all four have in common,
    such as a soft picture making every square look smaller, is taken out.  A blob
    that only happens to lie where a corner square could be gives a large value."""
    pts = np.float32(cand[list(order), :2])
    M = cv2.getPerspectiveTransform(np.float32(T.MARK_CENTRES), pts).astype(np.float64)
    out = []
    for (x, y), side in zip(T.MARK_CENTRES, cand[list(order), 2]):
        w = M[2, 0] * x + M[2, 1] * y + M[2, 2]
        u = (M[0, 0] * x + M[0, 1] * y + M[0, 2]) / w
        v = (M[1, 0] * x + M[1, 1] * y + M[1, 2]) / w
        det = ((M[0, 0] - M[2, 0] * u) * (M[1, 1] - M[2, 1] * v) - (M[0, 1] - M[2, 1] * u) * (M[1, 0] - M[2, 0] * v)) / (w * w)
        out.append(np.log(max(float(side), 1e-3) / max(T.MARK * np.sqrt(abs(det)), 1e-3)))
    out = np.array(out)
    return float(np.abs(out - np.median(out)).max())


def _grid_fit(norm, corners):
    """Share of the printed box borders that lie where this placing of the corner
    squares says (rows that every sheet has).  Near 0 when the print is too faint to
    see in the reduced picture, whatever the placing."""
    M = cv2.getPerspectiveTransform(np.float32(T.MARK_CENTRES), np.float32(corners)).astype(np.float64)
    rows = len(T.page_chars(T.n_pages() - 1)) // T.COLS             # full rows of the last, shortest sheet
    across = np.arange(-3.5, 3.51, 0.5)
    along = np.linspace(0.0, 1.0, 8)
    segs = []
    for r in range(rows):
        y0 = T.GRID_Y0 + r * T.CELL_H
        for c in range(T.COLS + 1):                                  # upright borders, below the printed label
            x = T.GRID_X0 + c * T.CELL_W
            segs.append((x, y0 + 0.5 * T.CELL_H, x, y0 + 0.92 * T.CELL_H))
    for r in range(rows + 1):
        y = T.GRID_Y0 + r * T.CELL_H
        for c in range(T.COLS):                                      # level borders, right of the printed label
            x0 = T.GRID_X0 + c * T.CELL_W
            segs.append((x0 + 0.3 * T.CELL_W, y, x0 + 0.9 * T.CELL_W, y))
    segs = np.array(segs)
    p0, p1 = segs[:, :2], segs[:, 2:]
    upright = (p0[:, 0] == p1[:, 0])
    nrm = np.where(upright[:, None], [1.0, 0.0], [0.0, 1.0])
    pts = (p0[:, None, None, :] + along[None, None, :, None] * (p1 - p0)[:, None, None, :]
           + across[None, :, None, None] * nrm[:, None, None, :])   # segment, across, along, xy
    flat = cv2.perspectiveTransform(pts.reshape(1, -1, 2), M)[0].astype(np.float32)
    vals = cv2.remap(norm, flat[None, :, 0].copy(), flat[None, :, 1].copy(), cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_CONSTANT, borderValue=255).reshape(len(segs), len(across), len(along))
    prof = np.median(vals, axis=2)
    low = prof.argmin(axis=1)
    paper = np.minimum(prof[:, :3].mean(axis=1), prof[:, -3:].mean(axis=1))
    depth = paper - prof.min(axis=1)
    thin = (prof < (paper - 0.5 * depth)[:, None]).sum(axis=1) <= 5
    hit = (np.abs(across[low]) <= 2.0) & (depth >= 3.0) & thin
    return float(hit.mean())


def _clear(norm, p, q, side):
    """Share of the straight line between two squares that runs over light ground."""
    d = float(np.hypot(*(q - p)))
    if d < 4 * side:
        return 0.0
    t = np.linspace(1.5 * side / d, 1 - 1.5 * side / d, 90)
    pts = (p[None] + t[:, None] * (q - p)[None]).astype(np.float32)
    vals = cv2.remap(norm, pts[None, :, 0].copy(), pts[None, :, 1].copy(), cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    return float((vals > _DARK).mean())


def _refine(grey, p, side):
    """Centre of the corner square near ``p``, measured in the full-size picture."""
    H, W = grey.shape
    r = int(max(4, round(0.9 * side)))
    x, y = int(round(p[0])), int(round(p[1]))
    x0, y0, x1, y1 = max(0, x - r), max(0, y - r), min(W, x + r + 1), min(H, y + r + 1)
    if x1 - x0 < 5 or y1 - y0 < 5 or not (x0 <= x < x1 and y0 <= y < y1):
        return p
    win = grey[y0:y1, x0:x1].astype(np.float32)
    lo, hi = np.percentile(win, 5), np.percentile(win, 95)
    if hi - lo < 25:
        return p
    w = np.clip((lo + 0.7 * (hi - lo) - win) / (0.4 * (hi - lo)), 0, 1)        # 1 inside the square
    n, lab = cv2.connectedComponents((w > 0.5).astype(np.uint8), 8)
    c = lab[y - y0, x - x0]
    if c == 0:
        return p
    own = cv2.dilate((lab == c).astype(np.uint8), np.ones((3, 3), np.uint8))
    m = cv2.moments(w * own)
    if m["m00"] < 4:
        return p
    q = np.array([x0 + m["m10"] / m["m00"], y0 + m["m01"] / m["m00"]])
    return q if np.hypot(*(q - p)) < 0.5 * side else p


def _grid_beside(norm, p, q):
    """Do the first two upright lines of the grid of boxes run beside the long edge
    p-q of the sheet?  They lie 8 pt and 63 pt inside the line through the two corner
    squares, thin, with nothing ruled between them.  Squared or lined writing paper,
    a margin line or a drawn table do not look like that."""
    d = float(np.hypot(*(q - p)))
    u = (q - p) / d
    nrm = np.array([-u[1], u[0]])
    pt = d / (T.MARK_CENTRES[3][1] - T.MARK_CENTRES[0][1])           # pixels per point along the edge
    x = np.arange(-4 * pt, 84 * pt, 0.5)                             # distance from the edge, towards the boxes
    first = T.GRID_X0 - T.MARK_CENTRES[0][0]
    near, far = np.abs(x - first * pt) <= 5 * pt, np.abs(x - (first + T.CELL_W) * pt) <= 13 * pt
    between = (x > (first + 7) * pt) & (x < (first + T.CELL_W - 15) * pt)
    for sign in (1.0, -1.0):
        hits = 0
        for a, b in ((0.12, 0.31), (0.31, 0.5), (0.5, 0.69), (0.69, 0.88)):      # the last sheet's grid is short: two will do
            t = np.linspace(a, b, 40)
            base = p[None] + t[:, None] * (q - p)[None]
            pts = (base[None] + x[:, None, None] * sign * nrm[None, None]).astype(np.float32)
            vals = cv2.remap(norm, pts[:, :, 0].copy(), pts[:, :, 1].copy(), cv2.INTER_LINEAR,
                             borderMode=cv2.BORDER_CONSTANT, borderValue=255)
            prof = np.median(vals, axis=1)
            paper = float(np.percentile(prof, 80))
            d1, d2 = paper - float(prof[near].min()), paper - float(prof[far].min())
            line = min(d1, d2)
            thin = max(2.5, 3 * pt) * 2                              # samples: half a pixel apart
            hits += (line >= 3 and np.count_nonzero(prof[near] < paper - 0.5 * d1) <= thin
                     and np.count_nonzero(prof[far] < paper - 0.5 * d2) <= thin
                     and paper - float(prof[between].min()) < 0.5 * line)
        if hits >= 2:
            return True
    return False


def _companion(cand, i, j, along):
    """Is there a square of half the size right beside square i (the orientation square)?
    Seen from the top left corner square it lies towards the top right one (``along``
    the line to square j) or, if j is the bottom left one, square to that line."""
    v = cand[:, :2] - cand[i, :2]
    d = np.hypot(v[:, 0], v[:, 1])
    w = cand[j, :2] - cand[i, :2]
    cos = (v @ w) / np.maximum(d * np.hypot(*w), 1e-6)
    size = cand[:, 2] / cand[i, 2]
    r = d / cand[i, 2]
    return bool(np.any((r > 0.85) & (r < 1.35) & (size > 0.35) & (size < 0.7) & (cand[:, 5] < 1.25)
                       & ((cos > 0.94) if along else (np.abs(cos) < 0.34))))


def _evidence(norm, cand, fours, threes):
    """The sheet could not be read; say why if this is the template sheet all the same.
    ``fours``: layouts of four solid squares that stand free (see _head).
    Ordinary handwriting must not pass for the sheet here: letters, dots, scribbled-out
    words, square bullets and hand-drawn boxes also make dark blobs, on paper that may
    be squared or lined.  So a blob counts as a corner square only if it is not tiny,
    solid dark and four-cornered, and two or three of them are not enough without
    something that only the sheet has: the orientation square, or the grid of boxes."""
    xy, side, level, round_ = cand[:, :2], cand[:, 2], cand[:, 3], cand[:, 5]
    mark = (side >= 12) & (level <= 150) & (round_ < 1.25)

    def alike(idx):
        return bool(mark[list(idx)].all()) and side[list(idx)].max() < 1.6 * side[list(idx)].min()
    for (i, j, k, l) in fours:
        if not alike((i, j, k, l)):
            continue
        p = [xy[t] for t in (i, j, k, l)]
        s = float(side[[i, j, k, l]].mean())
        if (min(_clear(norm, p[1], p[2], s), _clear(norm, p[3], p[0], s)) > 0.92
                and min(_clear(norm, p[0], p[1], s), _clear(norm, p[2], p[3], s)) > 0.65):
            return ExtractError(_NO_ORIENT)
    for (i, j, k) in threes:                             # i-j is a short edge of the sheet, j-k a long one
        s = float(side[[i, j, k]].mean())
        if (not alike((i, j, k)) or _clear(norm, xy[j], xy[k], s) < 0.94 or _clear(norm, xy[i], xy[j], s) < 0.7):
            continue                                     # the sheet's margins between its corner squares are empty
        if (_companion(cand, j, i, True) or _companion(cand, i, j, True) or _companion(cand, k, j, False)
                or _grid_beside(norm, xy[j], xy[k])):
            fourth = xy[i] + xy[k] - xy[j]
            inside = 0 <= fourth[0] < norm.shape[1] and 0 <= fourth[1] < norm.shape[0]
            return ExtractError(_THREE.format(where="covered, in deep shadow or washed out by glare" if inside
                                              else "outside the picture"))
    # Two corner squares on one edge of the sheet, with the orientation square or the grid of boxes beside them.
    n = len(cand)
    for i in range(n):
        for j in range(i + 1, n):
            if not alike((i, j)):
                continue
            s = float(np.sqrt(side[i] * side[j]))
            r = float(np.hypot(*(xy[i] - xy[j]))) / s
            is_long, is_short = 0.8 * _LONG < r < 1.2 * _LONG, 0.8 * _SHORT < r < 1.2 * _SHORT
            if not (is_long or is_short) or _clear(norm, xy[i], xy[j], s) < (0.94 if is_long and not is_short else 0.7):
                continue
            if ((is_short and (_companion(cand, i, j, True) or _companion(cand, j, i, True)))
                    or (is_long and (_companion(cand, i, j, False) or _companion(cand, j, i, False)
                                     or _grid_beside(norm, xy[i], xy[j])))):
                return ExtractError(_TWO)
    return None


def _locate(grey):
    """Find the sheet.  Returns (corner square centres TL, TR, BR, BL in pixels of
    ``grey``, page number).  Raises _NotTemplate, or ExtractError if the sheet is
    there but cannot be read."""
    h, w = grey.shape
    f = min(2.0, _WORK / max(h, w))
    work = grey if abs(f - 1) < 0.05 else cv2.resize(
        grey, (int(round(w * f)), int(round(h * f))), interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_CUBIC)
    f = work.shape[1] / w
    norm = _flatten(cv2.GaussianBlur(work, (0, 0), 0.8), 100)
    why = None
    for level in (_DARK, 208):                           # second look: low toner, glare on a square
        cand = _squares(norm, level)
        fours, threes = _layouts(cand)
        best, free, reads = None, [], []
        for (i, j, k, l) in fours:
            for order in ((i, j, k, l), (k, l, i, j), (j, i, l, k), (l, k, j, i)):    # turned, and mirrored
                res = _head(norm, cand[list(order), :2])
                if res is None:
                    continue
                if (i, j, k, l) not in free:
                    free.append((i, j, k, l))
                rank = (res[1], res[1] and res[2] is not None, res[0])
                if best is None or rank > best[0]:
                    best = (rank, order, res)
                if rank[1]:
                    reads.append((_size_fit(cand, order), order, res))
        if reads:
            # More than one placing can read when a dark blob lies near a corner of the sheet (a knot in
            # the desk, a coin, a punch hole).  The squares of the true placing have the sizes that the
            # placing itself predicts; where that leaves a doubt, the printed grid decides.
            least = min(r[0] for r in reads)
            close = [r for r in reads if r[0] <= least + 0.03]
            fit, order, res = max(close, key=lambda r: (round(_grid_fit(norm, cand[list(r[1]), :2]), 1)
                                                        if len(close) > 1 else 0.0, r[2][0]))
            if fit <= _SIZE_FIT:
                pts = np.array([_refine(grey, cand[t, :2] / f, cand[t, 2] / f) for t in order])
                return pts, res[2]
            # Four dark blobs where the corner squares could be, but not of the right sizes: one of
            # them is something else, and the corner square it stands in for cannot be seen.
            if why is None or level == _DARK:
                why = ExtractError(_THREE.format(where="covered, in deep shadow or washed out by glare"))
            continue
        if level == _DARK:
            why = ExtractError(_NO_PAGE) if best is not None and best[2][1] else _evidence(norm, cand, free, threes)
        elif why is None and best is not None and best[2][1]:
            why = ExtractError(_NO_PAGE)
    raise why if why is not None else _NotTemplate(_NOT_TEMPLATE)


def _rectify(img):
    """Warp a template picture flat.  Returns (sheet, page number, H): the sheet as
    grey with paper = 255 at SCALE pixels per point, and the 3x3 matrix that takes
    pixels of ``img`` to pixels of the sheet."""
    grey, shrink = _grey(img)
    pts, page_no = _locate(grey)
    across = T.MARK_CENTRES[1][0] - T.MARK_CENTRES[0][0]
    per_pt = (np.hypot(*(pts[1] - pts[0])) + np.hypot(*(pts[2] - pts[3]))) / (2 * across)     # picture pixels per point
    if per_pt < 0.42:
        raise ExtractError(_TOO_SMALL)
    dst = np.float32(T.MARK_CENTRES) * SCALE
    M = cv2.getPerspectiveTransform(np.float32(pts), dst).astype(np.float64)
    size = (int(T.PAGE_W * SCALE), int(T.PAGE_H * SCALE))
    if per_pt > SCALE * 1.3:                             # much finer than needed: soften, then sample
        grey = cv2.GaussianBlur(grey, (0, 0), 0.45 * per_pt / SCALE)
    sheet = cv2.warpPerspective(grey, M, size, flags=cv2.INTER_CUBIC if per_pt < SCALE / 1.5 else cv2.INTER_LINEAR,
                                borderMode=cv2.BORDER_REPLICATE)
    sheet = _flatten(sheet, 20 * SCALE)
    return sheet, page_no, M @ np.diag([shrink, shrink, 1.0])


def rectify_template(img):
    """Warp a template photo to canonical geometry; returns (grey, page_no)."""
    try:
        sheet, page_no, _ = _rectify(img)
    except ExtractError:
        raise
    except Exception:
        raise ExtractError(_NOT_TEMPLATE) from None
    return sheet, page_no


def _dip(prof, least=4.0):
    """A printed line crossing a brightness profile: (position, depth) or None."""
    base = float(np.percentile(prof, 80))
    i = int(np.argmin(prof))
    depth = base - float(prof[i])
    if depth < least or i < 2 or i > len(prof) - 3:
        return None
    if np.count_nonzero(prof < base - 0.5 * depth) > max(3 * SCALE, 0.4 * len(prof)):
        return None                                      # broad: not a thin printed line
    lo, hi = max(0, i - 3), min(len(prof), i + 4)
    wgt = np.clip(base - 0.5 * depth - prof[lo:hi], 0, None) + 1e-3
    return float((np.arange(lo, hi) * wgt).sum() / wgt.sum()), depth


def _smooth(off, found):
    """Fill gaps and tame outliers in a field of measured line offsets."""
    if found.mean() < 0.25:                              # lines not visible (a black-and-white scan): trust the corners
        return np.zeros_like(off)
    out = off.copy()
    R, C = off.shape
    overall = float(np.median(off[found]))
    for r in range(R):
        for c in range(C):
            near = off[max(0, r - 1):r + 2, max(0, c - 1):c + 2][found[max(0, r - 1):r + 2, max(0, c - 1):c + 2]]
            ref = float(np.median(near)) if len(near) >= 2 else overall
            if not found[r, c] or abs(off[r, c] - ref) > 1.5 * SCALE:
                out[r, c] = ref
    return out


def _lines(sheet):
    """Where the printed box borders really are, as offsets in pixels from where
    they should be: (dy, seen_h, dx, seen_v) with dy[r, c] for the border above row
    r in column c and dx[r, c] for the border left of column c in row r."""
    S = SCALE
    m = int(4 * S)
    k = int(6 * S) | 1
    bh, bv = cv2.blur(sheet, (k, 1)), cv2.blur(sheet, (1, k))
    dy, sh = np.zeros((T.ROWS + 1, T.COLS)), np.zeros((T.ROWS + 1, T.COLS), bool)
    dx, sv = np.zeros((T.ROWS, T.COLS + 1)), np.zeros((T.ROWS, T.COLS + 1), bool)
    def across(r, c, off=0.0):                           # the border above row r in column c, looked for near off
        y = int(round((T.GRID_Y0 + r * T.CELL_H) * S + off))
        x0 = int(round((T.GRID_X0 + c * T.CELL_W) * S))
        hit = _dip(np.median(bh[y - m:y + m + 1, x0 + int(13 * S):x0 + int((T.CELL_W - 5) * S):4], axis=1))
        return None if hit is None else y + hit[0] - m - (T.GRID_Y0 + r * T.CELL_H) * S

    def down(r, c, off=0.0):                             # the border left of column c in row r
        x = int(round((T.GRID_X0 + c * T.CELL_W) * S + off))
        y0 = int(round((T.GRID_Y0 + r * T.CELL_H) * S))
        hit = _dip(np.median(bv[y0 + int(15 * S):y0 + int((T.CELL_H - 5) * S):4, x - m:x + m + 1], axis=0))
        return None if hit is None else x + hit[0] - m - (T.GRID_X0 + c * T.CELL_W) * S

    for probe, off, seen in ((across, dy, sh), (down, dx, sv)):
        R, C = off.shape
        for r in range(R):
            for c in range(C):
                hit = probe(r, c)
                if hit is not None:
                    off[r, c], seen[r, c] = hit, True
        # On a sheet that is not flat the borders drift further out than that: follow them from
        # the borders already found next to them, a few steps (never as far as the next printed line).
        for _ in range(4 if seen.mean() >= 0.25 else 0):
            new = []
            for r, c in zip(*np.nonzero(~seen)):
                rs, cs = slice(max(0, r - 1), r + 2), slice(max(0, c - 1), c + 2)
                if seen[rs, cs].sum() < 2:
                    continue
                near = float(np.median(off[rs, cs][seen[rs, cs]]))
                if abs(near) < 1.5 * S or abs(near) > 10 * S:
                    continue
                hit = probe(r, c, near)
                if hit is not None and abs(hit - near) <= 3 * S:
                    new.append((r, c, hit))
            for r, c, hit in new:
                off[r, c], seen[r, c] = hit, True
            if not new:
                break
    return _smooth(dy, sh), sh, _smooth(dx, sv), sv


def _edge_width(sheet):
    """How soft the picture is: width in points of the edges of the corner squares."""
    widths = []
    half = int(T.MARK * SCALE)
    for cx, cy in T.MARK_CENTRES:
        x, y = int(cx * SCALE), int(cy * SCALE)
        for prof in (sheet[y - 3:y + 4, x - half:x + half + 1].mean(axis=0),
                     sheet[y - half:y + half + 1, x - 3:x + 4].mean(axis=1)):
            lo, hi = float(prof[half - 8:half + 9].mean()), float(max(prof[:6].mean(), prof[-6:].mean()))
            if hi - lo < 40:
                continue
            steep = np.count_nonzero((prof > lo + 0.25 * (hi - lo)) & (prof < lo + 0.75 * (hi - lo)))
            widths.append(steep / 2 / SCALE)             # two edges on each profile
    return float(np.median(widths)) if widths else 0.0


def _clean(alpha, min_area, edge, label=(0, 0)):
    """Drop specks, slivers lying along the rim of the box (border remains) and
    whatever lies wholly inside the top left corner of ``label`` (rows, columns): the
    printed label.  A pen stroke that passes through that corner is kept whole."""
    n, lab, st, _ = cv2.connectedComponentsWithStats((alpha > 100).astype(np.uint8), 8)
    H, W = alpha.shape
    x, y, w, h, a = st.T
    keep = a >= min_area
    keep &= ~(((y + h <= edge) | (y >= H - edge)) & (w > 3 * h))
    keep &= ~(((x + w <= edge) | (x >= W - edge)) & (h > 3 * w))
    keep &= ~((y + h <= label[0]) & (x + w <= label[1]))
    keep[0] = False
    near = cv2.dilate(keep[lab].astype(np.uint8), np.ones((3, 3), np.uint8)) > 0     # keep the soft edge of strokes
    return np.where(near, alpha, 0).astype(np.uint8)


def _cells(sheet, page_no):
    """Cut the glyphs out of a flat sheet.  Returns a list of (cell index, char,
    mask, baseline row, left, top); left / top are sheet pixels relative to where
    the box is printed."""
    S = SCALE
    chars = T.page_chars(page_no)
    dy, sh, dx, sv = _lines(sheet)
    # The grid must agree with the page number: the last sheet has fewer boxes.
    # (The rows that every sheet has tell whether the printed grid can be seen at all.)
    rows_used = -(-len(chars) // T.COLS)
    grid_seen = sh[1:-(-len(T.page_chars(T.n_pages() - 1)) // T.COLS)].mean() > 0.5
    if grid_seen:
        tail = sh[8:].mean()
        if (rows_used <= 7 and tail > 0.5) or (rows_used == T.ROWS and tail < 0.1):
            raise ExtractError(_NO_PAGE)
    boxes = list(enumerate(chars))
    if grid_seen:
        # Where the grid can be seen, the borders of the boxes are followed away from their place.
        # If many are missing and the others are already far out, or borders are lost just where
        # those around them have drifted, the sheet is curled: the boxes would be cut in the
        # wrong place, through the writing.
        edges = [(sh, dy, k // T.COLS + a, k % T.COLS) for k, _ in boxes for a in (0, 1)]
        edges += [(sv, dx, k // T.COLS, k % T.COLS + a) for k, _ in boxes for a in (0, 1)]
        at = np.array([seen[r, c] for seen, _, r, c in edges])
        adrift = sum(1 for seen, off, r, c in edges if not seen[r, c] and abs(off[r, c]) >= 2.5 * S)
        far = max(float(np.abs(dy[sh]).max()) if sh.any() else 0.0, float(np.abs(dx[sv]).max()) if sv.any() else 0.0)
        if (at.mean() < 0.72 and far >= 2.5 * S) or adrift >= 8:
            raise ExtractError(_NOT_FLAT)
    if not grid_seen and len(chars) < T.PER_PAGE:
        # The grid cannot confirm that this is the last sheet (a black-and-white scan, a faint
        # print): then writing where the last sheet has no boxes must give a wrong page number away.
        boxes += [(k, None) for k in range(len(chars), T.PER_PAGE)]
    bh = cv2.blur(sheet, (int(6 * S) | 1, 1))
    crops = []
    for k, ch in boxes:
        r, c = divmod(k, T.COLS)
        X0, Y0 = (T.GRID_X0 + c * T.CELL_W) * S, (T.GRID_Y0 + r * T.CELL_H) * S
        top, bot = Y0 + dy[r, c], Y0 + T.CELL_H * S + dy[r + 1, c]
        left, right = X0 + dx[r, c], X0 + T.CELL_W * S + dx[r, c + 1]
        t = int(np.ceil(top + (1.3 if sh[r, c] else 2.5) * S))
        b = int(np.floor(bot - (1.3 if sh[r + 1, c] else 2.5) * S))
        l = int(np.ceil(left + (1.3 if sv[r, c] else 2.5) * S))
        rr = int(np.floor(right - (1.3 if sv[r, c + 1] else 2.5) * S))
        cell = sheet[t:b, l:rr].astype(np.float32)
        for axis in (1, 0):                              # a thin line right across the box is a fold in the paper
            q = np.percentile(cell[:, ::2] if axis else cell[::2], 85, axis=axis)       # or a printed line, not writing
            line = (q < 244) & (q > 120)
            if line.any() and line.mean() < 0.2:
                if axis:
                    cell[line] *= (255 / q[line])[:, None]
                else:
                    cell[:, line] *= (255 / q[line])[None, :]
        label = (max(0, int(top + T.LABEL_H * S) - t), max(0, int(left + T.LABEL_W * S) - l))     # printed label: see _clean
        base_y = top + T.BASELINE_FRAC * (bot - top)
        g0, g1 = max(0, int(left + 3 * S) - l - 2), int(right - 3 * S) - l + 2
        for frac in (T.BASELINE_FRAC, T.XHEIGHT_FRAC):   # divide the printed guide lines out
            gy = top + frac * (bot - top)
            ra, rb = int(gy - 2 * S) - t, int(gy + 2 * S) - t + 1
            prof = np.median(bh[t + ra:t + rb, l + g0:l + g1:3], axis=1).astype(np.float32)
            base = max(float(prof[0]), float(prof[-1]), 1.0)
            hit = _dip(prof)
            if hit is None:
                continue
            if frac == T.BASELINE_FRAC:
                base_y = t + ra + hit[0]
            cell[ra:rb, g0:g1] /= np.clip(prof / base, 0.72, 1.0)[:, None]      # darker than a printed line: pen
        np.clip(cell, 0, 255, out=cell)
        free = np.ones(cell.shape, bool)                 # where nothing is printed: only writing can be dark here
        e = int(2.5 * S)
        free[:e] = free[-e:] = False
        free[:, :e] = free[:, -e:] = False
        free[:max(0, int(top + (T.LABEL_H + 2) * S) - t), :max(0, int(left + (T.LABEL_W + 2) * S) - l)] = False
        for frac in (T.BASELINE_FRAC, T.XHEIGHT_FRAC):
            gy = top + frac * (bot - top) - t
            free[max(0, int(gy - 2.5 * S)):int(gy + 2.5 * S) + 1] = False
        crops.append((k, ch, cell, t, l, base_y, Y0 - top, X0 - left, free, label))
    if not crops:
        return []
    # How dark is the pen?  Coherent darker shapes in the softened boxes are writing
    # (the rows of the printed guide lines are left out of this).
    softs = [cv2.GaussianBlur(cr[2], (0, 0), 0.5 * S) for cr in crops]
    sample = np.concatenate([sf[cr[8]][::7] for cr, sf in zip(crops, softs)])
    paper = float(np.median(sample))
    grain = 1.4826 * float(np.median(np.abs(sample - paper)))
    raw = np.concatenate([cr[2][::3, ::3].ravel() for cr in crops])
    noise = 1.4826 * float(np.median(np.abs(raw - np.median(raw))))
    cores = {}
    for cr, soft in zip(crops, softs):
        faint = ((soft < paper - max(5 * grain, 7.0)) & cr[8]).astype(np.uint8)
        n, lab, st, _ = cv2.connectedComponentsWithStats(faint, 8)
        big = np.nonzero(st[1:, cv2.CC_STAT_AREA] >= 5 * S * S)[0] + 1
        if len(big):
            cores[cr[0]] = float(np.percentile(cr[2][np.isin(lab, big)], 5))
    strong = [c for c in cores.values() if c <= 205]
    typical = float(np.median(strong)) if strong else 0.0
    if len(cores) >= 4 and (not strong or (len(strong) < 0.4 * len(cores) and typical > 170)):
        # written, but hardly darker than the printed lines: a faint pen, or a blurred picture
        raise ExtractError(_BLURRED if _edge_width(sheet) > 1.1 else _TOO_FAINT)
    cap = max(INK_LIGHT, min(228.0, 255 - 4.5 * noise))

    def levels(core):                                    # the ink threshold follows the pen
        light = float(np.clip(255 - 0.42 * (255 - core), INK_LIGHT, cap))
        return light, float(np.clip(255 - 0.85 * (255 - core), INK_DARK, light - 25))
    out, beyond = [], 0
    for k, ch, cell, t, l, base_y, oy, ox, _, label in crops:
        light, dark = levels(min(cores.get(k, typical), typical + 15, 205.0))
        alpha = (np.clip((light - cell) / (light - dark), 0, 1) * 255).astype(np.uint8)
        alpha = _clean(alpha, int(1.0 * S * S), int(1.5 * S), label)
        if np.count_nonzero(alpha > 100) < 1.4 * S * S:
            continue
        if ch is None:                                   # writing where this sheet should have no box
            beyond += 1
            continue
        ys, xs = np.nonzero(alpha > 30)
        y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
        out.append((k, ch, alpha[y0:y1, x0:x1], float(base_y - (t + y0)), float(l + x0 + ox), float(t + y0 + oy)))
    if beyond >= 2:
        raise ExtractError(_NO_PAGE)
    return out


def extract_template(img):
    """Return (page_no, [(char, mask, baseline_row)]) for one template photo.
    Raises ExtractError, worded for the person who took the picture."""
    try:
        sheet, page_no, _ = _rectify(img)
        cells = _cells(sheet, page_no)
    except ExtractError:
        raise
    except Exception:
        raise ExtractError(_BROKEN) from None
    if not cells:
        raise ExtractError(_EMPTY)
    return page_no, [(ch, mask, base) for _, ch, mask, base, _, _ in cells]


def read_page(img):
    """What an uploaded image (BGR numpy array) is.
    Returns ("template", page_no, glyphs)  -- a template page that was read; page_no and glyphs exactly as
                                              extract_template returns them
         or ("unreadable", message)        -- it IS a photo/scan of the template, but it cannot be read;
                                              message tells the user what to change
         or ("other", None)                -- not the template: ordinary handwriting or anything else
    Never raises."""
    try:
        sheet, page_no, _ = _rectify(img)
    except _NotTemplate:
        return ("other", None)
    except ExtractError as exc:
        return ("unreadable", str(exc))
    except Exception:
        return ("other", None)
    try:
        cells = _cells(sheet, page_no)
    except ExtractError as exc:
        return ("unreadable", str(exc))
    except Exception:
        return ("unreadable", _BROKEN)
    if not cells:
        return ("unreadable", _EMPTY)
    return ("template", page_no, [(ch, mask, base) for _, ch, mask, base, _, _ in cells])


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
