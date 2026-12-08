# LaTeX to Handwriting

A small local web app that rewrites a LaTeX-generated PDF in your own handwriting.

1. Teach it your handwriting (a filled-in template sheet, or a free-form sample).
2. Upload a PDF produced by LaTeX.
3. Download the same pages, written by hand: text, inline and display mathematics, fractions, limits, matrices and tables keep their layout.

## Run it

```bash
cd handwriting-app
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py            # then open http://127.0.0.1:5000
```

Optional: install [Tesseract](https://github.com/tesseract-ocr/tesseract) (`apt install tesseract-ocr`, `brew install tesseract`) to get pre-filled guesses when labelling a free-form sample. The app works without it.

Everything runs on your machine; nothing is uploaded anywhere. Profiles are stored in `handwriting-app/data/` (git-ignored). Set `HW_PORT`, `HW_HOST` or `HW_DATA` to change the port, bind address or storage folder.

## Giving it your handwriting

**Template sheet (most accurate).** Download the three-page template from the app, print it at 100%, and write each character in its box, resting on the blue line. Letters and digits appear twice so the output can alternate between two versions of each. Scan or photograph the pages (the four black corner squares must be visible) and upload them in any order. Empty boxes are skipped.

**Free-form sample.** Upload a photo of ordinary writing that includes words and mathematics. The app cuts it into separate characters and shows them with a box under each; you type what each one is (a symbol palette is provided for Greek and mathematical symbols). This needs characters that do not touch, so joined-up writing will not split correctly. The automatic guesses only know plain letters and digits, so check them.

Both methods add to the same profile, and you can remove any bad sample from the profile view.

## How the conversion works

- Each PDF page is read with MuPDF, which reports every glyph LaTeX placed: its character, font size, baseline and the exact box of its outline.
- A handwritten sample of that character is drawn at the same baseline and size, with small random changes in size, slant and position, alternating between your samples.
- Symbols TeX assembles from parts are recognised and written as one symbol: tall brackets around matrices and `cases`, `≠`, `↦`, big operators, radicals, wide hats.
- Fraction bars, radical bars and table rules are redrawn as freehand lines. Figures, images and shading are left as they are.
- A character with no sample in your profile is kept in its typeset shape (in ink colour), and the app tells you which ones those were.

Output pages are images (150 to 300 dpi), so the text in the result is not selectable.

## Limits

- The PDF must contain real text. Scanned documents cannot be converted.
- It is tuned for Computer Modern / Latin Modern, the LaTeX defaults. Other font families work for ordinary text; some of their special math symbols may stay typeset.
- The handwriting is rebuilt from individual characters, so it reproduces print-style writing, not connected cursive.
- Line breaks and spacing are LaTeX's, so the result is neater than real handwriting.

## Testing without real handwriting

```bash
python tools/make_demo.py demo/
```

writes simulated phone photos of a filled-in template and a free-form sample that you can upload to try the app.

## Layout

| Path | Purpose |
| --- | --- |
| `app.py` | Flask server and JSON API |
| `hwlib/template.py` | Printable template and its geometry |
| `hwlib/extract.py` | Reads glyphs from template photos and free-form samples |
| `hwlib/profile.py` | Stored glyphs and their metrics |
| `hwlib/render.py` | PDF to handwritten PDF |
| `hwlib/charset.py` | Character sets, aliases, stretch rules |
| `static/` | Browser interface |
