"""Characters the app knows about, and how characters relate to each other."""
import unicodedata

LOWER = "abcdefghijklmnopqrstuvwxyz"
UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
DIGITS = "0123456789"
PUNCT = ".,;:!?'\"()[]{}-/+=<>*|&%$#@_~^\\"
GREEK_LOWER = "αβγδεϵζηθϑικλμνξπρστυφϕχψω"
GREEK_UPPER = "ΓΔΘΛΞΠΣΥΦΨΩ"
MATH = (
    "∑∏∫∮√∞∂∇±∓×÷·−≤≥≠≈≡∼≃∝→←↔⇒⇐⇔↦∈∉⊂⊆⊃⊇∪∩∅∀∃¬∧∨⊕⊗∘′ℓ"
    "ℝℕℤℚℂ⟨⟩‖⌊⌋⌈⌉…"
)

# Letters and digits are written twice so the output can alternate variants.
TEMPLATE_CHARS = (
    list(LOWER) + list(LOWER) + list(UPPER) + list(UPPER)
    + list(DIGITS) + list(DIGITS)
    + list(PUNCT) + list(GREEK_LOWER) + list(GREEK_UPPER) + list(MATH)
)

# Symbol palette offered in the free-form labelling UI.
PALETTE = GREEK_LOWER + GREEK_UPPER + MATH

# Used to work out the writer's scale and baseline.
XHEIGHT_CHARS = set("acemnorsuvwxz")
CAP_HEIGHT_CHARS = set(UPPER + DIGITS + "bdfhklt")
ON_BASELINE = set(LOWER + UPPER + DIGITS) - set("gjpqyQ")

# If the profile lacks the key, try these instead (in order).
ALIASES = {
    "−": "-", "–": "-", "—": "-", "‐": "-", "‑": "-", "-": "−",
    "∗": "*", "⋆": "*", "*": "∗",
    "′": "'", "’": "'", "‘": "'", "'": "′’", "`": "'",
    "“": "\"", "”": "\"", "″": "\"",
    "ϵ": "ε", "ε": "ϵ", "ϕ": "φ", "φ": "ϕ", "ϑ": "θ", "ϱ": "ρ", "ς": "σ",
    "∣": "|", "|": "∣", "∥": "‖", "‖": "∥",
    "⋅": "·.", "·": "⋅.", "∙": "·.", "•": "·",
    "∼": "~", "~": "∼", "˜": "~∼",
    "⟨": "<", "⟩": ">", "〈": "⟨<", "〉": "⟩>",
    "∕": "/", "⁄": "/", "∖": "\\",
    "∶": ":", "≔": ":",
    "≦": "≤", "≧": "≥", "⩽": "≤", "⩾": "≥",
    "∆": "Δ", "Δ": "∆", "∏": "Π", "∑": "Σ", "Σ": "∑", "Π": "∏",
    "µ": "μ", "Ω": "Ω", "∅": "ø", "ˆ": "^", "⟶": "→", "⟵": "←", "⟹": "⇒",
    "∫": "ʃ", "ı": "i", "ȷ": "j",
    "⊤": "T", "⊥": "⟂", "∥": "‖", "∖": "\\", "≪": "<", "≫": ">", "⋯": "…", "∘": "o°", "°": "∘o",
    # accents
    "\u20d7": "→", "´": "'′", "¨": "\"", "ˇ": "v", "˘": "u", "˙": ".·", "¯": "-−", "˚": "∘o",
}

LIGATURES = {"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st"}

# Symbols LaTeX grows to fit their content: the handwritten glyph is stretched
# to the original ink box when the original is much bigger than usual.
STRETCHY = set("()[]{}|‖∣∥⟨⟩⌊⌋⌈⌉√∑∏∫∮/\\∪∩⊎∧∨⊕⊗⊙⊔∐")
# Horizontal strokes whose length matters more than their natural width.
FIT_WIDTH = set("−–—‐‑→←↔⇒⇐⇔↦⟶⟵⟹¯ˆ˜ˇ˘¨˙\u20d7")


def candidates(ch):
    """Characters to look up in a profile for ``ch``, best match first."""
    out = [ch]
    out += list(ALIASES.get(ch, ""))
    nf = unicodedata.normalize("NFKC", ch)
    if len(nf) == 1 and nf != ch:
        out.append(nf)
        out += list(ALIASES.get(nf, ""))
    seen, uniq = set(), []
    for c in out:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq
