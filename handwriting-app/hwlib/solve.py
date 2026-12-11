"""Questions to answers: Claude solves them in LaTeX, which is then typeset on
a small page and written out by hand on a full sheet (see render.convert_pdf).
"""
import base64
import io
import re

import pymupdf
from PIL import Image, UnidentifiedImageError

MODEL = "claude-opus-5-5"
EFFORT, FIX_EFFORT = "high", "medium"
MAX_TOKENS = 64000
FALLBACKS = "server-side-fallback-2026-07-01"   # beta: a declined request is retried on another model
# Dollars per million tokens (input, output), for the estimate shown after a run.
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-opus-5": (5.0, 25.0), "claude-opus-4-8": (5.0, 25.0),
          "claude-opus-4-7": (5.0, 25.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-sonnet-5": (2.0, 10.0),
          "claude-fable-5-2": (8.0, 40.0)}
MAX_PDF_PAGES = 100
MAX_TEXT = 200_000                     # characters of questions typed or in a text file
IMAGE_SIDE = 2000                      # pixels: larger pictures are made smaller before sending

BASE_PT = 10.95                        # the answers are typeset in 11pt LaTeX...
SHEETS = {"letter": (8.5, 11.0), "a4": (8.27, 11.69)}
MARGIN_IN = 0.75                       # ...with these margins on the full sheet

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
\usepackage[paperwidth=%(w).3fin,paperheight=%(h).3fin,margin=%(m).3fin]{geometry}
\usepackage{amsmath,amssymb,amsthm,bm}
\setlength{\parindent}{0pt}
\setlength{\parskip}{0.5\baselineskip}
\allowdisplaybreaks
\sloppy
%(defs)s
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
    """Something the user can read: why the questions could not be solved."""


class Stopped(Exception):
    """The user stopped the run."""


def layout(size_pt, sheet):
    """The small page that, written on a full ``sheet``, gives writing of
    ``size_pt`` points: (geometry for the preamble, characters per line)."""
    k = size_pt / BASE_PT
    w, h = SHEETS.get(sheet, SHEETS["letter"])
    chars = int((w - 2 * MARGIN_IN) * 72 / k / (0.5 * BASE_PT))
    return {"w": w / k, "h": h / k, "m": MARGIN_IN / k}, chars


# Commands that only work before \begin{document}, and those that reach outside the document.
_BRACED = r"\{(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*\}"
_PREAMBLE_ONLY = re.compile(r"\\DeclareMathOperator\*?\s*" + _BRACED + r"\s*" + _BRACED)
_DEFINITION = re.compile(r"^\s*\\(?:newcommand|renewcommand|providecommand|DeclareMathOperator|"
                         r"DeclareRobustCommand|def|let|newtheorem)\b.*$", re.M)
_OUTSIDE = re.compile(r"\\(?:input|include|includegraphics|includeonly)\s*(?:\[[^\]]*\])?\s*" + _BRACED
                      + r"|\\(?:immediate|openin|openout|write\d*|read\d*|special|pdfobj|pdfximage)\b")


def clean_body(text):
    """The body Claude wrote, made ready for the preamble: (body, definitions
    for the preamble)."""
    fence = re.search(r"```[a-zA-Z]*\s*\n(.*?)(?:```|\Z)", text, re.S)
    if fence:
        text = fence.group(1)
    defs = []
    doc = re.search(r"\\begin\{document\}(.*?)(?:\\end\{document\}|\Z)", text, re.S)
    if doc:
        # A whole document after all: its own definitions are kept, the rest of its preamble is not.
        defs += [d.strip() for d in _DEFINITION.findall(text[:doc.start()])]
        text = doc.group(1)
    defs += _PREAMBLE_ONLY.findall(text)
    text = _PREAMBLE_ONLY.sub("", text)
    text = re.sub(r"^\s*\\(?:usepackage|documentclass|geometry|pagestyle)\b.*$", "", text, flags=re.M)
    # \newcommand in the body would stop at a name the preamble defines already.
    text = re.sub(r"\\newcommand(\*?)", r"\\DeclareRobustCommand\1", text)
    text = _OUTSIDE.sub("", text)
    defs = [_OUTSIDE.sub("", d) for d in defs if not d.lstrip().startswith(("\\usepackage", "\\documentclass"))]
    return text.strip() + "\n", "\n".join(defs)


