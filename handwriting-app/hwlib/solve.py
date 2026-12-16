"""Questions to answers: Claude solves them in LaTeX, which is then typeset on
a small page and written out by hand on a full sheet (see render.convert_pdf).
"""
import base64
import io
import os
import re
import socket
import struct
import threading
import time

import numpy as np
import pymupdf
from PIL import Image, ImageOps, UnidentifiedImageError

MODEL = "claude-opus-5-5"
EFFORT, FIX_EFFORT = "high", "medium"
MAX_TOKENS = 128000                    # the most Claude Opus 5.5 writes in one reply (thinking included)
FALLBACKS = "server-side-fallback-2026-07-01"   # beta: a declined request is retried on another model
TRIES = 4                              # a request Anthropic turns away for now (busy...) is sent up to 4 times
CHARS_PER_TOKEN = 4                    # for the least a reply cut off cost: what it wrote, in tokens
PIECE = 16 * 1024                      # bytes of the questions sent at a time: Stop is heard between pieces
STOP_WAIT = 3                          # seconds Stop waits for the start of a reply that is coming (its cost)
# Dollars per million tokens (input, output), for the estimate shown after a run.
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-opus-5": (5.0, 25.0), "claude-opus-4-8": (5.0, 25.0),
          "claude-opus-4-7": (5.0, 25.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-sonnet-5": (2.0, 10.0),
          "claude-fable-5-2": (8.0, 40.0)}
MAX_PDF_PAGES = 100
MAX_TEXT = 200_000                     # characters of questions typed or in a text file
IMAGE_SIDE = 2000                      # pixels: larger pictures are made smaller before sending
MAX_REQUEST = 30 * 2**20               # bytes of questions as sent (Anthropic takes at most 32 MB a request)

BASE_PT = 10.95                        # the answers are typeset in 11pt LaTeX...
SHEETS = {"letter": (8.5, 11.0), "a4": (8.27, 11.69)}
MARGIN_IN = 1.0                        # ...with these margins on the full sheet
HEADSEP_PT, FOOTSKIP_PT = 25.0, 30.0   # LaTeX's own, between the text and the header or page number
EDGE_IN = 0.25                         # on the sheet, the least room between its edge and a header or page
                                       # number: printers leave about 0.17in unprinted

MACROS = r"""\providecommand{\R}{\mathbb{R}}
\providecommand{\N}{\mathbb{N}}
\providecommand{\Z}{\mathbb{Z}}
\providecommand{\Q}{\mathbb{Q}}
\providecommand{\C}{\mathbb{C}}
\providecommand{\E}{\mathbb{E}}
\providecommand{\Var}{\operatorname{Var}}
\providecommand{\Cov}{\operatorname{Cov}}
\providecommand{\argmax}{\operatorname*{arg\,max}}
\providecommand{\argmin}{\operatorname*{arg\,min}}
\providecommand{\abs}[1]{\left|#1\right|}
\providecommand{\norm}[1]{\left\|#1\right\|}"""

# Characters LaTeX would stop at if they were typed as they are.
UNICODE = {"≤": r"\le", "≥": r"\ge", "≠": r"\ne", "≈": r"\approx", "≡": r"\equiv", "×": r"\times",
           "÷": r"\div", "±": r"\pm", "∓": r"\mp", "∞": r"\infty", "→": r"\to", "←": r"\leftarrow",
           "↦": r"\mapsto", "⇒": r"\Rightarrow", "⇐": r"\Leftarrow", "⇔": r"\Leftrightarrow",
           "∈": r"\in", "∉": r"\notin", "⊂": r"\subset", "⊆": r"\subseteq", "⊃": r"\supset",
           "⊇": r"\supseteq", "∪": r"\cup", "∩": r"\cap", "∅": r"\emptyset", "∀": r"\forall",
           "∃": r"\exists", "¬": r"\neg", "∧": r"\wedge", "∨": r"\vee", "∑": r"\sum", "∏": r"\prod",
           "∫": r"\int", "√": r"\surd", "∂": r"\partial", "∇": r"\nabla", "·": r"\cdot", "∘": r"\circ",
           "−": "-", "′": "'", "⋯": r"\cdots", "…": r"\ldots", "°": r"^\circ", "∝": r"\propto",
           "α": r"\alpha", "β": r"\beta", "γ": r"\gamma", "δ": r"\delta", "ε": r"\varepsilon",
           "ζ": r"\zeta", "η": r"\eta", "θ": r"\theta", "ι": r"\iota", "κ": r"\kappa", "λ": r"\lambda",
           "μ": r"\mu", "ν": r"\nu", "ξ": r"\xi", "π": r"\pi", "ρ": r"\rho", "σ": r"\sigma", "τ": r"\tau",
           "υ": r"\upsilon", "φ": r"\varphi", "χ": r"\chi", "ψ": r"\psi", "ω": r"\omega", "Γ": r"\Gamma",
           "Δ": r"\Delta", "Θ": r"\Theta", "Λ": r"\Lambda", "Ξ": r"\Xi", "Π": r"\Pi", "Σ": r"\Sigma",
           "Φ": r"\Phi", "Ψ": r"\Psi", "Ω": r"\Omega"}

