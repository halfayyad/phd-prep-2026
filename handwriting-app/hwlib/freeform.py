"""Ordinary handwriting (any page that is not the template): cut it into
separate characters, which the user then labels.

The page may be a scan, a phone photo with the desk around it, or a tablet
export; plain, ruled or squared; written in pen or pencil, dark on light or
light on dark.  Printed lines are taken out before the writing is cut up, so
they neither show up as pieces nor join the characters standing on them.
"""
import os
import shutil

import numpy as np
import cv2

from .charset import ON_BASELINE
from .imageops import ExtractError, ink_alpha, normalise
from .profile import px_per_em

MAX_SIDE = 2600            # the page is worked on at this size at most
MAX_PIECES = 4000          # more separate marks than this is texture or noise, not handwriting
                           # (a page of 5 mm squares with small writing on every line has about 3000)
_STRONG, _WEAK = 100, 40   # ink_alpha levels: certain ink / faint ink that continues a stroke

_NOTHING = ("No handwriting was found in this picture. If the writing is very faint (light "
            "pencil), go over it with a pen or take the picture in better light, and check that "
            "the page fills most of the picture.")


def segment_freeform(img):
    """Split a free-form handwriting sample into glyph candidates.

    ``img`` is a BGR image.  Returns a list of dicts, in reading order, with
    ``box`` ([x0, y0, x1, y1] in the working image: the input, cropped to the
    sheet of paper when the picture shows more than that, scaled down to at
    most 2600 pixels on its long side, and turned upright when the writing
    was at an angle), ``line`` (text line number, counted
    from the top), ``mask`` (uint8, 255 = ink, cropped to the box) and
    ``suggestion`` (a guessed character, or "").

    Raises ExtractError, worded for the person who uploaded the picture, when
    no usable handwriting is found.
    """
    try:
        grey, glyphs, _ = _segment(img)
    except ExtractError:
        raise
    except MemoryError:
        raise ExtractError("This picture is too large for this computer's memory. Save a smaller "
                           "copy of it and upload that.") from None
    except Exception:
        raise ExtractError("This picture could not be cut into characters. Try a sharper, "
                           "evenly lit photo or a scan of the page, with the page filling most "
                           "of the picture.") from None
    try:
        _suggest_labels(grey, glyphs)
    except Exception:
        pass                           # guesses are optional
    return glyphs


# -- reading the picture -------------------------------------------------

def _as_bgr(img):
    """Any array a caller may hand over as an 8-bit BGR image."""
    if not isinstance(img, np.ndarray) or img.size == 0 or img.ndim not in (2, 3):
        raise ExtractError("No picture was received. Choose the file again.")
    if img.ndim == 3 and img.shape[2] == 1:
        img = img[:, :, 0]
    if img.ndim == 3 and img.shape[2] not in (3, 4):
        raise ExtractError("This picture is in a form the app cannot read. Save it as JPG or PNG "
                           "and upload it again.")
    if img.dtype != np.uint8:
        if img.dtype == np.bool_:
            img = img.astype(np.uint8) * 255
        elif img.dtype.kind == "u" and img.dtype.itemsize == 2:
            img = (img >> 8).astype(np.uint8)
        else:
            f = np.nan_to_num(img.astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)
            if float(f.max()) <= 1.0:
                f = f * 255.0
            img = np.clip(f, 0, 255).astype(np.uint8)
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    elif img.shape[2] == 4:            # transparent parts count as white paper
        a = img[:, :, 3:4].astype(np.float32) / 255.0
        img = (img[:, :, :3].astype(np.float32) * a + 255.0 * (1.0 - a) + 0.5).astype(np.uint8)
    h, w = img.shape[:2]
    if min(h, w) < 20 or max(h, w) < 60:
        raise ExtractError(f"This picture is only {w} x {h} pixels, too small to read handwriting "
                           "from. Upload the original photo or scan.")
    return np.ascontiguousarray(img)


def _is_light_on_dark(bgr):
    """True for light writing on a dark page (a tablet's dark mode, a blackboard)."""
    grey = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    med = float(np.median(grey[::3, ::3]))
    if med >= 110:
        return False
    light = (grey > med + 60).astype(np.uint8)
    share = float(light.mean())
    if not 0.0005 < share < 0.35:
        return False
    k = max(5, int(max(grey.shape) / 170) | 1)
    solid = float(cv2.erode(light, np.ones((k, k), np.uint8)).mean())
    return solid < 0.15 * share        # thin light strokes, not a sheet of paper on a dark desk


