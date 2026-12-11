"""Recognising pages of handwriting that a profile was built from.

A profile made from somebody's pages keeps a small fingerprint of each page in
``pages.json``.  When the same pages are uploaded again (the same PDF, or the
pages saved as pictures, at another size or quality, or with a wider margin),
the app says that they are in the profile already instead of asking for them
to be labelled a second time.

Each page has two fingerprints, grey pictures of where the ink is: one of the
whole picture (96 x 96), and one of the written part only (64 x 64), which
also survives a different margin.  They are compared by correlation.  On the
pages this was tuned on, the same page scores 0.998 or more (whole), other
pages of the same writer at most 0.35, and made-up pages laid out alike (the
same lines, other words) at most 0.85 (whole) and 0.77 (written part).  A
page cut differently (cropped) is not recognised: it is then offered for
labelling, as any new page is."""
import base64
import json
import os

import cv2
import numpy as np

WHOLE, PART = 96, 64        # fingerprint sizes
WHOLE_MATCH = 0.95
PART_MATCH = 0.90
MAX_PAGES = 2000


def _ink(img):
    grey = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    h, w = grey.shape
    f = 640.0 / max(h, w)
    small = cv2.resize(grey, (max(1, round(w * f)), max(1, round(h * f))),
                       interpolation=cv2.INTER_AREA).astype(np.float32)
    paper = cv2.dilate(small, np.ones((9, 9), np.uint8))          # the paper's brightness nearby
    ink = np.clip(paper - small, 0, None)
    ink[ink < 12] = 0
    return ink


def _vector(ink, size):
    v = cv2.resize(ink, (size, size), interpolation=cv2.INTER_AREA)
    v = cv2.GaussianBlur(v, (3, 3), 0).ravel()
    v = v - v.mean()
    peak = np.abs(v).max()
    return np.round(v / peak * 127).astype(np.int8) if peak > 0 else np.zeros(size * size, np.int8)


def _span(profile):
    total = np.cumsum(profile)
    if total[-1] <= 0:
        return 0, len(profile)
    return (int(np.searchsorted(total, total[-1] * 0.005)),
            int(np.searchsorted(total, total[-1] * 0.995)) + 1)


def fingerprint(img):
    """The fingerprint of one page image: {"w": ..., "c": ...} (base64 text)."""
    ink = _ink(img)
    y0, y1 = _span(ink.sum(1))
    x0, x1 = _span(ink.sum(0))
    part = ink[y0:y1, x0:x1]
    if part.size == 0:
        part = ink
    return {"w": base64.b64encode(_vector(ink, WHOLE).tobytes()).decode("ascii"),
            "c": base64.b64encode(_vector(part, PART).tobytes()).decode("ascii")}


def _decode(text, size):
    """The fingerprint as a unit vector; None when it is not one of this size
    (fingerprints of an earlier version of the app have another size)."""
    try:
        raw = base64.b64decode(text, validate=True)
    except Exception:
        return None
    if len(raw) != size * size:
        return None
    v = np.frombuffer(raw, np.int8).astype(np.float32)
    v = v - v.mean()
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else None


def clean(entries):
    """The usable fingerprints in ``entries`` (from a file somebody gave us),
    as stored; at most MAX_PAGES."""
    out = []
    if not isinstance(entries, list):
        return out
    for e in entries[:MAX_PAGES]:
        if (isinstance(e, dict) and isinstance(e.get("w"), str) and isinstance(e.get("c"), str)
                and _decode(e["w"], WHOLE) is not None and _decode(e["c"], PART) is not None):
            item = {"w": e["w"], "c": e["c"]}
            if isinstance(e.get("n"), int) and not isinstance(e.get("n"), bool) and 0 < e["n"] < 100000:
                item["n"] = e["n"]
            out.append(item)
    return out


def read(path):
    """The fingerprints stored in a profile's pages.json; [] when there are none."""
    try:
        with open(path, encoding="utf-8") as fh:
            return clean(json.load(fh).get("pages"))
    except (OSError, ValueError, AttributeError):
        return []


def write(path, entries):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"format": 1, "pages": entries}, fh)
    os.replace(tmp, path)


class Index:
    """Fingerprints of the pages behind every profile, kept between uploads and
    read again when a profile's pages.json changes."""

    def __init__(self):
        self._seen = {}                     # path -> (mtime, [(whole, part), ...])

    def _load(self, path):
        try:
            stamp = os.path.getmtime(path)
        except OSError:
            self._seen.pop(path, None)
            return []
        known = self._seen.get(path)
        if known is None or known[0] != stamp:
            entries = [(_decode(e["w"], WHOLE), _decode(e["c"], PART), e.get("n")) for e in read(path)]
            known = (stamp, entries)
            self._seen[path] = known
        return known[1]

    def count(self, path):
        """How many pages the profile behind ``path`` was made from."""
        return len(self._load(path))

    def owner(self, img, profiles):
        """(name, page number or None) of the first of ``profiles`` (name ->
        pages.json path) built from this page, or None."""
        fp = fingerprint(img)
        whole, part = _decode(fp["w"], WHOLE), _decode(fp["c"], PART)
        for name, path in profiles.items():
            for w, c, n in self._load(path):
                if (whole is not None and float(whole @ w) >= WHOLE_MATCH) or \
                        (part is not None and float(part @ c) >= PART_MATCH):
                    return name, n
        return None