PREAMBLE = r"""\documentclass[11pt]{article}
\usepackage[paperwidth=%(w).3fin,paperheight=%(h).3fin,margin=%(m).3fin,headheight=%(headheight).2fpt,headsep=%(headsep).2fpt,footskip=%(footskip).2fpt%(include)s]{geometry}
\usepackage{amsmath,amssymb,amsthm,bm}
\setlength{\parindent}{0pt}
\setlength{\parskip}{0.5\baselineskip}
\allowdisplaybreaks
\sloppy
%(macros)s
%(unicode)s
\begin{document}
"""

SYSTEM = """You solve the questions the user sends and write the complete solutions in LaTeX. The \
solutions are typeset and then written out in the user's own handwriting, so write them as careful \
handwritten work reads: complete, correct, and step by step, with short explanations in words where \
they help.

Reply with the body of the document only: what goes between \\begin{{document}} and \\end{{document}}. \
Do not write a preamble, \\documentclass, \\usepackage or \\begin{{document}}, and do not put the LaTeX \
in Markdown code fences. The preamble loads amsmath, amssymb, amsthm and bm, and defines \\R, \\N, \\Z, \
\\Q, \\C, \\E, \\Var, \\Cov, \\argmax, \\argmin, \\abs{{...}} and \\norm{{...}}; no other packages can be used.

The page is narrow, because the writing is large: a line holds about {chars} characters of text. So:
- Break every calculation into short steps, one per line, using align* (with & before the = sign) or \
gather*. Keep each line of mathematics to about {math} symbols, and split longer expressions over \
several lines; nothing may be wider than the line.
- Begin each question with \\section*{{Question N}}, using the question's own number or name, and each \
part of a question with its label in bold at the start of a paragraph, such as \\textbf{{(a)}}.
- Use no tables, figures, pictures, colours, boxes, footnotes, TikZ, \\includegraphics, or list \
environments (enumerate, itemize).
- Write ASCII only: use LaTeX commands for symbols, Greek letters and accents.
{copy}
If a question cannot be answered from what was sent (a figure or table it refers to is missing, say), \
say so briefly in its place and answer the others."""

COPY = {True: "- Before each answer, copy the question's full statement, then write the solution under it.",
        False: "- Do not copy the questions out: write the answers only."}

FIX_SYSTEM = """You fix LaTeX that does not typeset. You get the body of a document (what goes between \
\\begin{{document}} and \\end{{document}}) and what went wrong when it was typeset with pdflatex. Reply \
with the whole corrected body and nothing else: no preamble, no explanations, no Markdown code fences. \
Change only what the problems need. The preamble loads amsmath, amssymb, amsthm and bm, and defines \
\\R, \\N, \\Z, \\Q, \\C, \\E, \\Var, \\Cov, \\argmax, \\argmin, \\abs{{...}} and \\norm{{...}}; no other \
packages can be used. A line of the page holds about {chars} characters of text, so a line that is too \
wide must be split over several lines (in align* or gather*), not shrunk."""


class SolveError(Exception):
    """Something the user can read: why the questions could not be solved.
    ``dollars``: what the requests that failed cost all the same; ``floor``:
    whether that is only the least they cost (a reply that broke off)."""

    def __init__(self, message, dollars=0.0, floor=False):
        super().__init__(message)
        self.dollars = dollars
        self.floor = floor


class Unfinished(SolveError):
    """Claude's reply ended before it had finished one answer: what it wrote
    (``body``) is kept to be looked at, not typeset, nor sent back to Claude
    for corrections."""

    def __init__(self, message, dollars, floor, body):
        super().__init__(message, dollars, floor)
        self.body = body


class Stopped(Exception):
    """The user stopped the run.  ``dollars``: the least the request that was
    cut off costs (the questions it had read, and what it had written);
    ``text``: what it had written.  solve() adds ``body`` and ``note``: the
    answers kept for typesetting, and what to tell the user about them.
    ``note`` is also set when the questions had all been sent but what reading
    them cost was not known yet."""

    def __init__(self, dollars=0.0, text="", note=None):
        super().__init__("stopped")
        self.dollars = dollars
        self.text = text
        self.body = None
        self.note = note


