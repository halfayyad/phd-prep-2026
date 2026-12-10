"""Decode uploaded files (photos, scans, PDF scans) into images.

People upload anything, so the kind of file is decided by its content, never
by its name, and every problem is reported as an ExtractError whose text is
shown as it is to the person who uploaded the file.
"""
import contextlib
import io
import os
import warnings

import numpy as np
import cv2
import pymupdf

from .imageops import ExtractError

try:                                   # Pillow reads more kinds of picture than OpenCV
    from PIL import Image, ImageOps
    # Sizes are checked here, before any pixel is decoded.
    warnings.filterwarnings("ignore", category=Image.DecompressionBombWarning)
except Exception:                      # pragma: no cover - Pillow is a requirement
    Image = ImageOps = None

MAX_PIXELS = 40_000_000        # bigger pictures are scaled down to this
MAX_PAGE_PIXELS = 12_000_000   # ... and each page of a multi-page file to this
REFUSE_BYTES = 400_000_000     # pictures that would need more memory than this are refused
REFUSE_JPEG_PIXELS = 600_000_000   # (a JPEG can be decoded at reduced size, so it may be bigger)
MAX_FILE_BYTES = 300 * 1024 * 1024
MIN_SIDE, MIN_LONG_SIDE = 20, 100
MAX_PDF_PAGES = 20
TYPESET_CHARS = 150            # a PDF page with this much visible text is printed, not handwritten
PICTURE_SHARE = 0.25           # ... unless it has only a few words and this much of it is pictures (a scan)
PEN_STROKES = 150              # ... or this many drawn curves (pen strokes from a tablet)
PDF_DPI = 250
PDF_MAX_PAGE_PIXELS = 9_000_000
MAX_TIFF_PAGES = 20

_KINDS = "JPG, PNG, TIFF, BMP, WEBP or GIF pictures and PDF files"
_HEIF_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"hevm", b"hevs",
                b"mif1", b"msf1", b"heif"}
_VIDEO_BRANDS = {b"qt  ", b"isom", b"iso2", b"mp41", b"mp42", b"M4V ", b"3gp4", b"3gp5", b"avc1"}


def _label(filename):
    """How the file is called in messages."""
    name = os.path.basename(str(filename or "").replace("\\", "/")).strip()
    return f"'{name[:80]}'" if name else "This file"


