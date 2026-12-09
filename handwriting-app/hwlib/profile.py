"""A handwriting profile: labelled glyph images with metrics, stored on disk.

Every glyph is an 8-bit ink mask (255 = ink) plus metrics in *em* units
relative to the baseline, normalised so the writer's x-height is 0.431 em
(the x-height of Computer Modern), which lets a glyph be drawn at any font size.
"""
import json
import os
import re
import time
import uuid

import cv2
import numpy as np

from .charset import CAP_HEIGHT_CHARS, XHEIGHT_CHARS, candidates

X_HEIGHT_EM = 0.431
CAP_HEIGHT_EM = 0.683
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def px_per_em(labelled_heights, fallback):
    """Estimate pixels per em from (char, ink height in px) pairs."""
    xs = [h for c, h in labelled_heights if c in XHEIGHT_CHARS]
    if len(xs) >= 3:
        return float(np.median(xs)) / X_HEIGHT_EM
    caps = [h for c, h in labelled_heights if c in CAP_HEIGHT_CHARS]
    if len(caps) >= 3:
        return float(np.median(caps)) / CAP_HEIGHT_EM
    return fallback


def _retry(action, tries=40, delay=0.05):
    """Run ``action``, retrying while Windows reports the file as in use.

    Windows refuses to replace or open a file that another thread (or a virus
    scanner) has open at that instant; a moment later it succeeds."""
    for attempt in range(tries):
        try:
            return action()
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(delay)


def write_png(path, image):
    """Save an image as PNG.  OpenCV's own imwrite cannot open paths with
    non-ASCII characters on Windows (e.g. a user folder with an accented or
    Arabic name), so the file is written through Python instead."""
    ok, buf = cv2.imencode(".png", image)
    if not ok:
        raise ValueError("could not encode image")
    with open(path, "wb") as fh:
        fh.write(buf.tobytes())


def read_grey(path):
    """Load an image file as greyscale (None if unreadable); see write_png."""
    try:
        with open(path, "rb") as fh:
            data = np.frombuffer(fh.read(), np.uint8)
    except OSError:
        return None
    return cv2.imdecode(data, cv2.IMREAD_GRAYSCALE) if data.size else None


def stroke_width(mask):
    """Approximate pen width in pixels of an ink mask."""
    binary = (mask > 127).astype(np.uint8)
    if binary.sum() < 4:
        return 0.0
    dist = cv2.distanceTransform(binary, cv2.DIST_L2, 3)
    ridge = dist[(dist >= cv2.dilate(dist, np.ones((3, 3), np.uint8)) - 1e-6) & (binary > 0)]
    return float(2 * np.median(ridge)) if ridge.size else 0.0


class Profile:
    def __init__(self, root, name):
        if not NAME_RE.match(name):
            raise ValueError("Profile names may only use letters, digits, '-' and '_'.")
        self.name = name
        self.dir = os.path.join(root, name)
        self.glyph_dir = os.path.join(self.dir, "glyphs")
        self.meta_path = os.path.join(self.dir, "glyphs.json")
        self.glyphs = []
        self._cache = {}
        if os.path.exists(self.meta_path):
            self.glyphs = _retry(self._load)

    def _load(self):
        with open(self.meta_path, encoding="utf-8") as fh:
            return json.load(fh)["glyphs"]

    # -- persistence ---------------------------------------------------
    def exists(self):
        return os.path.exists(self.meta_path)

    def save(self):
        os.makedirs(self.glyph_dir, exist_ok=True)
        tmp = self.meta_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"glyphs": self.glyphs}, fh, ensure_ascii=False)
        _retry(lambda: os.replace(tmp, self.meta_path))

    def glyph_path(self, gid):
        if not re.fullmatch(r"[0-9a-f]{12}", gid):
            raise ValueError("bad glyph id")
        return os.path.join(self.glyph_dir, gid + ".png")

    # -- editing -------------------------------------------------------
    def add(self, char, mask, baseline_row, ppem, source):
        """Add a glyph. ``mask`` is tightly cropped; ``baseline_row`` is the
        baseline's row index relative to the top of the mask."""
        gid = uuid.uuid4().hex[:12]
        os.makedirs(self.glyph_dir, exist_ok=True)
        write_png(self.glyph_path(gid), mask)
        h, w = mask.shape
        self.glyphs.append({
            "id": gid, "char": char, "source": source,
            "asc": baseline_row / ppem, "desc": (h - baseline_row) / ppem,
            "w": w / ppem, "stroke": stroke_width(mask) / ppem,
        })
        self.__dict__.pop("_by_char", None)
        return gid

    def remove(self, gid):
        """Delete a glyph and save.  The list is saved before the image goes,
        so a failed save cannot leave an entry without its image."""
        self.glyphs = [g for g in self.glyphs if g["id"] != gid]
        self.__dict__.pop("_by_char", None)
        self._cache.pop(gid, None)
        self.save()
        try:
            _retry(lambda: os.remove(self.glyph_path(gid)), tries=10)
        except OSError:
            pass                       # an orphaned image file is harmless

    # -- lookup --------------------------------------------------------
    def chars(self):
        return sorted({g["char"] for g in self.glyphs})

    def variants(self, ch):
        """Glyph records to use for ``ch`` (following aliases), or []."""
        if not hasattr(self, "_by_char"):
            self._by_char = {}
            for g in self.glyphs:
                self._by_char.setdefault(g["char"], []).append(g)
        for c in candidates(ch):
            if c in self._by_char:
                return self._by_char[c]
        return []

    def mask(self, gid):
        if gid not in self._cache:
            self._cache[gid] = read_grey(self.glyph_path(gid))
        return self._cache[gid]

    def stroke_em(self):
        vals = [g["stroke"] for g in self.glyphs if g.get("stroke")]
        return float(np.median(vals)) if vals else 0.05


def list_profiles(root):
    if not os.path.isdir(root):
        return []
    out = []
    for name in sorted(os.listdir(root)):
        if NAME_RE.match(name) and os.path.exists(os.path.join(root, name, "glyphs.json")):
            out.append(Profile(root, name))
    return out