def page_furniture(margin_pt, base, k, header=True):
    """Where the header and the page number go on a small page with margins
    of ``margin_pt`` points, for text of ``base`` points written ``k`` times
    larger: as far from the text as LaTeX puts them, or nearer where the
    margin is narrow, so that they stay at least EDGE_IN from the edge of the
    sheet; where that leaves too little room, inside the margin (geometry's
    includehead, includefoot).  The header gets room for a line of text, as
    fancyhdr needs, and the page number a line below the text and more: a
    page can end with a display that reaches below the line (a fraction's
    denominator), and the page number would then read as part of it.
    Without a ``header`` (the answers have none), no room is kept for one.
    sizeSnippet in static/app.js does the same: keep the two in step."""
    room = 1.25 * base + 1
    below = room + 0.6 * base                       # the least footskip: a line, and a display's depth
    edge = EDGE_IN * 72 / k
    include = ""
    headsep = min(HEADSEP_PT, 0.4 * margin_pt)
    head_fits = margin_pt - edge - room             # the most headsep can be, the header staying in the margin
    if head_fits >= 0.4 * base:
        headsep = min(headsep, head_fits)
    elif header:
        include += ",includehead"
    footskip = max(below, min(FOOTSKIP_PT, 0.6 * margin_pt))
    foot_fits = margin_pt - edge - 0.3 * base       # the most footskip can be (0.3 for the figures' depth)
    if foot_fits >= below:
        footskip = min(footskip, foot_fits)
    else:
        include += ",includefoot"
    return {"headheight": room, "headsep": headsep, "footskip": footskip, "include": include}


def layout(size_pt, sheet):
    """The small page that, written on a full ``sheet``, gives writing of
    ``size_pt`` points: (geometry for the preamble, characters per line)."""
    k = size_pt / BASE_PT
    w, h = SHEETS.get(sheet, SHEETS["letter"])
    chars = int((w - 2 * MARGIN_IN) * 72 / k / (0.5 * BASE_PT))
    return dict({"w": w / k, "h": h / k, "m": MARGIN_IN / k}, **page_furniture(MARGIN_IN * 72 / k, BASE_PT, k, header=False)), chars


# Claude's LaTeX goes through clean_body before it is typeset.  Besides tidying
# it, that takes out the ways LaTeX has of reading or writing other files,
# running programs, or making such a command out of plain text (\csname, ^^5c,
# a changed \catcode, \begin{\name}), to make it harder for text slipped into
# the questions to get the answers to show a file of this computer.  It is not
# complete (README, Safety).  The TeX run itself is restricted too (see
# tex.run_latex).
_FORBIDDEN = frozenset("""read readline write immediate special catcode lccode uccode lowercase uppercase
MakeLowercase MakeUppercase MakeTitlecase csname endcsname lastnamedcs begincsname ifcsname scantokens
scantextokens makeatletter makeatother ExplSyntaxOn ExplSyntaxOff UseName ExpandArgs csuse usepackage
RequirePackage documentclass LoadClass LoadClassWithOptions endinput verbatiminput directlua latelua
write18 ShellEscape primitive newwrite newread closein closeout errorstopmode scrollmode pausing
interactionmode NewEnvironmentCopy RenewEnvironmentCopy DeclareEnvironmentCopy NewCommandCopy
RenewCommandCopy DeclareCommandCopy""".split())
_FORBIDDEN_START = ("pdf", "xetex", "lua", "include", "write", "openin", "openout")
_FORBIDDEN_PART = ("input", "file", "@")                    # \InputIfFileExists, \filecontents, \@@input...
_FORBIDDEN_FOLDED = frozenset(n.lower() for n in _FORBIDDEN)
_TOKEN = re.compile(r"\\([A-Za-z@]+|.)", re.S)              # a command, or a backslash and one character
_ENVIRONMENT_NAME = re.compile(r"\s*\{([A-Za-z]+\*?)\}")
_CARETS = re.compile(r"\^(?=\^)")                           # ^^5c is a backslash to TeX, ^^75 a u
_GROUP_START = re.compile(r"\s*(?:\[[^\[\]{}]*\]\s*)*\{")


def _forbidden(name):
    folded = name.lower()
    return (folded in _FORBIDDEN_FOLDED or folded.startswith(_FORBIDDEN_START)
            or any(part in folded for part in _FORBIDDEN_PART))


def _skip_argument(text, i):
    """Where the argument of a command taken out ends: its [options] and {name}
    go with it, rather than being printed (``i`` if there is none)."""
    m = _GROUP_START.match(text, i)
    if m is None:
        return i
    depth, j = 1, m.end()
    while j < len(text):
        ch = text[j]
        if ch == "\\":
            j += 2
            continue
        depth += {"{": 1, "}": -1}.get(ch, 0)
        j += 1
        if depth == 0:
            return j
    return i                                             # not closed: left as it is