def document(body, defs, size_pt, sheet):
    """The LaTeX source for a body: (source, line of the source the body starts on)."""
    geometry, _ = layout(size_pt, sheet)
    unicode = "\n".join(r"\DeclareUnicodeCharacter{%04X}{\ensuremath{%s}}" % (ord(c), cmd)
                        for c, cmd in UNICODE.items())
    head = PREAMBLE % dict(geometry, defs=defs, macros=MACROS, unicode=unicode)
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
            from PIL import ImageOps
            im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "L"):
                back = Image.new("RGB", im.size, "white")
                back.paste(im.convert("RGBA"), mask=im.convert("RGBA").split()[3])
                im = back
            im.thumbnail((IMAGE_SIDE, IMAGE_SIDE))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=90)
    except (UnidentifiedImageError, OSError, ValueError):
        raise SolveError(f"{name}: this picture could not be read.") from None
    return base64.standard_b64encode(buf.getvalue()).decode("ascii")


def cost(usage, model):
    """Dollars a response cost, by Anthropic's list prices."""
    price_in, price_out = PRICES.get(model, PRICES[MODEL])
    get = lambda key: getattr(usage, key, None) or 0                      # noqa: E731
    tokens_in = get("input_tokens") + 1.25 * get("cache_creation_input_tokens") + 0.1 * get("cache_read_input_tokens")
    return (tokens_in * price_in + get("output_tokens") * price_out) / 1e6


def _ask(client, system, content, effort, progress, stopped):
    """One streamed request: (the text of the reply, dollars)."""
    written, kind = 0, None
    with client.beta.messages.stream(
            model=MODEL, max_tokens=MAX_TOKENS, system=system,
            thinking={"type": "adaptive"}, output_config={"effort": effort},
            messages=[{"role": "user", "content": content}],
            betas=[FALLBACKS], fallbacks="default") as stream:
        for event in stream:
            if stopped():
                raise Stopped()
            if event.type == "content_block_start":
                kind = event.content_block.type
                if kind in ("thinking", "redacted_thinking"):
                    progress("thinking", written)
            elif event.type == "text":
                written += len(event.text)
                progress("writing", written)
        final = stream.get_final_message()
    dollars = cost(final.usage, getattr(final, "model", MODEL))
    if final.stop_reason == "refusal":
        details = getattr(final, "stop_details", None)
        why = getattr(details, "explanation", None) if details else None
        raise SolveError("Claude declined to answer these questions." + (f" ({why})" if why else ""))
    if final.stop_reason == "max_tokens":
        raise SolveError("The answers were too long to finish in one go. Send fewer questions at a time.")
    text = "".join(b.text for b in final.content if b.type == "text")
    if not text.strip():
        raise SolveError("Claude sent back no answers. Try again.")
    return text, dollars


def solve(client, blocks, copy_questions, size_pt, sheet, progress, stopped):
    """Ask Claude for the answers: (body, definitions, dollars)."""
    _, chars = layout(size_pt, sheet)
    system = SYSTEM.format(chars=chars, math=max(12, int(chars * 0.6)), copy=COPY[bool(copy_questions)])
    content = list(blocks) + [{"type": "text", "text": "Solve these questions."}]
    text, dollars = _ask(client, system, content, EFFORT, progress, stopped)
    body, defs = clean_body(text)
    return body, defs, dollars


def fix(client, body, errors, wide, size_pt, sheet, progress, stopped):
    """Ask Claude to mend a body LaTeX stopped at: (body, definitions, dollars)."""
    _, chars = layout(size_pt, sheet)
    lines = body.splitlines()

    def show(n):
        return f" Line {n} reads: {lines[n - 1].strip()[:200]}" if n and 0 < n <= len(lines) else ""
    found = [f"- {msg}{show(n)}" for n, msg in errors]
    found += [f"- Line {n} is {pt:.0f}pt too wide for the page.{show(n)}" for n, pt in wide]
    numbered = "\n".join(f"{i + 1:4d}  {line}" for i, line in enumerate(lines))
    content = [{"type": "text", "text": "Problems:\n" + "\n".join(found) +
                "\n\nThe body, with line numbers for reference (do not include the numbers):\n\n" + numbered}]
    text, dollars = _ask(client, FIX_SYSTEM.format(chars=chars), content, FIX_EFFORT, progress, stopped)
    new_body, defs = clean_body(re.sub(r"^ {0,3}\d{1,4}  ", "", text, flags=re.M))
    return new_body, defs, dollars