def _page_mask(bgr):
    """Where the sheet of paper is, when the picture also shows what it lies on
    (255 = paper).  None when the paper fills the picture or cannot be told
    from its surroundings."""
    H, W = bgr.shape[:2]
    f = 480.0 / max(H, W)
    small = cv2.resize(bgr, None, fx=f, fy=f, interpolation=cv2.INTER_AREA) if f < 1 else bgr
    small = cv2.GaussianBlur(small, (5, 5), 0)
    g = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    sat = small.max(axis=2).astype(np.int16) - small.min(axis=2)
    _, bright = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)

    def biggest(binary, prefer=None):
        n, lab, stats, _ = cv2.connectedComponentsWithStats(binary, 8)
        if n < 2:
            return None
        if prefer is None:
            k = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        else:
            hits = np.bincount(lab[prefer], minlength=n)
            hits[0] = 0
            k = int(np.argmax(hits))
            if hits[k] == 0:
                return None
        cs, _ = cv2.findContours((lab == k).astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        filled = np.zeros(binary.shape, np.uint8)
        cv2.drawContours(filled, cs, -1, 255, -1)
        return filled

    sheet = biggest(bright)
    if sheet is None or sheet.mean() < 0.12 * 255:
        return None
    inside = (sheet > 0) & (bright > 0)
    outside = cv2.dilate(sheet, np.ones((9, 9), np.uint8)) == 0
    if outside.mean() < 0.04 or not inside.any():
        return None
    g_in, g_out = float(np.median(g[inside])), float(np.median(g[outside]))
    s_in, s_out = float(np.median(sat[inside])), float(np.median(sat[outside]))
    if s_out - s_in > 25 and g_out < 0.92 * g_in:          # a coloured surface (wood, cloth)
        paper = (sat < (s_in + s_out) / 2) & (g > 0.3 * g_in)
    elif g_out < 0.55 * g_in:                              # a dark surface
        paper = g > g_out + 0.3 * (g_in - g_out)
    else:
        return None
    paper = cv2.morphologyEx(paper.astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    mask = biggest(paper, prefer=inside)
    if mask is None:
        return None
    r = max(2, int(round(0.012 * max(mask.shape))))
    mask = cv2.erode(mask, np.ones((2 * r + 1, 2 * r + 1), np.uint8))
    if mask.mean() < 0.1 * 255 or mask.mean() > 0.97 * 255:
        return None
    return cv2.resize(mask, (W, H), interpolation=cv2.INTER_NEAREST)


def _flatten(grey):
    """Take out darker areas much wider than a pen stroke: the band that
    normalise() leaves along the edge of a hard shadow (of the phone, of a
    hand), a book's gutter, a highlighter.  Left in, such a band joins every
    character it covers into one large piece, which is then thrown away."""
    k = max(15, int(max(grey.shape) / 70) | 1)
    wide = cv2.morphologyEx(grey, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8))
    if int(wide.min()) >= 250:
        return grey
    out = cv2.divide(grey, wide, scale=255.0)
    return np.where(wide >= 90, out, grey)            # solid dark ink (a blot, a filled shape) stays


def _page_angle(grey):
    """How far the writing is turned, in degrees (positive: the lines run
    downhill to the right), from -30 to 30; 0.0 when the page is straight
    enough or nothing can be told.  People rarely hold the phone square to
    the page, and neither the printed lines nor the text lines can be
    followed on a page that is turned by more than a few degrees."""
    dark = (grey < 200).astype(np.uint8) * 255

    def points(side):
        f = min(1.0, side / float(max(dark.shape)))
        small = cv2.resize(dark, None, fx=f, fy=f, interpolation=cv2.INTER_AREA) if f < 1 else dark
        ys, xs = np.nonzero(small > 60)
        step = max(1, len(ys) // 120000)
        return ys[::step].astype(np.float64), xs[::step].astype(np.float64)

    def score(ys, xs, degrees):
        a = np.deg2rad(degrees)
        p = ys * np.cos(a) - xs * np.sin(a)
        hist = np.bincount((p - p.min()).astype(np.int64)).astype(np.float64)
        return float((hist * hist).sum())

    ys, xs = points(420)
    if len(ys) < 150:
        return 0.0
    coarse = np.arange(-30.0, 30.5, 1.0)
    first = coarse[int(np.argmax([score(ys, xs, a) for a in coarse]))]
    ys, xs = points(1000)
    fine = np.arange(first - 1.2, first + 1.25, 0.1)
    scores = [score(ys, xs, a) for a in fine]
    best = float(fine[int(np.argmax(scores))])
    if abs(best) < 0.6 or abs(best) > 30.0 or max(scores) < 1.15 * score(ys, xs, 0.0):
        return 0.0
    return best


def _turn(img, degrees, fill, flags=cv2.INTER_CUBIC):
    """Turn a picture upright.  Returns it with the 2 x 3 matrix that takes a
    point of the picture as it was to its place in the upright one."""
    h, w = img.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), degrees, 1.0)
    c, s = abs(m[0, 0]), abs(m[0, 1])
    w2, h2 = int(np.ceil(w * c + h * s)), int(np.ceil(w * s + h * c))
    m[0, 2] += (w2 - w) / 2.0
    m[1, 2] += (h2 - h) / 2.0
    out = cv2.warpAffine(img, m, (w2, h2), flags=flags, borderMode=cv2.BORDER_CONSTANT, borderValue=fill)
    return out, m


def _prepare(bgr, page, s=None):
    """The picture as it is worked on: reduced by the factor ``s`` (by default
    to at most MAX_SIDE across), greyscale, paper white and ink dark, lighting
    evened out.  Returns it and the factor."""
    if s is None:
        s = min(1.0, MAX_SIDE / max(bgr.shape[:2]))
    if s < 1:
        bgr = cv2.resize(bgr, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
        if page is not None:
            page = cv2.resize(page, (bgr.shape[1], bgr.shape[0]), interpolation=cv2.INTER_NEAREST)
    if _is_light_on_dark(bgr):
        bgr = 255 - bgr                               # read it as dark ink on a light page
    # Darkness of each pixel: mostly its brightness, partly its weakest colour
    # channel, so that light-coloured ink (orange, pink, turquoise) still counts as ink.
    low = cv2.min(cv2.min(bgr[:, :, 0], bgr[:, :, 1]), bgr[:, :, 2])
    mix = cv2.addWeighted(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY), 0.7, low, 0.3, 0)
    grey = normalise(cv2.merge([mix, mix, mix]), max_side=max(mix.shape))
    if page is not None:
        grey[page == 0] = 255                         # the desk is not part of the sample
    return _flatten(grey), s