def _sniff(data):
    """What the first bytes say the file is ('' when nothing is recognised)."""
    head = bytes(data[:1024])
    if b"%PDF-" in head:
        return "pdf"
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[4:8] == b"ftyp":
        brands = {head[8:12]} | {head[i:i + 4] for i in range(16, min(len(head), 64), 4)}
        if brands & {b"avif", b"avis"}:
            return "avif"
        if head[8:12] in _HEIF_BRANDS or brands & (_HEIF_BRANDS - {b"mif1", b"msf1"}):
            return "heif"
        if head[8:12] in _VIDEO_BRANDS or head[8:11] in (b"mp4", b"3gp", b"M4V"):
            return "video"
        return ""
    if head[:4] == b"PK\x03\x04":
        return "zip"
    if head[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "office"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "video"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "video"
    start = head.lstrip(b"\xef\xbb\xbf \t\r\n")[:300].lower()
    if start.startswith(b"<svg") or (start.startswith(b"<?xml") and b"<svg" in head.lower()):
        return "svg"
    if start.startswith((b"<!doctype html", b"<html")):
        return "html"
    return ""


def load_images(data, filename=""):
    """Decode an upload into a list of BGR uint8 images (one per page for a
    PDF or a multi-page TIFF).  Raises ExtractError, and nothing else, when
    the file cannot be used."""
    label = _label(filename)
    with _plain_errors(label):
        _, pages = _load(data, label, str(filename or ""), True)
        return [img for img, _ in pages]


def open_upload(data, filename="", ink_only=False):
    """The same for the app, one page at a time: returns (info, pages).

    ``info["pages"]`` is the number of pages in the file (1 for a picture).
    ``pages`` yields (image, typeset) for the first MAX_PDF_PAGES of them;
    ``typeset`` is True for a PDF page of printed text, such as a page of a
    LaTeX document, which is not handwriting.  ``info["typeset"]`` says that
    the file as a whole is such a document, and ``info["all_typeset"]`` that
    every page that will be read is printed.  With ``ink_only`` the image of
    a printed page shows the page without its text: what is left is what was
    added to it by hand.

    Opening the file and stepping through ``pages`` raise ExtractError and
    nothing else.  The messages do not name the file, so that the same
    problem in many files reads the same: the caller knows the name."""
    label = _label("")
    with _plain_errors(label):
        info, pages = _load(data, label, str(filename or ""), False, ink_only)
    return info, _guarded(pages, label)


@contextlib.contextmanager
def _plain_errors(label):
    try:
        yield
    except ExtractError:
        raise
    except MemoryError:
        raise ExtractError(f"{label} is too large for this computer's memory. "
                           "Save a smaller copy of it (or scan at 300 dpi) and upload that.") from None
    except Exception:
        raise ExtractError(f"{label} could not be read. The app reads {_KINDS}. "
                           "Open the file on your computer, save a copy as JPG or PNG, "
                           "and upload that.") from None


def _guarded(pages, label):
    try:
        while True:
            with _plain_errors(label):
                try:
                    page = next(pages)
                except StopIteration:
                    return
            yield page
    finally:
        close = getattr(pages, "close", None)       # a PDF is closed even when reading stops early
        if close is not None:
            close()


def _load(data, label, filename, strict, ink_only=False):
    if data is None:
        raise ExtractError(f"{label} is empty. Choose the file again.")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        data = bytes(data)
    data = bytes(data)
    if not data.strip(b"\x00"):
        raise ExtractError(f"{label} is empty (it contains no data). The copy or download "
                           "probably did not finish; fetch the file again and upload it once more.")
    if len(data) > MAX_FILE_BYTES:
        raise ExtractError(f"{label} is too big ({len(data) // (1024 * 1024)} MB). "
                           "Save a smaller copy (for a scan, 300 dpi is plenty) and upload that.")
    kind = _sniff(data)
    ext = os.path.splitext(filename)[1].lower()
    if kind == "pdf":
        return _load_pdf(data, label, strict, ink_only)
    if kind == "heif":
        return _pictures(_load_heif(data, label))
    if kind == "video":
        raise ExtractError(f"{label} is a video, not a picture. Upload a photo or a scan "
                           "of the page instead (for an iPhone 'Live Photo', share it as a still photo).")
    if kind in ("zip", "office"):
        raise ExtractError(f"{label} is a document or a ZIP folder, not a picture. "
                           f"The app reads {_KINDS}. If the pictures are inside it, extract them "
                           "(or save the document as PDF) and upload those.")
    if kind in ("svg", "html"):
        raise ExtractError(f"{label} is not a photo or a scan. The app reads {_KINDS}. "
                           "Export the page as PNG or PDF and upload that.")
    images = _decode_pictures(data, label)
    if images is None and (ext == ".pdf" or data.lstrip()[:1] == b"%"):
        return _load_pdf(data, label, strict, ink_only)
    if images is None:
        if kind == "avif":
            raise ExtractError(f"{label} is an AVIF picture, which this app cannot open. "
                               "Open it on your computer, save a copy as JPG or PNG, and upload that.")
        if ext in (".heic", ".heif"):
            return _pictures(_load_heif(data, label))
        raise ExtractError(f"{label} could not be read as a picture or a PDF. The file may be "
                           f"damaged, or of a kind the app does not know: it reads {_KINDS}. "
                           "Open it on your computer, save a copy as JPG or PNG, and upload that.")
    return _pictures(images)


def _pictures(images):
    info = {"pages": len(images), "typeset": False, "all_typeset": False}
    return info, ((img, False) for img in images)


# -- PDF ---------------------------------------------------------------

def _load_pdf(data, label, strict, ink_only=False):
    """(info, iterator over (image, typeset)) for a PDF, as open_upload.  ``strict``
    refuses a PDF with more than MAX_PDF_PAGES pages; otherwise only that
    many are read."""
    damaged = ExtractError(f"{label} looks like a PDF but cannot be opened; it is probably damaged "
                           "or incomplete. Create or download the PDF again, or upload photos "
                           "(JPG or PNG) of the pages instead.")
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        raise damaged from None
    try:
        if doc.needs_pass and not doc.authenticate(""):
            raise ExtractError(f"{label} is protected by a password, so the app cannot open it. "
                               "Open it yourself, print it to a new PDF (or save a copy without "
                               "the password), and upload that copy.")
        try:
            count = doc.page_count
        except Exception:
            raise damaged from None
        if count < 1:
            raise ExtractError(f"{label} is a PDF with no pages in it. Scan or export the pages again.")
        if strict and count > MAX_PDF_PAGES:
            raise ExtractError(f"{label} has {count} pages; the app reads at most {MAX_PDF_PAGES} "
                               "pages per PDF. Upload a PDF with only the pages you need "
                               "(in your PDF viewer, print just those pages to a new PDF).")
        typeset, whole = _typeset_pages(doc, min(count, MAX_PDF_PAGES))
    except BaseException:
        _close(doc)
        raise
    info = {"pages": count, "typeset": whole, "all_typeset": whole and all(typeset)}
    return info, _pdf_pages(doc, label, typeset, ink_only)


def _pdf_pages(doc, label, typeset, ink_only=False):
    try:
        for number, printed in enumerate(typeset):
            try:
                page = doc[number]
                if printed and ink_only:
                    _remove_text(page)
                rect = page.rect
                inches = max(rect.width, 1.0) * max(rect.height, 1.0) / 5184.0
                dpi = int(min(PDF_DPI, (PDF_MAX_PAGE_PIXELS / inches) ** 0.5))
                pix = page.get_pixmap(dpi=max(dpi, 4), alpha=False, colorspace=pymupdf.csRGB)
                img = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)
                img = np.ascontiguousarray(img[:, :, 2::-1])
            except MemoryError:
                raise
            except Exception:
                raise ExtractError(f"Page {number + 1} of {label[0].lower() + label[1:]} could not "
                                   "be read; the PDF is probably damaged. Create it again, or "
                                   "upload photos (JPG or PNG) of the pages instead.") from None
            yield img, printed
    finally:
        _close(doc)


