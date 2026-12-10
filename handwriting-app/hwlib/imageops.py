"""Image operations shared by the template reader and the free-form reader."""
import numpy as np
import cv2

INK_DARK, INK_LIGHT = 105.0, 165.0   # normalised grey: fully ink / fully paper


class ExtractError(Exception):
    """A problem with an uploaded image, worded for the person who uploaded it."""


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
