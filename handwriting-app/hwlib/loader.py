"""Decode uploaded files (photos, scans, PDF scans) into images."""
import numpy as np
import cv2
import pymupdf

from .imageops import ExtractError


def load_images(data, filename=""):
    """Decode an upload into a list of BGR images (PDF scans give one per page)."""
    if data[:5] == b"%PDF-" or filename.lower().endswith(".pdf"):
        doc = pymupdf.open(stream=data, filetype="pdf")
        out = []
        for page in doc:
            pix = page.get_pixmap(dpi=250, alpha=False)
            img = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)
            out.append(cv2.cvtColor(img, cv2.COLOR_RGB2BGR))
        return out
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ExtractError(f"Could not read '{filename}' as an image or PDF.")
    return [img]
