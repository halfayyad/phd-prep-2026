"""Add what was read from a template page to a profile."""
import numpy as np

from . import template as T
from .profile import px_per_em

LEGACY_PPT = 4.0          # pixels per template point of glyphs stored before "ppt" was recorded


def _height_px(profile, g):
    if "hpx" not in g:
        mask = profile.mask(g["id"])
        g["hpx"] = int(mask.shape[0]) if mask is not None else 0
    return g["hpx"]


def retune_template(profile):
    """Give every template glyph the same scale.

    All template pages are printed at one size, so the writer's letter size is
    estimated once, over everything read from the template so far, instead of
    per upload (a page of mathematical symbols alone says little about it)."""
    glyphs = [g for g in profile.glyphs if g.get("source") == "template" and _height_px(profile, g) > 0]
    if not glyphs:
        return
    heights = [(g["char"], g["hpx"] / g.get("ppt", LEGACY_PPT)) for g in glyphs]       # in template points
    pt_per_em = px_per_em(heights, fallback=T.CELL_H * 0.5)
    for g in glyphs:
        now = g["asc"] + g["desc"]                    # the glyph's height in em as stored
        if now <= 0:
            continue
        factor = (g["hpx"] / g.get("ppt", LEGACY_PPT) / pt_per_em) / now
        for key in ("asc", "desc", "w", "stroke"):
            g[key] *= factor
    profile.__dict__.pop("_by_char", None)


def add_template_page(profile, glyphs, scale):
    """Store the glyphs of one template page ((char, mask, baseline row) each,
    ``scale`` pixels per template point).  Returns how many were added: a glyph
    that is already there, from the same picture uploaded twice, is left out."""
    have = {}
    for g in profile.glyphs:
        if g.get("source") == "template":
            have.setdefault(g["char"], []).append(g)
    added = 0
    for ch, mask, baseline in glyphs:
        same = False
        for g in have.get(ch, []):
            old = profile.mask(g["id"])
            if old is not None and old.shape == mask.shape and np.array_equal(old, mask):
                same = True
                break
        if same:
            continue
        profile.add(ch, mask, baseline, 1.0, "template")          # in pixels; retune_template sets the scale
        record = profile.glyphs[-1]
        record["ppt"], record["hpx"] = float(scale), int(mask.shape[0])
        added += 1
    retune_template(profile)
    if added:
        profile.save()
    return added
