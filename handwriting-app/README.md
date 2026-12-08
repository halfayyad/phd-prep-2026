# LaTeX to Handwriting

A small local web app that rewrites a LaTeX-generated PDF in your own handwriting.

1. Teach it your handwriting (a filled-in template sheet, or a free-form sample).
2. Upload a PDF produced by LaTeX.
3. Download the same pages, written by hand: text, inline and display mathematics, fractions, limits, matrices and tables keep their layout.

## Run it

### Linux and macOS

```bash
cd handwriting-app
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py --open     # opens http://127.0.0.1:5000 in your browser
```

### Windows

1. Install **Python 3.11 or newer** (64-bit) from [python.org](https://www.python.org/downloads/windows/). In the installer, tick **Add python.exe to PATH**.
2. Download this project (on GitHub: **Code > Download ZIP**) and extract it: right-click the ZIP and choose **Extract All**. Do not run it from inside the ZIP.
3. Open the extracted `handwriting-app` folder and double-click **`run_windows.bat`**.

The first run downloads the libraries the app needs (a few minutes, internet required) into a `.venv` folder inside `handwriting-app`; nothing is installed elsewhere on the computer. Your browser then opens at `http://127.0.0.1:5000`. To use the app again later, double-click `run_windows.bat` again. To stop it, close the black window.

Windows may show a security warning the first time, because the file was downloaded from the internet: choose **More info > Run anyway** (or **Run**).

To do the same by hand, in a Command Prompt opened in the `handwriting-app` folder:

```bat
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python app.py --open
```

To remove the app, delete the folder.

### Optional: better guesses for free-form samples

Install [Tesseract](https://github.com/tesseract-ocr/tesseract) (`apt install tesseract-ocr`, `brew install tesseract`, or the [Windows installer](https://github.com/UB-Mannheim/tesseract/wiki)) to get pre-filled guesses when labelling a free-form sample. On Windows the app finds it in its default install folder. The app works without it.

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