def _ink_level(grey):
    """Grey level of the darkest part of the strokes and of a typical stroke
    pixel (None if there is no ink)."""
    vals = grey[grey < 190]
    if vals.size < 40:
        return None
    dark, usual = np.percentile(vals[::max(1, vals.size // 200000)], [15, 50])
    return float(dark), float(usual)


# -- printed lines ---------------------------------------------------------

def _run_thin(binary, t):
    """Pixels of ``binary`` whose vertical run of ink is at most ``t`` long."""
    tall = cv2.morphologyEx(binary, cv2.MORPH_OPEN, np.ones((t + 1, 1), np.uint8))
    return binary & (1 - tall)


def _find_lines(sens, t0, min_extent):
    """Long, nearly horizontal printed lines in a binary image.

    Returns a list of (xs, ys, thickness): the line's course as a polyline
    from the left edge to the right edge of the image."""
    h, w = sens.shape
    thin = _run_thin(sens, t0)
    seg = cv2.morphologyEx(thin, cv2.MORPH_CLOSE, np.ones((1, 17), np.uint8))     # bridge crossing strokes
    seg = cv2.dilate(seg, np.ones((5, 1), np.uint8))                              # tolerate a slope
    seg = cv2.morphologyEx(seg, cv2.MORPH_OPEN, np.ones((1, 41), np.uint8))
    n, lab, stats, _ = cv2.connectedComponentsWithStats(seg, 8)
    if n < 2:
        return []
    wid, hei = stats[:, cv2.CC_STAT_WIDTH], stats[:, cv2.CC_STAT_HEIGHT]
    good = (wid >= 45) & (hei <= 0.2 * wid + 14)
    good[0] = False
    if not good.any() or n > 60000:
        return []
    ys, xs = np.nonzero(seg)
    ids = lab[ys, xs]
    keep = good[ids]
    ys, xs, ids = ys[keep].astype(np.float64), xs[keep].astype(np.float64), ids[keep]
    cnt = np.bincount(ids, minlength=n).astype(np.float64)
    sx, sy = np.bincount(ids, xs, n), np.bincount(ids, ys, n)
    sxx, sxy = np.bincount(ids, xs * xs, n), np.bincount(ids, xs * ys, n)
    idx = np.nonzero(good)[0]
    den = cnt[idx] * sxx[idx] - sx[idx] ** 2
    slope = (cnt[idx] * sxy[idx] - sx[idx] * sy[idx]) / np.maximum(den, 1e-9)
    icpt = (sy[idx] - slope * sx[idx]) / cnt[idx]
    x0 = stats[idx, cv2.CC_STAT_LEFT].astype(np.float64)
    x1 = x0 + wid[idx] - 1
    y0, y1 = slope * x0 + icpt, slope * x1 + icpt
    xm = (x0 + x1) / 2.0
    ym = slope * xm + icpt
    length = x1 - x0
    thick = np.clip(cnt[idx] / wid[idx] - 4.0, 1.0, float(t0))
    used = np.zeros(len(idx), bool)
    lines = []
    for s in np.argsort(-length):
        if used[s] or length[s] < 90:
            continue
        chain = [s]
        used[s] = True
        me, weight = slope[s], length[s]           # the chain's direction, weighted by length
        for direction in (1, -1):                  # grow the chain to the right, then to the left
            xe, ye = (x1[s], y1[s]) if direction > 0 else (x0[s], y0[s])
            while True:
                gap = (x0 - xe) if direction > 0 else (xe - x1)
                dx = xm - xe
                dev = np.abs(ym - (ye + me * dx))
                ok = (~used) & (gap > -25) & (gap < 0.9 * w) & (dev <= np.minimum(3.5 + 0.02 * np.abs(dx), 12.0))
                cand = np.nonzero(ok)[0]
                if not len(cand):
                    break
                j = cand[np.argmin(gap[cand])]
                used[j] = True
                chain.append(j)
                me = (me * weight + slope[j] * length[j]) / (weight + length[j])
                weight += length[j]
                xe = x1[j] if direction > 0 else x0[j]
                ye = ym[j] + me * (xe - xm[j])
        chain = sorted(chain, key=lambda j: x0[j])
        xa, xb = x0[chain[0]], x1[chain[-1]]
        if xb - xa < min_extent:
            continue
        # the line's course: long parts as measured, short ones by their middle and the common direction
        px, py = [], []
        for j in chain:
            mj = slope[j] if length[j] >= 150 else me
            px += [x0[j], x1[j]]
            py += [ym[j] + mj * (x0[j] - xm[j]), ym[j] + mj * (x1[j] - xm[j])]
        px, py = np.array(px), np.array(py)
        order = np.argsort(px, kind="stable")
        px, py = px[order], py[order]
        t = float(np.median(thick[chain]))
        if not _drawn_through(sens, px, py, xa, xb, t):
            continue
        lines.append((px, py, t, [(x0[j], x1[j], py_a, py_b) for j, py_a, py_b in
                                  ((j, ym[j] + me * (x0[j] - xm[j]), ym[j] + me * (x1[j] - xm[j])) for j in chain)], me))
    return _complete_ruling(sens, _extend_lines(lines, w), min_extent)


def _extend_lines(lines, w):
    """Continue each line to both edges of the image.  Where a line was only
    seen along part of its length, it follows the nearest line that was seen
    further (the lines of a ruling run side by side); otherwise it goes
    straight on."""
    done = []
    for px, py, t, parts, me in sorted(lines, key=lambda ln: ln[0][0] - ln[0][-1]):      # longest first
        xa, xb = px[0], px[-1]
        ya, yb = py[0], py[-1]
        guide = None
        if done and (xa > 40 or xb < w - 41):
            at = (xa + xb) / 2.0
            here = float(np.interp(at, px, py))
            near = min(done, key=lambda d: abs(float(np.interp(at, d[0], d[1])) - here))
            if near[5][0] <= xa - 100 or near[5][1] >= xb + 100 or (near[5][0] <= xa and near[5][1] >= xb):
                guide = near
        left_x, right_x = np.linspace(0.0, xa, 6)[:-1], np.linspace(xb, w - 1.0, 6)[1:]
        if guide is not None:
            left_y = ya + np.interp(left_x, guide[0], guide[1]) - float(np.interp(xa, guide[0], guide[1]))
            right_y = yb + np.interp(right_x, guide[0], guide[1]) - float(np.interp(xb, guide[0], guide[1]))
        else:
            left_y, right_y = ya + me * (left_x - xa), yb + me * (right_x - xb)
        gx = np.concatenate([left_x, px, right_x])
        gy = np.concatenate([left_y, py, right_y])
        keep = np.r_[True, np.diff(gx) > 0]
        done.append((gx[keep], gy[keep], t, parts, me, (xa, xb)))
    return [d[:4] for d in done]


def _drawn_through(sens, px, py, xa, xb, t):
    """Is there ink along the whole course (px, py) between columns xa and xb?
    A printed line is unbroken; a row of dashes or underlined words is not."""
    h, w = sens.shape
    cols = np.arange(max(0, int(xa)), min(w - 1, int(xb)) + 1)
    if len(cols) < 2:
        return False
    yc = np.round(np.interp(cols, px, py)).astype(np.int64)
    r = int(np.ceil(t / 2)) + 2
    hit = np.zeros(len(cols), bool)
    for d in range(-r, r + 1):
        hit |= sens[np.clip(yc + d, 0, h - 1), cols] > 0
    hit &= (yc >= 0) & (yc < h)
    gaps = np.flatnonzero(np.diff(np.r_[1, hit.astype(np.int8), 1]))      # runs of missing ink
    longest = int((gaps[1::2] - gaps[::2]).max()) if len(gaps) else 0
    return hit.mean() >= 0.95 and longest <= 15


def _complete_ruling(sens, lines, min_extent):
    """Ruled and squared paper has evenly spaced lines.  A line with writing
    all along it leaves too little of itself free to be found directly, so
    look for it where the spacing of its neighbours says it must be."""
    h, w = sens.shape
    if len(lines) < 3:
        return lines
    grid = np.linspace(0, w - 1, 9)
    ys = np.array([np.interp(grid, ln[0], ln[1]) for ln in lines])       # each line's height at 9 columns
    order = np.argsort(ys[:, 4])
    ys, lines = ys[order], [lines[i] for i in order]
    step = np.diff(ys[:, 4])
    pitch = float(np.median(step))
    if pitch < 8:
        return lines
    t = float(np.median([ln[2] for ln in lines]))
    spans = [(ln[3][0][0], ln[3][-1][1]) for ln in lines]
    xa, xb = float(np.median([a for a, _ in spans])), float(np.median([b for _, b in spans]))
    found = []

    def attempt(course):
        if course[4] < 0 or course[4] > h - 1:
            return False
        if _drawn_through(sens, grid, course, xa, xb, t):
            found.append((grid.copy(), course, t, [(xa, xb, float(np.interp(xa, grid, course)),
                                                    float(np.interp(xb, grid, course)))]))
            return True
        return False

    for k in range(len(lines) - 1):                 # gaps of two or more spacings between neighbours
        n = int(round(step[k] / pitch))
        if 2 <= n <= 12 and abs(step[k] / n - pitch) < 0.2 * pitch:
            for q in range(1, n):
                attempt(ys[k] + (ys[k + 1] - ys[k]) * (q / float(n)))
    if len(lines) >= 4:                             # and onwards beyond the first and the last
        for edge, nxt, sign in ((ys[0], ys[1], -1.0), (ys[-1], ys[-2], 1.0)):
            course, delta = edge.copy(), edge - nxt
            for _ in range(60):
                course = course + delta
                if abs(float(np.median(delta))) < 0.5 * pitch or not attempt(course):
                    break
    return lines + found


def _erase_lines(binary, faint, grey, lines, t0):
    """Take printed lines out of ``binary`` (in place); strokes crossing or
    resting on a line stay.  ``faint`` is the image of everything at least
    faintly dark, in which a line shows at its full thickness.  Returns the
    mask of erased pixels."""
    h, w = binary.shape
    if not lines:
        return None
    marks = []
    for gx, gy, t, parts in lines:
        # how dark and how thick the printed line itself is, where nothing is written on it
        levels, runs = [], []
        r = int(np.ceil(t / 2)) + 2
        for xa, xb, ya, yb in parts[:12]:
            cols = np.linspace(xa + 3, xb - 3, 25)
            rows = np.clip(np.round(ya + (yb - ya) * (cols - xa) / max(xb - xa, 1.0)), r, h - 1 - r).astype(np.int64)
            cols = np.clip(cols, 0, w - 1).astype(np.int64)
            levels.append(grey[rows, cols])
            runs.append(sum(faint[rows + d, cols].astype(np.int32) for d in range(-r, r + 1)))
        level = float(np.median(np.concatenate(levels))) if levels else 0.0
        # its thickness at most places (not the 90th percentile: on squared paper one sample in
        # ten falls on a crossing line, which made the line look three times as thick as it is)
        run = float(np.percentile(np.concatenate(runs), 70)) if runs else 0.0
        marks.append((level, run))
    present = [run for _, run in marks if run >= 1]
    if not present:
        return None                                # the lines are too faint to count as ink anywhere
    t_cut = int(min(t0 + 2, round(float(np.percentile(present, 75))) + 1))
    thin = _run_thin(binary, t_cut)
    limit = np.zeros((h, w), np.uint8)
    for (gx, gy, t, parts), (level, run) in zip(lines, marks):
        pts = np.stack([gx, gy], axis=1)
        # ink clearly darker than the printed line is kept even where it runs along it
        cv2.polylines(limit, [np.round(pts * 8).astype(np.int32)], False, int(np.clip(level - 30, 1, 255)),
                      int(round(max(run, 1.0))) + 4, cv2.LINE_8, 3)
    gone = (thin > 0) & (limit > 0) & (grey >= limit)
    binary[gone] = 0
    return gone


def _remove_printed_lines(binary, faint, sens, grey):
    """Ruling, squares and margin lines: find them in the sensitive image
    ``sens`` and erase them from ``binary``.  Returns the erased pixels."""
    h, w = binary.shape
    t0 = int(np.clip(round(max(h, w) / 290.0), 3, 9))
    gone = np.zeros((h, w), bool)
    rows = _find_lines(sens, t0, max(0.4 * w, 250))
    g = _erase_lines(binary, faint, grey, rows, t0)
    if g is not None:
        gone |= g
    cols = _find_lines(np.ascontiguousarray(sens.T), t0, max(0.4 * h, 250))
    if cols:
        bt = np.ascontiguousarray(binary.T)
        g = _erase_lines(bt, np.ascontiguousarray(faint.T), np.ascontiguousarray(grey.T), cols, t0)
        if g is not None:
            binary[:] = bt.T
            gone |= g.T
    return gone, len(rows), len(cols)


def _cut_missed_lines(binary, where):
    """Erase from ``binary`` (in place) the long, thin, nearly straight runs of
    ink inside the pieces marked in ``where``: printed lines that tie a whole
    line of writing, or a whole squared page, into one piece.  Returns the
    erased pixels, or None when there are none."""
    h, w = binary.shape
    span = max(45, int(max(h, w) / 40) | 1)
    gone = np.zeros((h, w), bool)

    def short_runs(img, t):
        """Pixels whose vertical run of ink is at most ``t`` long, exactly."""
        k = np.ones((t + 1, 1), np.uint8)
        return img & (1 - cv2.dilate(cv2.erode(img, k, anchor=(0, 0)), k, anchor=(0, t)))

    for flip in (False, True):
        part = np.ascontiguousarray(where.T if flip else where)
        # the line's thickness: the most common height of a run of ink
        upto = [int(short_runs(part, t).sum()) for t in range(1, 10)]
        runs = np.diff([0] + upto) / np.arange(1.0, 10.0)
        thin = short_runs(part, min(int(np.argmax(runs)) + 2, 9))
        seg = cv2.morphologyEx(thin, cv2.MORPH_CLOSE, np.ones((1, 21), np.uint8))      # bridge crossing strokes
        seg = cv2.dilate(seg, np.ones((5, 1), np.uint8))                               # tolerate a slope
        seg = cv2.morphologyEx(seg, cv2.MORPH_OPEN, np.ones((1, span), np.uint8))
        cut = (thin & seg) > 0
        gone |= cut.T if flip else cut
    if not gone.any():
        return None
    binary[gone] = 0
    return gone


# -- cutting the writing into pieces ---------------------------------------

def _segment(img):
    bgr = _as_bgr(img)
    page = _page_mask(bgr)
    x_off = y_off = 0
    if page is not None:                              # keep only the sheet, at the best resolution
        x_off, y_off, pw, ph = cv2.boundingRect(page)
        bgr = bgr[y_off:y_off + ph, x_off:x_off + pw]
        page = page[y_off:y_off + ph, x_off:x_off + pw]
    grey, s = _prepare(bgr, page)
    frame = np.array([[s, 0.0, -x_off * s], [0.0, s, -y_off * s]])      # input picture -> working image
    angle = _page_angle(grey)
    if angle and (s <= 0.8 or abs(angle) >= 1.8):
        # Turn the picture itself (not the reduced copy, which would blur) and prepare it again.
        # A picture that is not reduced does blur a little when turned, which costs more than a
        # slope under two degrees does, so a nearly straight scan is left as it is.
        fill = [int(v) for v in np.median(bgr[::9, ::9].reshape(-1, 3), axis=0)]
        if page is None:
            page = np.full(bgr.shape[:2], 255, np.uint8)
        bgr, m = _turn(bgr, angle, fill, cv2.INTER_LINEAR if s <= 0.8 else cv2.INTER_CUBIC)
        page, _ = _turn(page, angle, 0, cv2.INTER_NEAREST)
        grey, s = _prepare(bgr, page, s)              # (the same scale: the turned picture is a little larger)
        frame = s * (m @ np.array([[1.0, 0.0, -x_off], [0.0, 1.0, -y_off], [0.0, 0.0, 1.0]]))
    H, W = grey.shape
    level = _ink_level(grey)
    if level is None:
        raise ExtractError(_NOTHING)
    work = grey
    if level[0] > 105:                                # pencil, light colours: deepen the ink
        gain = float(np.clip(145.0 / max(255.0 - level[1], 1.0), 1.0, 2.5))
        work = np.clip(255.0 - (255.0 - grey.astype(np.float32)) * gain, 0, 255).astype(np.uint8)
    alpha = ink_alpha(work)

    # Ink: everything clearly dark, plus fainter pixels that continue such a stroke.
    faint = (alpha > _WEAK).astype(np.uint8)
    if level[0] > 105:                                # pencil strokes are patchy: bridge their pinholes
        faint = cv2.morphologyEx(faint, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    n, lab = cv2.connectedComponents(faint, connectivity=8)
    if n > 150 * MAX_PIECES:
        raise ExtractError(_too_many(n))
    keep = np.zeros(n, bool)
    keep[lab[alpha > _STRONG]] = True
    keep[0] = False
    binary = keep[lab].astype(np.uint8)
    gone, _, _ = _remove_printed_lines(binary, faint, (grey < 215).astype(np.uint8), work)
    alpha[gone] = 0

    n, lab, stats, _ = cv2.connectedComponentsWithStats(binary, 8)
    wide = np.zeros(n, bool)
    wide[1:] = (stats[1:, cv2.CC_STAT_WIDTH] > 0.5 * W) | (stats[1:, cv2.CC_STAT_HEIGHT] > 0.5 * H)
    if wide.any():
        # A piece as wide as half the page is a line of writing tied together by a
        # printed line that was not recognised: cut that line out instead of
        # throwing the whole line of writing away.
        cut = _cut_missed_lines(binary, wide[lab].astype(np.uint8))
        if cut is not None:
            alpha[cut] = 0
            gone |= cut
            n, lab, stats, _ = cv2.connectedComponentsWithStats(binary, 8)
    if n < 2:
        raise ExtractError(_NOTHING)
    if n > 40 * MAX_PIECES:
        raise ExtractError(_too_many(n))
    cx, cy = stats[1:, cv2.CC_STAT_LEFT], stats[1:, cv2.CC_STAT_TOP]
    cw, ch, area = stats[1:, cv2.CC_STAT_WIDTH], stats[1:, cv2.CC_STAT_HEIGHT], stats[1:, cv2.CC_STAT_AREA]
    huge = (cw > 0.5 * W) | (ch > 0.5 * H)
    # What is left of an erased printed line is not a piece of writing: it is faint
    # all over, or a sliver lying all along the erased line.
    inked = np.zeros(n, bool)
    inked[lab[alpha > _STRONG]] = True
    beside = cv2.dilate(gone.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    sliver = (np.bincount(lab[beside & (binary > 0)], minlength=n)[1:] >= 0.6 * area) & (np.minimum(cw, ch) <= 3)
    huge |= ~inked[1:] | sliver
    sized = (area >= 12) & ~huge
    if not sized.any():
        raise ExtractError(_NOTHING)
    # The usual height of a piece of writing: the height below which half the ink lies.
    order = np.argsort(ch[sized])
    csum = np.cumsum(area[sized][order])
    typical = float(ch[sized][order][int(np.searchsorted(csum, 0.5 * csum[-1]))])
    typical = max(typical, 6.0)

    # Pen width, to tell solid blobs (punch holes, blots) from strokes.
    inked = binary > 0
    dist = cv2.distanceTransform(binary, cv2.DIST_L2, 3)[inked]
    ids = lab[inked]
    o = np.argsort(ids, kind="stable")
    ids_s = ids[o]
    starts = np.flatnonzero(np.r_[True, ids_s[1:] != ids_s[:-1]])
    core = np.zeros(n, np.float32)
    core[ids_s[starts]] = np.maximum.reduceat(dist[o], starts)
    core = core[1:]
    body = sized & (ch >= 0.5 * typical)
    pen = float(np.median(core[body])) if body.any() else 2.0
    blob = (core > max(3.0 * pen, 4.0)) & (area > 0.55 * cw * ch) & (np.minimum(cw, ch) > 6.0 * pen)
    dust = area < max(6.0, 0.004 * typical * typical)
    ok = ~(dust | huge | blob | (ch > 6 * typical))
    picked = np.nonzero(ok)[0]
    if not len(picked):
        raise ExtractError(_NOTHING)
    if len(picked) > 2 * MAX_PIECES:
        raise ExtractError(_too_many(len(picked)))
    boxes = [[int(cx[i]), int(cy[i]), int(cx[i] + cw[i]), int(cy[i] + ch[i]), [int(i) + 1]] for i in picked]

    lines = _group_lines(boxes, typical)
    groups = _merge_strokes(lines, boxes, typical)
    if len(groups) > MAX_PIECES:
        raise ExtractError(_too_many(len(groups)))
    if not groups:
        raise ExtractError(_NOTHING)
    owner = np.zeros(n, np.int32)
    for k, (box, members, line) in enumerate(groups, start=1):
        owner[members] = k
    owned = owner[lab]
    glyphs = []
    for k, (box, members, line) in enumerate(groups, start=1):
        x0, y0, x1, y1 = box
        sel = (owned[y0:y1, x0:x1] == k).astype(np.uint8)
        near = cv2.dilate(sel, np.ones((3, 3), np.uint8)) > 0
        mask = np.where(near, alpha[y0:y1, x0:x1], 0).astype(np.uint8)
        glyphs.append({"box": [x0, y0, x1, y1], "line": line, "mask": mask, "suggestion": ""})
    return grey, glyphs, (x_off, y_off, s, frame)


def _too_many(count):
    return ExtractError(f"This picture gives about {count} separate marks, far more than a page of "
                        "handwriting has, so something other than the writing is being picked up: "
                        "a patterned or textured background, printed text, or a very grainy photo. "
                        "Photograph just the handwritten page, on a plain surface and in good "
                        "light, or crop the picture to the writing, and try again. (If the page "
                        "really is full of very small writing, upload it as two halves. If it is "
                        "a page of the printed document you want in your handwriting, that "
                        "document goes in step 3.)")


def _skew(boxes, typical):
    """Slope of the text lines (rise per pixel to the right), from where the pieces stand."""
    if len(boxes) < 12:
        return 0.0
    xs = np.array([(b[0] + b[2]) / 2.0 for b in boxes])
    ys = np.array([float(b[3]) for b in boxes])
    step = max(4.0, typical / 3.0)
    best, best_score = 0.0, -1.0
    for slope in sorted(np.linspace(-0.12, 0.12, 49), key=abs):
        yy = ys - slope * xs
        hist = np.bincount(((yy - yy.min()) / step).astype(np.int64)).astype(np.float64)
        score = float((hist * hist).sum())
        if score > best_score * 1.0001:
            best, best_score = float(slope), score
    return best


def _group_lines(boxes, typical):
    """Sort the pieces into text lines.  Returns the lines, top to bottom, as
    lists of boxes; each box gets its line's local band appended (top, bottom,
    measured with the page's slope taken out)."""
    core = sorted((b for b in boxes if b[3] - b[1] >= 0.45 * typical), key=lambda b: b[0])
    small = [b for b in boxes if b[3] - b[1] < 0.45 * typical]
    skew = _skew(core, typical)
    lines = []
    for b in core:
        shift = skew * (b[0] + b[2]) / 2.0
        top, bot = b[1] - shift, b[3] - shift
        mid = (top + bot) / 2.0
        best = None
        for ln in lines:
            lt, lb = ln["top"], ln["bot"]
            lc = (lt + lb) / 2.0
            if not (lt - 0.1 * typical <= mid <= lb + 0.1 * typical or top <= lc <= bot):
                continue
            cost = abs(mid - lc) + 0.03 * max(0.0, b[0] - ln["x1"])
            if best is None or cost < best[0]:
                best = (cost, ln)
        if best is None:
            ln = {"top": top, "bot": bot, "x1": b[2], "items": [], "recent": []}
            lines.append(ln)
        else:
            ln = best[1]
        ln["items"].append(b)
        ln["x1"] = max(ln["x1"], b[2])
        if bot - top <= 1.7 * typical or not ln["recent"]:
            # the band of a line: from the highest to the lowest of its last few pieces
            ln["recent"] = (ln["recent"] + [(top, bot)])[-5:]
            ln["top"] = min(r[0] for r in ln["recent"])
            ln["bot"] = max(r[1] for r in ln["recent"])
    for ln in lines:
        # where the body of the line runs near each of its pieces (median of the neighbours)
        its = ln["items"]
        tops = [it[1] - skew * (it[0] + it[2]) / 2.0 for it in its]
        bots = [it[3] - skew * (it[0] + it[2]) / 2.0 for it in its]
        ln["xc"] = [(it[0] + it[2]) / 2.0 for it in its]
        ln["tb"] = []
        for k, it in enumerate(its):
            win = range(max(0, k - 3), min(len(its), k + 4))
            full = [q for q in win if bots[q] - tops[q] >= 0.6 * typical] or list(win)
            band = (float(np.median([tops[q] for q in full])), float(np.median([bots[q] for q in full])))
            ln["tb"].append(band)
            it += list(band)
        ln["lo"] = min(t for t, _ in ln["tb"])
        ln["hi"] = max(u for _, u in ln["tb"])
    # Small pieces (dots, dashes, commas) join the line whose band they are in or nearest to.
    for b in small:
        xm = (b[0] + b[2]) / 2.0
        shift = skew * xm
        mid = (b[1] + b[3]) / 2.0 - shift
        best = None
        reach = typical if b[2] - b[0] < 1.2 * typical else 2.5 * typical
        for ln in lines:
            if mid < ln["lo"] - reach or mid > ln["hi"] + reach:
                continue
            xc = ln["xc"]
            lo, hi = 0, len(xc)
            while lo < hi:                         # the line's pieces nearest to this one
                m = (lo + hi) // 2
                if xc[m] < xm:
                    lo = m + 1
                else:
                    hi = m
            near = ln["tb"][max(0, lo - 2):lo + 2]
            items = ln["items"][max(0, lo - 1):lo + 1]
            away = min(max(0, it[0] - b[2], b[0] - it[2]) for it in items)
            if away > 6 * typical:
                continue
            lt = sorted(t for t, _ in near)[len(near) // 2]
            lb = sorted(u for _, u in near)[len(near) // 2]
            d = 0.0 if lt - 0.1 * typical <= mid <= lb + 0.1 * typical else min(abs(mid - lt), abs(mid - lb))
            if d <= reach and (best is None or (d, away) < best[:2]):
                best = (d, away, ln, lt, lb)
        if best is not None:
            best[2]["items"].append(b)
            b += [best[3], best[4]]
    lines.sort(key=lambda ln: (ln["lo"] + ln["hi"]) / 2.0)
    for ln in lines:
        ln["skew"] = skew
    return [ln for ln in lines if ln["items"]]


def _merge_strokes(lines, boxes, typical):
    """Join the strokes of characters written in several parts (i j = : ; ! ?
    % " and the like).  Returns [(box, component ids, line number)], in
    reading order."""
    T = typical
    ax0 = np.array([b[0] for b in boxes], np.float64)
    ay0 = np.array([b[1] for b in boxes], np.float64)
    ax1 = np.array([b[2] for b in boxes], np.float64)
    ay1 = np.array([b[3] for b in boxes], np.float64)

    def occupied(bar, x_lo, x_hi, y_lo, y_hi, skip):
        """Is other writing in that area (e.g. the far side of a fraction bar)?"""
        ov = np.minimum(ax1, x_hi) - np.maximum(ax0, x_lo)
        hit = (ov >= 0.4 * np.minimum(ax1 - ax0, x_hi - x_lo)) & (ay1 > y_lo) & (ay0 < y_hi)
        hit &= (ax1 - ax0) * (ay1 - ay0) >= 0.02 * T * T
        for s in skip:
            hit &= ~((ax0 == s[0]) & (ay0 == s[1]) & (ax1 == s[2]) & (ay1 == s[3]))
        return bool(hit.any())

    out = []
    for li, ln in enumerate(lines):
        items = sorted(ln["items"], key=lambda b: b[0])
        skew = ln["skew"]
        m = len(items)
        parent = list(range(m))
        gbox = [list(b[:4]) for b in items]

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def union(i, j):
            ri, rj = find(i), find(j)
            if ri == rj:
                return
            a, b = gbox[ri], gbox[rj]
            u = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
            if u[3] - u[1] > 2.6 * T or u[2] - u[0] > max(3.0 * T, 1.15 * max(a[2] - a[0], b[2] - b[0])):
                return
            parent[rj] = ri
            gbox[ri] = u

        wid = [b[2] - b[0] for b in items]
        hei = [b[3] - b[1] for b in items]
        small = [max(wid[i], hei[i]) <= 0.42 * T for i in range(m)]
        flat = [hei[i] <= 0.42 * T and wid[i] >= 1.6 * hei[i] and wid[i] >= 0.3 * T for i in range(m)]
        pairs = []
        for i in range(m):
            j = i + 1
            while j < m and items[j][0] < items[i][2] + 0.4 * T:
                pairs.append((i, j))
                j += 1
        # 1. dots and ticks go to the stroke they sit over, under or inside
        choice = {}
        for i, j in pairs:
            a, b = items[i], items[j]
            ov = min(a[2], b[2]) - max(a[0], b[0])
            vgap = max(0, max(a[1], b[1]) - min(a[3], b[3]))
            for s, p in ((i, j), (j, i)):
                if flat[p] and wid[p] > 3 * T:
                    continue
                cs, cp = (items[s][0] + items[s][2]) / 2.0, (items[p][0] + items[p][2]) / 2.0
                inside = items[s][1] >= items[p][1] - 2 and items[s][3] <= items[p][3] + 2
                ring = (inside and max(wid[s], hei[s]) <= 0.7 * T and not flat[p]
                        and max(wid[p], hei[p]) <= 1.6 * T and max(wid[p], hei[p]) > max(wid[s], hei[s]))
                if not (small[s] or ring) or vgap > 0.9 * T:
                    continue
                if ov < 0.5 * wid[s] and not (small[p] and abs(cs - cp) <= 0.3 * T):
                    continue
                if not inside and not small[p] and abs(cs - cp) > 0.5 * wid[p] + 0.08 * T:
                    continue
                cost = vgap + 1.5 * abs(cs - cp)
                if s not in choice or cost < choice[s][0]:
                    choice[s] = (cost, p)
        for s, (_, p) in choice.items():
            union(s, p)
        for i, j in pairs:
            a, b = items[i], items[j]
            ov = min(a[2], b[2]) - max(a[0], b[0])
            vgap = max(0, max(a[1], b[1]) - min(a[3], b[3]))
            wmin, wmax = min(wid[i], wid[j]), max(wid[i], wid[j])
            # 2. two bars above each other: = and the like
            if flat[i] and flat[j]:
                if ov >= 0.6 * wmin and wmin >= 0.5 * wmax and wmax <= 2.5 * T and vgap <= min(0.8 * T, 0.9 * wmax):
                    union(i, j)
                continue
            # 3. a bar right above or below a character: the bar of 5 T E, and of signs like <= >= +-
            #    (but not a fraction bar, which has writing on its other side too)
            for bar, chr_ in ((i, j), (j, i)):
                if not flat[bar] or flat[chr_] or small[chr_]:
                    continue
                if ov < 0.6 * wmin or wid[bar] > 1.6 * wid[chr_] + 0.2 * T or vgap > 0.3 * T:
                    continue
                bb, cb = items[bar], items[chr_]
                if (bb[1] + bb[3]) / 2.0 >= (cb[1] + cb[3]) / 2.0:       # bar below: look further below
                    far = occupied(bb, bb[0], bb[2], bb[3] + 1, bb[3] + 0.45 * T, (bb, cb))
                else:
                    far = occupied(bb, bb[0], bb[2], bb[1] - 0.45 * T, bb[1] - 1, (bb, cb))
                if not far:
                    union(bar, chr_)
            # 4. two ticks side by side, high in the line: a double quotation mark
            if ov <= 0 and hei[i] <= 0.6 * T and hei[j] <= 0.6 * T and wid[i] <= 0.4 * T and wid[j] <= 0.4 * T:
                hmax = max(hei[i], hei[j])
                mid_line = (a[5] + a[6]) / 2.0 + skew * (a[0] + a[2]) / 2.0 if len(a) > 6 else None
                if (b[0] - a[2] <= 0.45 * hmax and min(hei[i], hei[j]) >= 0.6 * hmax
                        and abs(a[1] - b[1]) <= 0.4 * hmax and hmax >= 0.12 * T
                        and mid_line is not None and max(a[3], b[3]) <= mid_line):
                    union(i, j)
        merged = {}
        for i in range(m):
            merged.setdefault(find(i), []).extend(items[i][4])
        for r in sorted(merged, key=lambda r: gbox[r][0]):
            out.append(([int(v) for v in gbox[r]], merged[r], li))
    return out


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
        # The guesses are a convenience: a page Tesseract is slow on goes without them.
        # (One thread: with several, Tesseract is far slower on a busy computer.)
        os.environ.setdefault("OMP_THREAD_LIMIT", "1")
        raw = pytesseract.image_to_boxes(grey, config="--psm 6", timeout=25)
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