def _safe(text):
    """``text`` with the commands that reach outside the document taken out."""
    out, i = [], 0
    while True:
        m = _TOKEN.search(text, i)
        if m is None:
            out.append(text[i:])
            break
        out.append(text[i:m.start()])
        i = m.end()
        name = m.group(1)
        if name in ("begin", "end"):
            # \begin{name} runs the command \name (and \end{name} runs \endname): only plain
            # names that are none of the above (\begin{\x}, \begin\x or \begin{#1} could be any).
            arg = _ENVIRONMENT_NAME.match(text, i)
            if arg and not _forbidden(arg.group(1).rstrip("*")):
                out.append(m.group(0) + arg.group(0))
                i = arg.end()
            elif arg:
                i = _skip_argument(text, arg.end()) if name == "begin" else arg.end()
        elif (name[0].isalpha() or name[0] == "@") and _forbidden(name):
            i = _skip_argument(text, i)
        else:
            out.append(m.group(0))
    # Last, so that taking a command out cannot join two carets into ^^ (as ^\input^5c would).
    # In mathematics ^{}{}^ is two empty superscripts, where ^{}^ would be a double one.
    return _CARETS.sub("^{}{}", "".join(out))


_OPERATOR = re.compile(r"\\DeclareMathOperator(\*?)\s*(\{\s*\\[A-Za-z]+\s*\}|\\[A-Za-z]+)\s*"
                       r"(\{(?:[^{}]|\{[^{}]*\})*\})")
_PREAMBLE_LINES = re.compile(r"^[ \t]*\\(?:documentclass|usepackage|RequirePackage|geometry|pagestyle|"
                             r"title|author|date)\b.*$", re.M)
_TITLE = re.compile(r"\\maketitle\b")                       # its \title is taken out with the preamble


def clean_body(text):
    """The body Claude (or the user) wrote, made ready for the preamble.

    Everything stays in the body, where Claude and the user see it: a whole
    document's own definitions are moved in front of its body (its classes and
    packages are dropped), and definitions that LaTeX takes only before
    \\begin{document} are rewritten into ones that work anywhere."""
    fence = re.search(r"```[a-zA-Z]*[ \t]*\n(.*?)(?:```|\Z)", text, re.S)
    if fence:
        text = fence.group(1)
    doc = re.search(r"\\begin\{document\}(.*?)(?:\\end\{document\}|\Z)", text, re.S)
    if doc:
        head = text[:doc.start()]
        head = re.sub(r"\\(?:documentclass|usepackage|RequirePackage)\s*(?:\[[^\]]*\])?\s*\{[^}]*\}", "", head)
        text = head + "\n" + doc.group(1)
    text = _TITLE.sub("", _PREAMBLE_LINES.sub("", text))
    # \DeclareMathOperator works only in the preamble; this does the same anywhere.
    text = _OPERATOR.sub(lambda m: "\\DeclareRobustCommand{%s}{\\operatorname%s%s}" % (
        m.group(2).strip("{} \t"), m.group(1), m.group(3)), text)
    # \newcommand in the body would stop at a name the preamble defines already.
    text = re.sub(r"\\newcommand(\*?)", r"\\DeclareRobustCommand\1", text)
    text = _safe(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def document(body, size_pt, sheet):
    """The LaTeX source for a body: (source, line of the source the body starts on)."""
    geometry, _ = layout(size_pt, sheet)
    unicode = "\n".join(r"\DeclareUnicodeCharacter{%04X}{\ensuremath{%s}}" % (ord(c), cmd)
                        for c, cmd in UNICODE.items())
    head = PREAMBLE % dict(geometry, macros=MACROS, unicode=unicode)
    return head + body + "\\end{document}\n", head.count("\n") + 1


def question_blocks(files, text):
    """The questions as content for Claude: PDFs, pictures and text."""
    blocks = []
    for name, data in files:
        lower = name.lower()
        if data[:5] == b"%PDF-":
            try:
                pages = len(pymupdf.open(stream=data, filetype="pdf"))
            except Exception:
                raise SolveError(f"{name}: this PDF could not be opened.") from None
            if pages > MAX_PDF_PAGES:
                raise SolveError(f"{name} has {pages} pages; send at most {MAX_PDF_PAGES} pages at a time.")
            blocks.append({"type": "document", "source": {
                "type": "base64", "media_type": "application/pdf",
                "data": base64.standard_b64encode(data).decode("ascii")}})
        elif lower.endswith((".heic", ".heif")):
            raise SolveError(f"{name}: iPhone HEIC pictures cannot be read. Send it as a JPG instead "
                             "(on the iPhone: Settings > Camera > Formats > Most Compatible).")
        elif lower.endswith((".txt", ".tex", ".md")) or not _is_image(data):
            try:
                words = data.decode("utf-8")
            except UnicodeDecodeError:
                if lower.endswith((".txt", ".tex", ".md")):
                    words = data.decode("latin-1")
                else:
                    raise SolveError(f"{name}: send questions as a PDF, a picture (JPG or PNG) "
                                     "or a text file.") from None
            if words.strip():
                blocks.append({"type": "text", "text": f"Questions from the file {name}:\n\n{words[:MAX_TEXT]}"})
        else:
            blocks.append({"type": "image", "source": {
                "type": "base64", "media_type": "image/jpeg", "data": _picture(data, name)}})
    if text and text.strip():
        blocks.append({"type": "text", "text": "Questions:\n\n" + text.strip()[:MAX_TEXT]})
    if not blocks:
        raise SolveError("Choose a file with the questions, or type them in.")
    sent = sum(len(b["source"]["data"]) if "source" in b else len(b["text"].encode("utf-8")) for b in blocks)
    if sent > MAX_REQUEST:
        raise SolveError(f"The questions are too large to send at once: about {sent / 2**20:.0f} MB as sent, "
                         f"and Anthropic takes {MAX_REQUEST // 2**20} MB at most. Send fewer pages at a time "
                         "(a PDF grows by a third as it is sent).")
    return blocks


def _is_image(data):
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
        return True
    except Exception:
        return False


def _picture(data, name):
    """A photo or scan as base64 JPEG, no larger than the API needs."""
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            im = ImageOps.exif_transpose(im)
            if im.mode.startswith("I") or im.mode == "F":
                # 16-bit (or deeper) greys: scaled to 8 bits, not clipped (which turns it all white).
                grey = np.asarray(im, dtype=np.float64)
                top = float(grey.max()) if grey.size else 0.0
                if top > 255:
                    grey = grey * (255.0 / top)
                im = Image.fromarray(np.clip(grey, 0, 255).astype(np.uint8), "L")
            elif im.mode not in ("RGB", "L"):
                back = Image.new("RGB", im.size, "white")
                rgba = im.convert("RGBA")
                back.paste(rgba, mask=rgba.split()[3])
                im = back
            im.thumbnail((IMAGE_SIDE, IMAGE_SIDE))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=90)
    except (UnidentifiedImageError, OSError, ValueError):
        raise SolveError(f"{name}: this picture could not be read.") from None
    return base64.standard_b64encode(buf.getvalue()).decode("ascii")


