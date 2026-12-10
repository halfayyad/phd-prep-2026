"""Guess what the pieces of an ordinary handwriting page are, from the
characters the profile already has.

The guesses come from the writer's own hand (the filled-in template, or pages
labelled earlier), so nothing has to be installed or trained.  They only
pre-fill the boxes the user then checks: a wrong guess costs one keystroke.
"""
import numpy as np
import cv2

from .profile import px_per_em

SIDE = 20                 # shapes are compared on a SIDE x SIDE raster
ACCEPT = 0.80             # lowest score that is offered as a guess
ASPECT_WEIGHT, SIZE_WEIGHT = 0.30, 0.45


def shape(mask):
    """A unit vector describing the shape of an ink mask, whatever its size."""
    h, w = mask.shape[:2]
    s = (SIDE - 2) / max(h, w)
    small = cv2.resize(mask, (max(1, round(w * s)), max(1, round(h * s))), interpolation=cv2.INTER_AREA)
    canvas = np.zeros((SIDE, SIDE), np.float32)
    y, x = (SIDE - small.shape[0]) // 2, (SIDE - small.shape[1]) // 2
    canvas[y:y + small.shape[0], x:x + small.shape[1]] = small
    canvas = cv2.GaussianBlur(canvas, (0, 0), 0.9).ravel()
    norm = float(np.linalg.norm(canvas))
    return canvas / norm if norm else canvas


def _known(profile):
    """(shapes, log aspect, log height in em, characters) of the profile's glyphs."""
    shapes, aspect, size, chars = [], [], [], []
    for g in profile.glyphs:
        mask = profile.mask(g["id"])
        height = g["asc"] + g["desc"]
        if mask is None or mask.size == 0 or height <= 0 or g["w"] <= 0:
            continue
        shapes.append(shape(mask))
        aspect.append(np.log(g["w"] / height))
        size.append(np.log(height))
        chars.append(g["char"])
    if not chars:
        return None
    return np.array(shapes, np.float32), np.array(aspect, np.float32), np.array(size, np.float32), chars


def suggest_from_profile(profile, glyphs):
    """Guesses for free-form pieces: a list as long as ``glyphs`` holding a
    character, or "" where nothing in the profile looks enough like the piece."""
    out = [""] * len(glyphs)
    known = _known(profile)
    if known is None or not glyphs:
        return out
    shapes, aspect, size, chars = known
    boxes = np.array([g["box"] for g in glyphs], np.float32)
    w, h = np.maximum(boxes[:, 2] - boxes[:, 0], 1), np.maximum(boxes[:, 3] - boxes[:, 1], 1)
    mine = np.array([shape(g["mask"]) for g in glyphs], np.float32)
    score = mine @ shapes.T - ASPECT_WEIGHT * np.abs(np.log(w / h)[:, None] - aspect[None, :])

    # The writing's size on this page is not known yet.  A first pass on shape alone
    # names the clearest letters; their height gives the size, and the second pass
    # can then tell a capital from the same shape written small (C c, O o 0, S s ...).
    big = h >= 0.6 * float(np.median(h))
    first = score.argmax(axis=1)
    sure = [(chars[j], float(h[i])) for i, j in enumerate(first) if big[i] and score[i, j] >= 0.88]
    ppem = px_per_em(sure, fallback=0.0)
    if ppem > 0:
        score = score - SIZE_WEIGHT * np.abs(np.log(h / ppem)[:, None] - size[None, :])
    else:
        score[~big] = -1.0                   # without a size, small marks all look alike
    best = score.argmax(axis=1)
    for i, j in enumerate(best):
        if score[i, j] >= ACCEPT:
            out[i] = chars[j]
    return out
