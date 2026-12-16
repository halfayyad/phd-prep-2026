"""A handwriting profile: labelled glyph images with metrics, stored on disk.

Every glyph is an 8-bit ink mask (255 = ink) plus metrics in *em* units
relative to the baseline, normalised so the writer's x-height is 0.431 em
(the x-height of Computer Modern), which lets a glyph be drawn at any font size.
"""
import io
import json
import math
import os
import re
import shutil
import time
import uuid
import zipfile

import cv2
import numpy as np

from . import pages
from .charset import CAP_HEIGHT_CHARS, XHEIGHT_CHARS, candidates

X_HEIGHT_EM = 0.431
CAP_HEIGHT_EM = 0.683
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
# Characters that type sets at one height: capitals, digits, small letters,
# and small letters with a tall stroke.  A hand writes each kind at about one
# height too, so a character whose samples are much taller or shorter than the
# others of its kind (an "F" twice as tall as the "E", a "0" half as tall as
# the "9": samples that came from unusually large or small writing) is written
# within SIZE_SPREAD of the usual height of its kind.
SIZE_KINDS = ("ABCDEFGHIKLMNOPRSTUVWXYZ", "0123456789", "acemnorsuvwxz", "bdhkl")
SIZE_SPREAD = 0.15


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
        self.pages_path = os.path.join(self.dir, "pages.json")      # see pages.py
        self.glyphs = []
        self.builtin = None          # for a profile that came with the app: see app.py
        self.aside = []              # samples no longer used, kept in case: see app.py
        self._cache = {}
        if os.path.exists(self.meta_path):
            self.glyphs, self.builtin, self.aside = _retry(self._load)

    def _load(self):
        with open(self.meta_path, encoding="utf-8") as fh:
            meta = json.load(fh)
        builtin, aside = meta.get("builtin"), meta.get("aside")
        return (meta["glyphs"], (builtin if isinstance(builtin, dict) else None),
                (aside if isinstance(aside, list) else []))

    # -- persistence ---------------------------------------------------
    def exists(self):
        return os.path.exists(self.meta_path)

    def save(self):
        os.makedirs(self.glyph_dir, exist_ok=True)
        tmp = self.meta_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            meta = {"glyphs": self.glyphs}
            if self.builtin:
                meta["builtin"] = self.builtin
            if self.aside:
                meta["aside"] = self.aside
            json.dump(meta, fh, ensure_ascii=False)
        _retry(lambda: os.replace(tmp, self.meta_path))

    def changed(self):
        """Forget what was worked out from the samples: call after changing
        ``glyphs`` or the sizes in it."""
        self.__dict__.pop("_by_char", None)
        self.__dict__.pop("_kind_scale", None)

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
        self.changed()
        return gid

    def remove(self, gid):
        """Delete a glyph and save.  The list is saved before the image goes,
        so a failed save cannot leave an entry without its image."""
        self.glyphs = [g for g in self.glyphs if g["id"] != gid]
        self.changed()
        self._cache.pop(gid, None)
        self.save()
        try:
            _retry(lambda: os.remove(self.glyph_path(gid)), tries=10)
        except OSError:
            pass                       # an orphaned image file is harmless

    # -- lookup --------------------------------------------------------
    def chars(self):
        return sorted({g["char"] for g in self.glyphs})

    def _own(self, c):
        """The samples of exactly ``c``.  A stand-in (a letter put together
        from other strokes, for a letter the writer's sample did not contain)
        gives way as soon as a real sample of the letter has been added."""
        if not hasattr(self, "_by_char"):
            self._by_char = {}
            for g in self.glyphs:
                self._by_char.setdefault(g["char"], []).append(g)
        found = self._by_char.get(c)
        if not found:
            return []
        return [g for g in found if g.get("source") != "standin"] or found

    def variants(self, ch):
        """Glyph records to use for ``ch`` (following aliases), or []."""
        for c in candidates(ch):
            found = self._own(c)
            if found:
                return found
        return []

    def kind_scale(self, char):
        """The factor that brings the samples of ``char`` to within
        SIZE_SPREAD of the usual height of its kind in this profile (see
        SIZE_KINDS): 1.0 for most characters, for characters of no kind, and
        for kinds the profile has fewer than four characters of.  Heights
        are measured above the baseline: a P or a Y that the writer takes
        below the line is not made smaller for it."""
        if not hasattr(self, "_kind_scale"):
            scale = {}
            for kind in SIZE_KINDS:
                heights = {}
                for c in kind:
                    found = self._own(c)
                    if found:
                        heights[c] = float(np.median([g["asc"] for g in found]))
                heights = {c: h for c, h in heights.items() if h > 0}
                if len(heights) < 4:
                    continue
                usual = float(np.median(list(heights.values())))
                low, high = usual * (1 - SIZE_SPREAD), usual * (1 + SIZE_SPREAD)
                for c, h in heights.items():
                    scale[c] = min(max(h, low), high) / h
            self._kind_scale = scale
        return self._kind_scale.get(char, 1.0)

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


# -- a profile as one file -------------------------------------------------

MAX_IMPORT_GLYPHS = 20000
MAX_IMPORT_GLYPH_BYTES = 4 * 1024 * 1024
_NOT_A_PROFILE = ("This file is not a handwriting profile. Choose a file that was saved with "
                  "\"Save this profile to a file\" (its name ends in .zip).")