def _tokens_cost(usage, model):
    price_in, price_out = PRICES.get(model or MODEL, PRICES[MODEL])
    get = lambda key: getattr(usage, key, None) or 0                      # noqa: E731
    tokens_in = get("input_tokens") + 1.25 * get("cache_creation_input_tokens") + 0.1 * get("cache_read_input_tokens")
    return (tokens_in * price_in + get("output_tokens") * price_out) / 1e6


def cost(usage, model):
    """Dollars a response cost, by Anthropic's list prices.  After a fallback to
    another model, ``usage.iterations`` holds each attempt (the declined one
    too), each billed at its own model's price; the top-level usage holds only
    the attempt that answered."""
    tries = [it for it in (getattr(usage, "iterations", None) or [])
             if getattr(it, "type", None) in ("message", "fallback_message")]
    if tries:
        return sum(_tokens_cost(it, getattr(it, "model", None) or MODEL) for it in tries)
    return _tokens_cost(usage, model)


def _ask(client, system, content, effort, progress, stopped):
    """One request, streamed: (the text of the reply, dollars, how it ended:
    None when it was finished, "max_tokens" when it was cut off there, or
    "broken" when the reply ended before Anthropic said it was finished; then
    dollars counts only what is known of it).

    A request Anthropic turns away for now (busy, a rate limit, a fault of its
    own), or that cannot reach it, is sent again, up to TRIES times in all.
    That is done here rather than by the library for Claude, so that Stop also
    works while it waits to send it again, and a stopped request is not sent
    again.  ``progress(phase, n)`` is told what happens."""
    for attempt in range(TRIES):
        if stopped():
            raise Stopped()
        try:
            return _ask_once(client, system, content, effort, progress, stopped)
        except Stopped:
            raise
        except Exception as exc:                            # noqa: BLE001 - sent again, or passed on
            wait = _retry_wait(exc, attempt)
            if wait is None or attempt == TRIES - 1:
                raise
        progress("waiting", attempt + 2)
        end = time.monotonic() + wait
        while time.monotonic() < end:
            if stopped():
                raise Stopped()
            time.sleep(0.2)
        progress("sending", attempt + 2)
    raise AssertionError("not reached")