def _close(doc):
    try:
        doc.close()
    except Exception:
        pass


def _visible_text(page):
    """How many visible characters of text a PDF page holds.  A scan has none:
    the text a scanner program adds for searching is invisible."""
    try:
        count = 0
        for span in page.get_texttrace():
            if span.get("type") == 3 or span.get("opacity", 1) < 0.05:
                continue
            count += sum(1 for ch in span.get("chars", ()) if ch[0] > 32)
        return count
    except Exception:
        try:
            return len("".join(page.get_text().split()))
        except Exception:
            return 0


def _remove_text(page):
    """Take the text off a PDF page (of the copy in memory), leaving its
    pictures and drawn lines: on a printed sheet that was written on, that is
    the handwriting.  The page stays as it is if this fails."""
    try:
        page.add_redact_annot(page.rect, fill=False)
        page.apply_redactions(images=0, graphics=0, text=0)     # 0: leave pictures and line art alone
    except Exception:
        pass


def _written_on(page):
    """Is a good part of this PDF page pictures (a scan, a photo of a page),
    or does it carry many drawn curves (pen strokes from a tablet)?"""
    try:
        area = max(abs(page.rect.get_area()), 1.0)
        pictures = 0.0
        for info in page.get_image_info():
            pictures += abs((pymupdf.Rect(info["bbox"]) & page.rect).get_area())
            if pictures >= PICTURE_SHARE * area:
                return True
        strokes = 0
        for path in page.get_cdrawings():
            strokes += len(path.get("items", ()))
            if strokes >= PEN_STROKES:
                return True
    except Exception:
        pass
    return False


def _typeset_pages(doc, pages):
    """(flags, whole): for each of the first ``pages`` pages, is it printed
    text (a LaTeX or word-processor document, slides) and not a picture of
    handwriting; and is the document as a whole such a document?

    A page with a good deal of text is printed.  One with only a few words
    is printed too (a slide, a title page) unless it is a scan or a tablet
    page that merely carries a typed heading or page number.  A page without
    any text is never printed: it may be a scan bound into the document."""
    try:
        text = [_visible_text(doc[n]) for n in range(pages)]
        printed = [n >= TYPESET_CHARS or (n > 0 and not _written_on(doc[i])) for i, n in enumerate(text)]
    except Exception:
        return [False] * pages, False
    whole = 2 * sum(printed) >= pages
    if whole:
        printed = [n > 0 for n in text]
    return printed, whole


# -- pictures ----------------------------------------------------------

def _load_heif(data, label):
    """iPhone photos (HEIC).  Decoded only if the optional 'pillow-heif'
    package happens to be installed; otherwise the person is told what to do."""
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except Exception:
        pass
    try:
        images = _decode_pictures(data, label)
    except ExtractError:
        raise
    except Exception:
        images = None
    if images:
        return images
    raise ExtractError(f"{label} is in the iPhone's HEIC format, which this app cannot open. "
                       "Send it as JPG instead: e-mail the photo to yourself from the iPhone "
                       "(that converts it), or open it on your computer and save a copy as JPG. "
                       "To make the iPhone take JPG photos from now on, choose Settings > Camera > "
                       "Formats > Most Compatible.")


