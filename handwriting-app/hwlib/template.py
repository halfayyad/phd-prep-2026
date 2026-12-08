"""Printable handwriting template: geometry and PDF generation."""
import pymupdf

from .charset import TEMPLATE_CHARS

PAGE_W, PAGE_H = 595.0, 842.0           # A4 in points
MARK = 24.0                              # corner marker size
MARK_INSET = 30.0
# Centres of the four corner markers: TL, TR, BR, BL.
MARK_CENTRES = [
    (MARK_INSET + MARK / 2, MARK_INSET + MARK / 2),
    (PAGE_W - MARK_INSET - MARK / 2, MARK_INSET + MARK / 2),
    (PAGE_W - MARK_INSET - MARK / 2, PAGE_H - MARK_INSET - MARK / 2),
    (MARK_INSET + MARK / 2, PAGE_H - MARK_INSET - MARK / 2),
]
# An extra, smaller square next to the top-left marker fixes the orientation.
ORIENT_RECT = (MARK_INSET + MARK + 8, MARK_INSET + 6, MARK_INSET + MARK + 20, MARK_INSET + 18)
# Page number, as a row of filled / empty squares.
BITS = 6
BIT_SIZE = 10.0
BIT_X0, BIT_Y0, BIT_STEP = 400.0, 37.0, 18.0

COLS, ROWS = 9, 11
GRID_X0, GRID_Y0 = 50.0, 84.0
CELL_W = (PAGE_W - 2 * GRID_X0) / COLS
CELL_H = (PAGE_H - GRID_Y0 - 70.0) / ROWS
BASELINE_FRAC = 0.66                     # baseline position inside a cell
XHEIGHT_FRAC = 0.40                      # dashed x-height guide
LABEL_W, LABEL_H = 14.0, 13.0            # top-left corner reserved for the label
PER_PAGE = COLS * ROWS


def n_pages():
    return -(-len(TEMPLATE_CHARS) // PER_PAGE)


def bit_rect(i):
    x = BIT_X0 + i * BIT_STEP
    return (x, BIT_Y0, x + BIT_SIZE, BIT_Y0 + BIT_SIZE)


def cell_rect(k):
    r, c = divmod(k, COLS)
    x, y = GRID_X0 + c * CELL_W, GRID_Y0 + r * CELL_H
    return (x, y, x + CELL_W, y + CELL_H)


def page_chars(page_no):
    return TEMPLATE_CHARS[page_no * PER_PAGE:(page_no + 1) * PER_PAGE]


def build_template_pdf():
    """Return the template as PDF bytes."""
    doc = pymupdf.open()
    math_font, text_font = pymupdf.Font("math"), pymupdf.Font("notos")
    grey, guide, label = (0.80,) * 3, (0.62, 0.80, 1.0), (0.70,) * 3
    for p in range(n_pages()):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_font(fontname="hwmath", fontbuffer=math_font.buffer)
        page.insert_font(fontname="hwtext", fontbuffer=text_font.buffer)
        for cx, cy in MARK_CENTRES:
            page.draw_rect(pymupdf.Rect(cx - MARK / 2, cy - MARK / 2, cx + MARK / 2, cy + MARK / 2),
                           color=None, fill=(0, 0, 0))
        page.draw_rect(pymupdf.Rect(*ORIENT_RECT), color=None, fill=(0, 0, 0))
        for i in range(BITS):
            on = (p + 1) >> i & 1
            page.draw_rect(pymupdf.Rect(*bit_rect(i)), color=grey, width=0.5,
                           fill=(0, 0, 0) if on else None)
        page.insert_text((110, 46), f"Handwriting template   page {p + 1} of {n_pages()}",
                         fontname="hwtext", fontsize=10, color=(0.45,) * 3)
        page.insert_text((GRID_X0, 72),
                         "Write each character once in its box with a dark pen, sitting on the blue line "
                         "(tails go below it). Leave a box empty to skip it.",
                         fontname="hwtext", fontsize=7.5, color=(0.45,) * 3)
        for k, ch in enumerate(page_chars(p)):
            x0, y0, x1, y1 = cell_rect(k)
            page.draw_rect(pymupdf.Rect(x0, y0, x1, y1), color=grey, width=0.6)
            by = y0 + CELL_H * BASELINE_FRAC
            page.draw_line((x0 + 3, by), (x1 - 3, by), color=guide, width=0.7)
            xy = y0 + CELL_H * XHEIGHT_FRAC
            page.draw_line((x0 + 3, xy), (x1 - 3, xy), color=guide, width=0.4, dashes="[2 3] 0")
            font = "hwmath" if math_font.has_glyph(ord(ch)) else "hwtext"
            page.insert_text((x0 + 2.5, y0 + 9.5), ch, fontname=font, fontsize=9, color=label)
        page.insert_text((GRID_X0 + 20, PAGE_H - 40),
                         "Print at 100% scale. Scan or photograph the whole page, flat, with all four black squares visible.",
                         fontname="hwtext", fontsize=7.5, color=(0.45,) * 3)
    return doc.tobytes(deflate=True)