def _retry_wait(exc, attempt):
    """Seconds to wait before sending a request again that failed with ``exc``,
    or None if it is not to be sent again.  As the library for Claude would:
    only a request that Anthropic turned away before its reply began (busy, a
    rate limit, a fault of its own) or that could not reach it, never a reply
    that broke off (that one is paid for)."""
    if getattr(exc, "began", False):
        return None
    try:
        import anthropic
    except ImportError:
        return None
    headers = {}
    if isinstance(exc, anthropic.APIStatusError):
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None) or {}
        told = headers.get("x-should-retry")
        if told == "false" or (told != "true" and exc.status_code not in (408, 409, 429)
                               and exc.status_code < 500):
            return None
    elif not isinstance(exc, anthropic.APIConnectionError):
        return None
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        try:
            after = float(headers.get(name)) * scale
        except (TypeError, ValueError):
            continue
        if after > 0:
            return min(after, 60.0)
    return min(0.5 * 2 ** attempt, 8.0)


class _Abandoned(Exception):
    """Raised in a request's own thread: Stop came before the questions were all sent."""


class _Recording:
    """The library's network backend, which hands each connection it opens to
    ``opened`` (see _ask_once) before it is used."""

    def __init__(self, backend, opened):
        self._backend, self._opened = backend, opened

    def connect_tcp(self, *args, **kwargs):
        stream = self._backend.connect_tcp(*args, **kwargs)
        self._opened(stream)
        return stream

    def __getattr__(self, name):
        return getattr(self._backend, name)