def _too_large(label, size=None):
    dims = f" ({size[0]} x {size[1]} pixels)" if size else ""
    return ExtractError(f"{label} is too large to open{dims}. Save a smaller copy "
                        "(for a scan, 300 dpi is plenty) and upload that.")


def _fit(img, label, limit):
    """Refuse pictures too small to be of use; scale down very large ones."""
    h, w = img.shape[:2]
    if min(w, h) < MIN_SIDE or max(w, h) < MIN_LONG_SIDE:
        raise ExtractError(f"{label} is a very small picture (under {MIN_LONG_SIDE} pixels), too small "
                           "to read handwriting from. Upload the original photo or scan, not a "
                           "preview or thumbnail of it.")
    if w * h > limit:
        s = (limit / float(w * h)) ** 0.5
        img = cv2.resize(img, (max(1, int(w * s)), max(1, int(h * s))), interpolation=cv2.INTER_AREA)
    return np.ascontiguousarray(img)


def _decode_pictures(data, label):
    """All pictures in the file as BGR arrays, or None if it is not a picture
    any decoder understands."""
    images, size = None, None
    if Image is not None:
        images, size = _decode_pillow(data, label)
    if not images:
        images = _decode_opencv(data, label, size)
    if not images and size:
        raise ExtractError(f"{label} is damaged or incomplete: only part of the picture is in the "
                           "file. The copy or download probably did not finish; fetch the file "
                           "again and upload it once more.")
    if not images:
        return None
    limit = MAX_PIXELS if len(images) == 1 else MAX_PAGE_PIXELS
    return [_fit(img, label, limit) for img in images]


def _is_jpeg(data):
    return data[:3] == b"\xff\xd8\xff"


def _decode_pillow(data, label):
    """(images, size): images is None when Pillow cannot decode the file;
    size is (width, height) when at least the file's header could be read."""
    size = None
    try:
        im = Image.open(io.BytesIO(data))
    except Image.DecompressionBombError:
        if _is_jpeg(data):
            return None, None          # OpenCV reads a huge JPEG at reduced size
        raise _too_large(label) from None
    except MemoryError:
        raise
    except Exception:
        return None, None
    try:
        with im:
            size = im.size
            fmt = (im.format or "").upper()
            frames = 1
            if fmt == "TIFF":
                frames = int(getattr(im, "n_frames", 1) or 1)
                if frames > MAX_TIFF_PAGES:
                    raise ExtractError(f"{label} has more than {MAX_TIFF_PAGES} pages, and the app reads at "
                                       "most that many per file. Upload only the pages you need.")
            limit = MAX_PIXELS if frames == 1 else MAX_PAGE_PIXELS
            out = []
            for index in range(frames):
                if index:
                    im.seek(index)
                w, h = im.size
                if w < 1 or h < 1:
                    return None, size
                if fmt in ("JPEG", "MPO") and w * h > limit:
                    # A JPEG can be decoded straight to 1/2, 1/4 or 1/8 size.
                    s = (limit / 4.0 / (w * h)) ** 0.5
                    im.draft(None, (max(1, int(w * s)), max(1, int(h * s))))
                    w, h = im.size
                cost = 1 if im.mode in ("1", "L") else 2 if im.mode.startswith("I;16") else 4
                if w * h * cost > REFUSE_BYTES:
                    raise _too_large(label, size)
                try:
                    # (Pillow turns a TIFF upright by itself while reading it; turning it
                    # here as well would leave it upside down or on its side.)
                    turn = None if fmt == "TIFF" else _EXIF_TURNS.get(im.getexif().get(0x0112))
                except Exception:
                    turn = None
                out.append(_pil_to_bgr(im, limit, turn))
            return out, size
    except (ExtractError, MemoryError):
        raise
    except Exception:
        return None, size


# EXIF orientation (how the phone was held) -> the turn that puts the picture upright.
_EXIF_TURNS = {} if Image is None else {
    2: Image.FLIP_LEFT_RIGHT, 3: Image.ROTATE_180, 4: Image.FLIP_TOP_BOTTOM, 5: Image.TRANSPOSE,
    6: Image.ROTATE_270, 7: Image.TRANSVERSE, 8: Image.ROTATE_90}