def export_profile(profile):
    """The profile as the bytes of a ZIP file: glyphs.json and the glyph pictures."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        kept = []
        for g in profile.glyphs:
            try:
                with open(profile.glyph_path(g["id"]), "rb") as fh:
                    z.writestr(f"glyphs/{g['id']}.png", fh.read())
                kept.append(g)
            except (OSError, ValueError, KeyError):
                pass                                   # a glyph without its picture is of no use
        meta = {"format": 1, "name": profile.name, "glyphs": kept}
        if profile.builtin:
            meta["builtin"] = profile.builtin           # made for the user and shipped with the app
        z.writestr("glyphs.json", json.dumps(meta, ensure_ascii=False))
        known = pages.read(profile.pages_path)
        if known:
            z.writestr("pages.json", json.dumps({"format": 1, "pages": known}))
    return buf.getvalue()


def _clean_glyph(g):
    """A glyph record from a file somebody gave us, reduced to what the app
    uses; None when it is not usable."""
    if not isinstance(g, dict):
        return None
    gid, char = g.get("id"), g.get("char")
    if not (isinstance(gid, str) and re.fullmatch(r"[0-9a-f]{12}", gid)):
        return None
    if not (isinstance(char, str) and len(char) == 1 and char.isprintable() and not char.isspace()):
        return None
    out = {"id": gid, "char": char, "source": g.get("source") if g.get("source") in ("template", "freeform", "standin") else "freeform"}
    for key, low, high in (("asc", -3.0, 6.0), ("desc", -3.0, 6.0), ("w", 0.005, 12.0), ("stroke", 0.0, 3.0)):
        v = g.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not low <= v <= high:
            return None
        out[key] = float(v)
    if out["asc"] + out["desc"] <= 0.005:
        return None
    since = g.get("since")                              # release of a built-in profile it came with
    if isinstance(since, int) and not isinstance(since, bool) and 0 < since < 1000:
        out["since"] = since
    for key in ("ppt", "hpx"):                          # template glyphs: see learn.py
        v = g.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0 < v < 1e5:
            out[key] = float(v)
    return out


def _clean_builtin(b):
    """The "builtin" entry of a profile file (see app.py), reduced to what is
    used; None when there is none or it is not usable."""
    if not isinstance(b, dict):
        return None
    out = {}
    for key in ("release", "pages", "checked"):
        v = b.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 100000:
            out[key] = v
    if isinstance(b.get("name"), str) and NAME_RE.match(b["name"]):
        out["name"] = b["name"]
    return out if "name" in out else None


def import_profile(root, data, name):
    """Create the profile ``name`` under ``root`` from a file made by
    export_profile.  Raises ValueError, worded for the user, when the file
    cannot be used or the profile exists already."""
    prof = Profile(root, name)
    if prof.exists():
        raise ValueError(f"A profile called \"{name}\" exists already.")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        metas = [n for n in z.namelist() if n == "glyphs.json" or n.endswith("/glyphs.json")]
    except Exception:
        raise ValueError(_NOT_A_PROFILE) from None
    if not metas:
        raise ValueError(_NOT_A_PROFILE)
    meta = min(metas, key=len)
    prefix = meta[:-len("glyphs.json")]
    try:
        if z.getinfo(meta).file_size > 40 * 1024 * 1024:
            raise ValueError
        whole = json.loads(z.read(meta).decode("utf-8"))
        listed = whole["glyphs"]
        if not isinstance(listed, list) or len(listed) > MAX_IMPORT_GLYPHS:
            raise ValueError
    except Exception:
        raise ValueError(_NOT_A_PROFILE) from None
    prof.builtin = _clean_builtin(whole.get("builtin"))
    made = False
    try:
        seen = set()
        for raw in listed:
            g = _clean_glyph(raw)
            if g is None or g["id"] in seen:
                continue
            try:
                info = z.getinfo(f"{prefix}glyphs/{g['id']}.png")
                if info.file_size > MAX_IMPORT_GLYPH_BYTES:
                    continue
                mask = cv2.imdecode(np.frombuffer(z.read(info), np.uint8), cv2.IMREAD_GRAYSCALE)
            except Exception:
                continue
            if mask is None or mask.size == 0 or max(mask.shape) > 4000:
                continue
            os.makedirs(prof.glyph_dir, exist_ok=True)
            made = True
            write_png(prof.glyph_path(g["id"]), mask)   # written afresh: nothing but a picture gets in
            prof.glyphs.append(g)
            seen.add(g["id"])
        if not prof.glyphs:
            raise ValueError("This profile file holds no characters that the app can use.")
        prof.save()
        try:                                            # the pages it was made from, if the file has them
            info = z.getinfo(f"{prefix}pages.json")
            if info.file_size <= 16 * 1024 * 1024:
                known = pages.clean(json.loads(z.read(info).decode("utf-8")).get("pages"))
                if known:
                    pages.write(prof.pages_path, known)
        except Exception:
            pass                                        # without them the profile works just the same
    except BaseException:
        if made:
            shutil.rmtree(prof.dir, ignore_errors=True)
        raise
    return prof