def _ask_once(client, system, content, effort, progress, stopped):
    """One try of _ask.  The request runs in a thread of its own, so that Stop
    works at once, even while Claude thinks and nothing arrives (the stream
    then carries only pings, which the library does not pass on).

    Stop never closes the request's connection from here: a socket closed in
    one thread while another still uses it frees its number, which the next
    file or connection opened may get, and then receive what the other thread
    goes on writing.  Instead it shuts the connection down through a second
    handle on it (see _twin), taken as it is opened, which wakes the request's
    thread wherever it waits; that thread closes it.  The questions are sent
    in pieces, and none is sent once Stop is pressed: questions still being
    sent never reach Anthropic whole, and cost nothing.  Once the last piece
    has gone, Anthropic reads them and charges for it; if its reply has begun
    to come, Stop waits a moment for the start of it, which says what."""
    import anthropic
    import httpx2
    box, done, lock = {"parts": [], "twins": []}, threading.Event(), threading.Lock()

    class Pieces(httpx2.SyncByteStream):
        def __init__(self, data):
            self.data = data

        def __iter__(self):
            for start in range(0, len(self.data), PIECE):
                with lock:                       # Stop sees either this piece unsent, or the last one sent
                    if box.get("abandoned"):
                        raise _Abandoned()
                    if start + PIECE >= len(self.data):
                        box["sent"] = True       # the last piece: once it is written, Anthropic has them all
                yield self.data[start:start + PIECE]

    def opened(stream):
        twin = _twin(stream.get_extra_info("socket"))
        with lock:
            if twin is not None:
                box["twins"].append(twin)
            abandoned = box.get("abandoned")
        if abandoned:                            # stopped while the connection was being made
            _close(stream)
            raise _Abandoned()

    def on_request(request):
        request.stream = Pieces(request.read())

    def on_response(response):
        with lock:
            box["responded"] = True
            if box["twins"]:
                return
        network = response.extensions.get("network_stream")     # if opened() was not told (see below)
        twin = _twin(network.get_extra_info("socket")) if network is not None else None
        with lock:
            if twin is not None:
                box["twins"].append(twin)

    def shut():
        # Reset once closed (SO_LINGER 1, 0): what the system still holds to send is dropped, so
        # questions not yet all delivered do not reach Anthropic whole, whatever had been queued.
        linger = struct.pack("HH" if os.name == "nt" else "ii", 1, 0)
        with lock:
            for twin in box["twins"]:
                try:
                    twin.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                except OSError:
                    pass
                try:
                    twin.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    http = anthropic.DefaultHttpxClient(event_hooks={"request": [on_request], "response": [on_response]})
    # Each connection the library opens is handed to opened(): through the backend of its pools
    # (not a documented part of the library: without it, the reply's connection is taken when it
    # begins to come, from its "network_stream").
    for transport in [getattr(http, "_transport", None), *getattr(http, "_mounts", {}).values()]:
        pool = getattr(transport, "_pool", None)
        backend = getattr(pool, "_network_backend", None)
        if backend is not None and hasattr(backend, "connect_tcp"):
            pool._network_backend = _Recording(backend, opened)

    def work():
        written = 0
        try:
            if box.get("abandoned"):
                return
            with client.with_options(max_retries=0, http_client=http).beta.messages.stream(
                    model=MODEL, max_tokens=MAX_TOKENS, system=system,
                    thinking={"type": "adaptive"}, output_config={"effort": effort},
                    messages=[{"role": "user", "content": content}],
                    betas=[FALLBACKS], fallbacks="default") as stream:
                for event in stream:
                    if event.type == "message_start":
                        box["started"] = event.message          # what it costs is known from here
                    if box.get("abandoned"):
                        return
                    if event.type == "content_block_start":
                        if event.content_block.type in ("thinking", "redacted_thinking"):
                            progress("thinking", written)
                    elif event.type == "text":
                        box["parts"].append(event.text)
                        written += len(event.text)
                        progress("writing", written)
                    elif event.type == "message_stop":
                        box["complete"] = True
                box["final"] = stream.get_final_message()
        except BaseException as exc:                     # noqa: BLE001 - handed to the caller
            box["error"] = exc
        finally:
            _close(http)
            with lock:
                twins, box["twins"] = box["twins"], []
            _close(*twins)
            done.set()

    threading.Thread(target=work, daemon=True).start()
    while not done.wait(0.2):
        if stopped():
            with lock:
                box["abandoned"] = True
                sent = box.get("sent")
            waited = 0.0
            while sent and box.get("responded") and "started" not in box and not done.is_set() and waited < STOP_WAIT:
                time.sleep(0.1)                   # its reply is coming: the start of it says what reading cost
                waited += 0.1
            shut()
            if box.get("responded"):
                done.wait(2.0)                    # what had arrived when it was cut off is counted
            note = None
            if sent and "started" not in box:
                note = ("The questions had all been sent when you stopped, so Anthropic may charge for "
                        "reading them; it had not said how much.")
            raise Stopped(_least_cost(box), "".join(box["parts"]), note)
    if stopped():
        dollars = cost(box["final"].usage, box["final"].model) if "final" in box else _least_cost(box)
        raise Stopped(dollars, "".join(box["parts"]))
    if "error" in box:
        error = box["error"]
        began, text = "started" in box, "".join(box["parts"])
        if began and text.strip():
            # The reply broke off partway (the connection broke, or Anthropic sent an error in
            # it): what Claude had written is kept, as for a reply that ended early.
            return text, _least_cost(box), "broken"
        try:
            error.began = began                    # a reply that broke off: not sent again
            error.dollars = _least_cost(box)       # and paid for all the same,
            error.floor = began                    # at least that much
        except Exception:                          # noqa: BLE001 - only the estimate is lost
            pass
        raise error
    final = box["final"]
    text = "".join(b.text for b in final.content if b.type == "text")
    if not box.get("complete") or final.stop_reason is None:
        # The reply ended before Anthropic said it was finished (a connection that was cut
        # off cleanly, say): what it wrote is kept, and its cost is only partly known.
        dollars = max(cost(final.usage, getattr(final, "model", MODEL)), _least_cost(box))
        if not text.strip():
            raise SolveError("Claude's reply broke off before it had written anything. Try again.", dollars, True)
        return text, dollars, "broken"
    dollars = cost(final.usage, getattr(final, "model", MODEL))
    if final.stop_reason == "refusal":
        details = getattr(final, "stop_details", None)
        why = getattr(details, "explanation", None) if details else None
        raise SolveError("Claude declined to answer these questions." + (f" ({why})" if why else ""), dollars)
    if not text.strip():
        raise SolveError("Claude sent back no answers. Try again.", dollars)
    return text, dollars, "max_tokens" if final.stop_reason == "max_tokens" else None


def _twin(sock):
    """A second handle on the socket ``sock``, of this program's own, for Stop
    to shut its connection down from another thread (see _ask_once): the
    handle the request's thread uses may be closed meanwhile, and its number
    given to another file.  None if the system does not give one."""
    try:
        if os.name == "nt":
            return socket.fromshare(socket.socket.share(sock, os.getpid()))
        return socket.socket(fileno=os.dup(socket.socket.fileno(sock)))
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def _close(*things):
    for thing in things:
        if thing is not None:
            try:
                thing.close()
            except Exception:                            # noqa: BLE001 - it is being given up anyway
                pass


def _least_cost(box):
    """What a request cut off costs at least: the questions it had read, and
    what it had written (the thinking it did is not known, nor counted)."""
    started = box.get("started")
    if started is None:
        return 0.0
    usage = started.usage
    price_in, price_out = PRICES.get(getattr(started, "model", None) or MODEL, PRICES[MODEL])
    get = lambda key: getattr(usage, key, None) or 0                      # noqa: E731
    written = sum(len(part) for part in box.get("parts", ())) // CHARS_PER_TOKEN
    return ((get("input_tokens") + 1.25 * get("cache_creation_input_tokens")
             + 0.1 * get("cache_read_input_tokens")) * price_in
            + max(get("output_tokens"), written) * price_out) / 1e6