def _pil_to_bgr(im, limit, turn=None):
    """A Pillow image of any mode as a BGR array of at most ``limit`` pixels."""
    mode = im.mode
    if mode in ("I", "F") or mode.startswith("I;16"):
        # 16-bit scans and float images: bring the brightest value to white.
        arr = np.asarray(im)
        if arr.dtype.byteorder == ">":
            arr = arr.astype(arr.dtype.newbyteorder("="))
        lo, hi = float(np.nanmin(arr)), float(np.nanmax(arr))
        if not np.isfinite(lo) or not np.isfinite(hi) or lo < 0:
            arr = np.nan_to_num(arr.astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)
            arr = arr - min(float(arr.min()), 0.0)
            lo, hi = 0.0, float(arr.max())
        scale = 1.0
        if hi > 255.0 or mode == "F":
            scale = 255.0 / (65535.0 if mode != "F" and 32767 < hi <= 65535 else max(hi, 1e-6))
        grey = cv2.convertScaleAbs(arr, alpha=scale)
        if turn is not None:
            grey = np.asarray(Image.fromarray(grey).transpose(turn))
        return cv2.cvtColor(np.ascontiguousarray(grey), cv2.COLOR_GRAY2BGR)
    if mode == "1":
        im = im.convert("L")
    elif "A" in im.getbands() or mode in ("RGBa", "La") or "transparency" in im.info:
        im = im.convert("RGBA")
    elif mode not in ("L", "RGB"):
        im = im.convert("RGB")
    w, h = im.size
    if w * h > limit:                  # shrink before anything else, to save memory
        s = (limit / float(w * h)) ** 0.5
        im = im.resize((max(1, int(w * s)), max(1, int(h * s))), Image.BOX)
    if turn is not None:
        im = im.transpose(turn)
    if im.mode == "RGBA":
        # Note-taking apps export ink on a transparent page: put it on white,
        # or on black when the ink itself is light (a dark-mode export).
        page = 255
        step = max(1, max(im.size) // 1000)
        small = np.asarray(im.resize((max(1, im.size[0] // step), max(1, im.size[1] // step)),
                                     Image.NEAREST))
        opaque = small[:, :, 3] > 128
        if opaque.any() and opaque.mean() < 0.5:
            ink = small[:, :, :3][opaque]
            if float(np.median(ink.max(axis=1))) > 170 and float(np.median(ink.min(axis=1))) > 110:
                page = 0
        flat = Image.new("RGB", im.size, (page, page, page))
        flat.paste(im, mask=im.getchannel("A"))
        im = flat
    arr = np.asarray(im)
    if arr.ndim == 2:
        return cv2.cvtColor(np.ascontiguousarray(arr), cv2.COLOR_GRAY2BGR)
    return cv2.cvtColor(np.ascontiguousarray(arr), cv2.COLOR_RGB2BGR)


def _decode_opencv(data, label, size=None):
    """Fallback decoder: pictures Pillow gives up on (for example a photo cut
    short by an interrupted copy) and very large JPEGs."""
    flags = cv2.IMREAD_COLOR
    if _is_jpeg(data):
        size = _jpeg_size(data) or size
        pixels = size[0] * size[1] if size else 0
        if pixels > REFUSE_JPEG_PIXELS:
            raise _too_large(label, size)
        if pixels > 4 * MAX_PIXELS:
            flags = cv2.IMREAD_REDUCED_COLOR_4
        elif pixels > MAX_PIXELS:
            flags = cv2.IMREAD_REDUCED_COLOR_2
    elif size and size[0] * size[1] * 3 > REFUSE_BYTES:
        raise _too_large(label, size)
    try:
        img = cv2.imdecode(np.frombuffer(data, np.uint8), flags)
    except cv2.error:
        img = None
    if img is None or img.size == 0:
        return None
    if img.dtype != np.uint8:
        img = cv2.convertScaleAbs(img, alpha=255.0 / max(float(img.max()), 1.0))
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    elif img.shape[2] == 4:
        img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
    elif img.shape[2] != 3:
        return None
    return [img]


def _jpeg_size(data):
    """(width, height) from a JPEG's frame header, or None."""
    i, n = 2, len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xFF, 0x00) or 0xD0 <= marker <= 0xD9:
            i += 1 if marker == 0xFF else 2
            continue
        length = (data[i + 2] << 8) | data[i + 3]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return ((data[i + 7] << 8) | data[i + 8], (data[i + 5] << 8) | data[i + 6])
        if marker == 0xDA or length < 2:
            return None
        i += 2 + length
    return None