_SECTION = re.compile(r"\\section\*?\s*\{")


def _complete_part(text):
    """An answer cut off at MAX_TOKENS, up to its last whole question:
    (text, title of the last whole question or None)."""
    starts = [m.start() for m in _SECTION.finditer(text)]
    if len(starts) < 2:
        return text, None
    kept = text[:starts[-1]]
    title = re.search(r"\{([^{}]*)\}", text[starts[-2]:starts[-1]])
    return kept, (title.group(1).strip() if title else None)


def solve(client, blocks, copy_questions, size_pt, sheet, progress, stopped):
    """Ask Claude for the answers: (body, dollars, a note for the user or None,
    whether dollars counts only part of what the reply cost)."""
    _, chars = layout(size_pt, sheet)
    system = SYSTEM.format(chars=chars, math=max(12, int(chars * 0.6)), copy=COPY[bool(copy_questions)])
    content = list(blocks) + [{"type": "text", "text": "Solve these questions."}]
    try:
        text, dollars, end = _ask(client, system, content, EFFORT, progress, stopped)
    except Stopped as exc:
        if exc.text.strip():                 # what Claude had written is kept for typesetting
            exc.body, exc.note = _stopped_body(exc.text)
        raise
    note = None
    if end in ("max_tokens", "broken") and _complete_part(text)[1] is None:
        # Not even the first answer is finished: it is not typeset (nor sent back to Claude for
        # corrections, which would be paid for), only kept to be looked at.
        why = " ran out of room" if end == "max_tokens" else "'s reply broke off"
        raise Unfinished(f"Claude{why} before it had finished the first answer, so nothing was typeset"
                         + (": send fewer questions at a time." if end == "max_tokens" else ". Send the questions again.")
                         + " What it had written is below.", dollars, end == "broken", clean_body(text))
    if end in ("max_tokens", "broken"):
        text, last = _complete_part(text)             # the answers finished, up to the one cut off
        what = "Claude ran out of room" if end == "max_tokens" else "Claude's reply broke off"
        note = f"{what} after {last}: send the questions after it again, on their own."
    return clean_body(text), dollars, note, end == "broken"


def _stopped_body(text):
    """What is kept of answers Claude was stopped in the middle of: (body, note).
    The questions it had finished are kept to be typeset; what it had begun of
    the next one follows them as LaTeX comments, which typeset as nothing."""
    kept, _ = _complete_part(text)
    rest = text[len(kept):].strip("\n")
    if len(kept) == len(text) or not rest.strip():
        return clean_body(text), ("Stopped while Claude was writing. What it had written is below; its end "
                                  "is unfinished, so finish or remove it before you typeset it.")
    begun = "".join("% " + line + "\n" for line in rest.splitlines())
    body = clean_body(kept.rstrip() + "\n\n% What Claude had begun of the next answer when it was stopped:\n"
                      + begun)
    return body, ("Stopped while Claude was writing. The answers it had finished are below, ready to "
                  "typeset; what it had begun of the next one is kept after them as LaTeX comments.")


def fix(client, body, errors, wide, size_pt, sheet, progress, stopped):
    """Ask Claude to mend a body LaTeX stopped at: (body, dollars)."""
    _, chars = layout(size_pt, sheet)
    lines = body.splitlines()

    def show(n):
        return f" Line {n} reads: {lines[n - 1].strip()[:200]}" if n and 0 < n <= len(lines) else ""
    found = [f"- {msg}{show(n)}" for n, msg in errors]
    found += [f"- Line {n} is {pt:.0f}pt too wide for the page.{show(n)}" for n, pt in wide]
    content = [{"type": "text", "text": "Problems (line numbers count the lines of the body from 1):\n"
                + "\n".join(found) + "\n\nThe body:\n\n" + body}]
    try:
        text, dollars, end = _ask(client, FIX_SYSTEM.format(chars=chars), content, FIX_EFFORT, progress, stopped)
    except Stopped as exc:
        if exc.note:                        # what was sent is the LaTeX to correct, not the questions
            exc.note = ("Claude's correction had been asked for in full when you stopped, so Anthropic may "
                        "charge for reading the LaTeX; it had not said how much.")
        raise
    if end == "max_tokens":
        raise SolveError("Claude's correction was too long to finish.", dollars)
    if end == "broken":
        raise SolveError("Claude's correction broke off before the end.", dollars, True)
    return clean_body(text), dollars
