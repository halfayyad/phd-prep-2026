# LaTeX to Handwriting

A small local web app that rewrites a LaTeX-generated PDF in your own handwriting.

1. Teach it your handwriting (a filled-in template sheet, or pages you have already written).
2. Upload a PDF produced by LaTeX.
3. Download the same pages, written by hand: text, inline and display mathematics, fractions, limits, matrices and tables keep their layout.

It can also have Claude solve a set of questions in LaTeX and write the answers in your handwriting (see [Solving questions](#solving-questions)).

## Run it

### Linux and macOS

```bash
cd handwriting-app
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py --open     # opens http://127.0.0.1:5000 in your browser
```

### Windows

1. **Install Python** (3.11 or newer) from [python.org/downloads](https://www.python.org/downloads/). Prefer it to the "Python 3.x" app in the Microsoft Store, which the installer supports less well.
   - If you get the *Python install manager*: click **Install**, accept the suggested answers to its questions, and let it install Python.
   - If you use the older *Windows installer*: tick **Add python.exe to PATH**, then choose **Install Now**.
2. **Download this project as a ZIP.** On the project's GitHub page, check that the file list shows a `handwriting-app` folder (if it does not, pick the other branch from the branch button above the file list), then choose **Code > Download ZIP**.
3. **Extract the ZIP**: right-click it and choose **Extract All**. Do not run the app from inside the ZIP. Leave the extracted folder in Downloads, or move it somewhere with a short path on this computer (not a network drive).
4. Open the extracted folder, then the folder with the same name inside it, then `handwriting-app`, and double-click **install_windows** (its type is shown as *Windows Batch File*).

The installer copies the app into its own folder (`%LOCALAPPDATA%\HandwritingApp`; with Python from the Microsoft Store, `HandwritingApp` in your user folder), downloads the libraries it needs (several minutes, internet required), puts a **LaTeX to Handwriting** icon on the desktop and in the Start menu, and starts the app. No administrator rights are needed. It prints the folder it installs into. Your handwriting profiles and the log are then kept in the `data` folder there, and the ZIP and the extracted folder can be deleted (if you used `run_windows` before, first check that your profiles show up in the installed app).

- **Start** the app with its desktop icon. It opens in a window of its own (drawn by Microsoft Edge or Chrome).
- **Stop** it by closing that window. The program ends a few seconds later, or, if Claude is still making answers, as soon as they are finished.
- **Keep it on the taskbar** by right-clicking the desktop icon (on Windows 11, choose **Show more options** first) and picking **Pin to taskbar**. Pinning the open window instead pins the browser, not the app.
- **Update** it by downloading a newer ZIP and running `install_windows` again. An open copy is closed first (if it is making answers just then, the installer waits until they are finished, or until you press Stop); your handwriting profiles are kept. Only the copy of your own Windows account is closed: another account signed in at the same time keeps its own.
- **Remove** it from Windows' *Settings > Apps > Installed apps* (Windows 10: *Apps & features*), or by running `uninstall_windows` from the downloaded folder. You are asked whether to keep your handwriting profiles.

To try the app without installing it, double-click **run_windows** instead: it runs from the extracted folder, in your browser, with a black window that shows what it is doing. Profiles made that way are copied into the installed app when you install later, as long as that older folder is still on the computer near the new one (both in Downloads, for example); the installer names the profiles it brought over. If one is missing, copy its folder from the old `handwriting-app\data\profiles` into `data\profiles` in the installed app's folder.

If something gets in the way:

- **"Windows protected your PC"** or a security warning appears because the file was downloaded from the internet: choose **More info > Run anyway** (or **Run**).
- **Windows blocks the file with no "Run anyway" button** (Smart App Control): delete the extracted folder, right-click the downloaded ZIP, choose **Properties**, tick **Unblock**, press **OK**, then extract it again. If Windows still refuses, the app cannot run on that computer while Smart App Control is on.
- **The black window seems stuck during setup** and its title starts with "Select": you clicked inside it, which pauses it. Press **Esc** in that window.
- **"DLL load failed"**: install the [Microsoft Visual C++ Redistributable](https://aka.ms/vs/17/release/vc_redist.x64.exe) and run the installer again.
- **The icon does nothing, or the app closes by itself**: the reason is written to `app.log` in the `data` folder of the installed app: `%LOCALAPPDATA%\HandwritingApp\data`, or `%USERPROFILE%\HandwritingApp\data` if Python came from the Microsoft Store (paste that into File Explorer's address bar).
- **The icon stopped working after Python was updated or removed**: run `install_windows` again. It rebuilds what the app needs and keeps your profiles.

To run it by hand instead, in a Command Prompt opened in the `handwriting-app` folder:

```bat
py -m venv .venv
.venv\Scripts\python -m pip install --only-binary=:all: -r requirements.txt
.venv\Scripts\python app.py --open
```

Everything runs on your machine, and nothing is uploaded anywhere, except the questions you ask Claude to solve (step 4), which go to Anthropic. Profiles are stored in `handwriting-app/data/` (git-ignored); the installed Windows app keeps them in the `data` folder of its own folder. Set `HW_PORT`, `HW_HOST`, `HW_DATA` or `HW_TEX` to change the port, bind address, storage folder or the folder LaTeX is downloaded into.

## Giving it your handwriting

The app needs an example of each character, and it has to know which character each example is. There is one upload box for both ways of giving it that: choose your photos or scans (JPG, PNG, a PDF scan ...) and the app works out what each picture is.

**Template sheet (easiest, best result).** Download the three-page template from the app, print it, and write each character in its box, resting on the blue line. Letters and digits appear twice so the output can alternate between two versions of each. Photograph or scan each page, flat, with the four black corner squares in the picture, and upload them in any order. Empty boxes are skipped. Without a printer, the template can be filled in on a tablet and saved as pictures or a PDF.

**Pages you have already written.** Any picture that is not the template is treated as a page of ordinary writing. The app cuts it into separate characters and shows them one page at a time with a box under each; you type what each one is (a symbol palette is provided for Greek and mathematical symbols) and leave the box empty for anything to ignore. This needs characters that do not touch, so joined-up writing will not split correctly. Once the profile has some characters, the boxes are pre-filled with guesses made from them, so each page takes less typing than the one before; check the guesses. A page on which you changed nothing is only added after you confirm it. Any page can be skipped, and you can stop at any page: what was added before is kept. If [Tesseract](https://github.com/tesseract-ocr/tesseract) is installed its guesses are used too, but it is not needed.

Both ways add to the same profile, and you can remove any bad sample from the profile view.

**A profile as a file.** "Save this profile to a file" (step 1) gives one ZIP file holding the whole profile: a copy to keep, or to take to another computer. "Load a profile from a file" adds such a file as a new profile; it never replaces one you have. The installer does the same for profiles found in a `data/profiles` folder next to it, so a ready-made profile can be delivered together with the app. Pages waiting to be labelled belong to the profile they were uploaded for: switching to another profile sets them aside.

**Handwriting that comes with the app.** A copy of the app can come with a profile already made for its user, in a `builtin` folder next to `app.py` (it is not in this repository: it holds one person's handwriting). The app puts it in the data folder when it starts, chooses it, and says that there is nothing to upload: step 2 is folded away under "Add more handwriting (optional)". The profile keeps a fingerprint of each page it was made from (`pages.json`), so when those pages are uploaded again, as a PDF or as pictures (at another size or quality, or with a wider margin), the app says they are in the profile already instead of asking for them to be labelled; a page cropped differently is not recognised and is offered for labelling like any new page. A newer copy of the app adds its new samples to the profile put in place by an earlier one, and samples removed by the user stay removed. It also sets aside (keeps in the profile's file, no longer uses) the samples it has taken out of the built-in handwriting because they read as another character, and, once, in a profile that versions before 1.5.0 looked after, the samples the user labelled on pages of ordinary writing: those were mostly the very pages the built-in handwriting was made from, and the app's pre-filled guesses confirmed on them were often wrong (half an E labelled "E", a B labelled "b"). Samples from the template sheet stay, and so do the user's own samples of a character whose built-in samples they removed. A profile the app has looked through says so (`"checked"` in its `builtin` entry), so samples labelled later are never set aside. A profile of the user's own that only shares the name is left alone, and the handwriting is put beside it under the next free name (`name-2`). If the profile is deleted it is not put back by itself: a button in step 1 brings it back, and so does a button in the report when one of its pages is uploaded.

**Stand-ins.** A profile can hold stand-ins: letters put together from the writer's other strokes, for letters their sample did not contain. They are marked with a dashed border in the list of characters, and the app stops using a stand-in as soon as the profile has a real sample of that letter.

What the app tells you when a file is not what it expects:

- **The template, but unreadable** (a corner square cut off or covered, a blurred or very small picture, faint pencil, a curled sheet): the report says what to change. If the app is wrong and the picture is a page of your own writing, the button under the report reads it as that.
- **A typeset PDF** (the LaTeX document itself, given here by mistake; slides): the report says that it belongs in step 3. Scanned pages bound into such a PDF are still read. If you wrote on the printed pages by hand (answers on a typed problem sheet, say), the button under the report reads the pages without their printed text.
- **A long PDF of scans**: the first 20 pages are read.
- **A file that is not a picture** (HEIC from an iPhone, a video, a Word file, a damaged download): the report says what to upload instead, in one line however many such files there are.
- **Very many pages at once**: pages wait in the app's memory until they are labelled. When too many wait, further pages are not taken and the report says so; label or skip some and upload the rest again.

The readers have been tried on simulated photos and scans only (tilted, shadowed, blurred, on ruled and squared paper, from tablets), not yet on a large set of real ones.

## How the conversion works

- Each PDF page is read with MuPDF, which reports every glyph LaTeX placed: its character, font size, baseline and the exact box of its outline.
- A handwritten sample of that character is drawn at the same baseline and size, with small random changes in size, slant and position, alternating between your samples. Samples are first brought to one size per character (pages photographed at different distances give samples of different sizes), a character much taller or shorter than the others of its kind (capitals, digits, small letters, small letters with a tall stroke) is brought to within 15% of their height, and the words of a page are narrowed by one common amount where they can be, so that all the words come out the same size.
- Each word is written as a whole: its letters one after the other, a little apart, and the word narrowed as a whole until it fits a little inside the space LaTeX gave it. Handwriting is wider than type, so this is what keeps the spaces between words open: a word never runs into the next one. A letter narrowed a lot keeps the weight of its strokes, and a letter on its own (an "I") keeps its height and may take a little of the space beside it.
- Accents TeX sets as separate glyphs (`\'e`, `` \`a ``, `\^o`, `\=x`, `\vec{v}`...) are written over the handwritten letter, which stays part of its word. Brackets inside a line are written as tall as the typeset ones (or a little taller); vertical bars and `\big` brackets take the typeset height.
- Symbols TeX assembles from parts are recognised and written as one symbol: tall brackets around matrices and `cases`, `≠`, `↦`, big operators, radicals, wide hats.
- Fraction bars, radical bars and table rules are redrawn as freehand lines. Figures, images and shading are left as they are.
- A character with no sample in your profile is kept in its typeset shape (in ink colour), and the app tells you which ones those were.

Output pages are images (150 to 300 dpi), so the text in the result is not selectable.

## Writing size

The app writes each word where LaTeX put it, so the writing is as large as the LaTeX text: 10 to 12pt in an ordinary document. To write larger, LaTeX lays the text out on a small page, and the app writes that page on a full sheet. Under "Writing size" in step 3 the app gives the lines to paste into the LaTeX file, just before `\begin{document}`, for the size, sheet and margins you choose. For 11pt text written at 30pt on Letter paper with 1-inch margins:

```latex
\usepackage{geometry}
\geometry{paperwidth=3.102in, paperheight=4.015in, margin=0.365in, includefoot,
          headheight=14.69pt, headsep=5.02pt, footskip=21.26pt}
\setlength{\emergencystretch}{3em}  % so that ordinary lines fit the narrow page
\AtBeginDocument{\ifdefined\headwidth\setlength{\headwidth}{\textwidth}\fi}  % fancyhdr: headers as wide as the text
```

(`headheight`, `headsep` and `footskip` give the page number and any header room for a line of text, as headers made with `fancyhdr` need, as far from the text as LaTeX puts them or nearer where the margin is narrow, and at least a quarter of an inch from the edge of the sheet, since printers leave about 0.17in unprinted. The page number also keeps clear of a display that ends a page, whose fraction or limits reach below the line, so that it does not read as part of the formula. Where that leaves too little room in the margin (at large sizes with narrow margins), the lines add `includehead` or `includefoot`, which put them inside it. `\emergencystretch` lets LaTeX space out a line of a paragraph more than it otherwise would, rather than let it stick out: on these narrow pages a line holds only a few words. The last line makes `fancyhdr`'s headers and footers as wide as the small page's text; `fancyhdr` takes their width from the page when it is first used, which is before the lines above change it.) Keep a header or footer short: at 30pt only about five words fit across the page, and `fancyhdr` sets the parts of a longer one over each other, or pushes it onto the text; the app says on which pages that happens. Compile again and convert the new PDF. With "Page size: Automatic" the app sees the small pages and writes each on a Letter or A4 sheet (whichever is nearer in shape), and says how large the writing came out. It enlarges only pages of a sheet's shape that are at least 1.2 times smaller than it: slides and half-letter pages are written at their own size. About 5 words fit on a line at 30pt, so long equations need breaking over several lines: LaTeX lets a line that is too wide stick out into the margin, and with the narrow margins of these small pages it can run past the edge of the paper. The same goes for a long word or a link that cannot be broken. In the report and book classes, a chapter's first page does not fit the small page at about 30pt and above, as the chapter heading's spacing does not shrink with the page: its text runs onto the page number, or past the bottom of the page. The app names the pages where text runs past the edge of the paper, and what is likely the cause, and the pages where words are written over each other at the top or bottom of the page (a header or footer too long for it, or a chapter's first page); text the PDF itself hides (the part of a picture trimmed off with `\includegraphics[clip]`) does not count. "As in the PDF" keeps the pages at their own size; "Letter" and "A4" fit every page to that sheet, making larger pages smaller. Ruled and squared paper keeps the spacing of real paper, however much a page is enlarged.

## Solving questions

Step 4 sends a set of questions to Claude (Claude Opus 5.5), which answers them in LaTeX; the app typesets the answers on a Letter or A4 sheet with 1-inch margins and writes them in your handwriting, at the size you choose (30pt unless changed), with the ink and paper of step 3. Questions can be a PDF (up to 100 pages), pictures (JPG, PNG) or text, or typed in; at most about 22 MB at a time, since they grow by a third as they are sent. You get three files: the handwritten PDF, the typeset PDF, and the LaTeX source. The LaTeX can be corrected in the app and written again, with the options chosen on the page at that moment; that does not ask Claude again and costs nothing. The PDFs made before stay until both new ones are made, and stay if the corrected LaTeX cannot be typeset or you stop it.

**Your answers are kept.** Each set of answers is kept on this computer, in the `solutions` folder of `data` (the last ten), and shown again when the app is opened; earlier ones can be picked from "Answers made before". Closing the window while Claude is still working does not lose the answers: the app keeps running until they are finished, then stops. **Stop** stops a run at any stage, at once: it cuts off the connection to Anthropic. The answers Claude had finished are kept, ready to typeset; what it had begun of the next one follows them as LaTeX comments. Questions are sent in small pieces, and Stop comes between two of them: questions that were still being sent never reach Anthropic whole, and cost nothing. If they had all been sent, Anthropic may charge for reading them: when its reply has begun, Stop waits a few seconds for Anthropic to say what that cost, and shows it; otherwise the page says that the cost is not known. While one set of answers is being made, "Solve" waits for it, even when you look at earlier answers meanwhile.

**Claude access.** Solving uses the Claude API, which is separate from a Claude subscription and paid by use, billed to an Anthropic Console account (platform.claude.com). The app finds a sign-in made with Anthropic's `ant` command-line tool (`ant auth login`) by itself. Without one, create an API key in the Console (under API keys, after adding credit under Billing) and paste it into "Claude access" in step 4: the app checks it with Anthropic and keeps it in its `data` folder (`claude.json`), on this computer only. A key set in `ANTHROPIC_API_KEY` is used too. Removing the app removes a saved key, even when you keep your handwriting.

**What it costs.** Claude Opus 5.5 costs $4 per million tokens read and $20 per million written. A set of questions usually costs between $0.25 and $1 (longer and harder sets more); the app shows the cost of each set as it works, including sets that were stopped, declined or failed. When a reply was cut off (by Stop, or a connection that broke), Anthropic does not say what it cost in full: the app then shows the least it cost ("at least $…"), counting the questions and what Claude had written, but not its thinking. The answers Claude had finished before a connection broke are kept and written, and the app says from where to send the questions again. If Anthropic is busy, the app sends the request again, up to four times in all. When LaTeX reports an error or a line too wide for the page, the app sends Claude the problem, up to three times, and adds those costs too; if a correction makes things worse (or LaTeX cannot finish with it, or you stop the run while Claude or LaTeX works on it), the version that typeset best before it is used, and if Claude cannot be reached for a correction, the answers are written as they are, with the problem named. If the answers are longer than Claude can write in one reply, the app keeps the questions it finished and says from where to send the rest again. A reply that ends before even the first answer is finished is not typeset (nor sent back to Claude for corrections): what Claude had written is shown, to be finished or sent again.

**If Claude declines.** Claude may decline some requests. The app asks Anthropic to try another model in that case (server-side fallbacks), and says so if the questions are still declined. The other model's work is priced at its own rate.

**LaTeX.** Typesetting needs LaTeX. The app uses MiKTeX, TeX Live or TinyTeX if one is installed (TeX Live when its programs are on the PATH, as its installer puts them); otherwise it downloads TinyTeX (about 122 MB on Windows, 92 MB on macOS and 71 MB on Linux, once; it needs about 500 MB of free space while it is set up) into its `tex` folder the first time it is needed. On Windows, if the path of that folder has spaces or letters outside ASCII (as some Windows user names do), TinyTeX goes into a folder of that Windows account's own in `C:\ProgramData` instead (`HandwritingApp-` and sixteen letters and digits drawn at random), as TinyTeX's own installer uses ProgramData, because TeX does not cope with such paths. The app makes that folder so that only that account (and the administrators) can see or change what is in it, whether the app runs as administrator or not, and notes its name, with a token written in it, in that account's AppData (`HandwritingApp-tex.json`): a folder of that name that the token is not in is not used, and if the folder is deleted, TinyTeX goes into a new one the next time it is needed. Every copy of the app the account runs (the installed one, or one started from the extracted folder) uses that one folder, so TinyTeX is downloaded once. Removing the app removes the folder and the note, also when the app's own folder was already deleted; it never removes a folder the note does not name. A download that was cut off is started again; a complete download that could not be unpacked is kept and used next time. A run downloads LaTeX at most once: if that fails, the run says why, and the answers it got can be typeset again later at no cost. If the TinyTeX it downloaded does not run on this computer (a security program can stop it, or remove some of its files), the app says so, with the reason, and does not download it again by itself: install MiKTeX, which it then uses, or press "Try LaTeX again" in step 4 once the security program allows it. That button tries every LaTeX on the computer again (one installed since the app was started too), and downloads TinyTeX anew if it still does not run. TinyTeX needs a 64-bit Intel or AMD processor (or Windows 11 on an ARM processor): on 32-bit Windows and on Windows 10 on ARM the app says so instead of downloading it, and uses another LaTeX if one that runs there is installed. Only the packages `amsmath`, `amssymb`, `amsthm` and `bm` are used, so the answers typeset with any of them; MiKTeX is told to install any it lacks without asking.

**Safety.** The questions may come from anywhere, and text in them could try to get Claude to write LaTeX that copies a file of this computer into the answers. The app takes out of Claude's LaTeX (and of LaTeX you correct) the commands that read or write files or run programs, and runs LaTeX in a new, empty folder of its own, with shell commands off and limited to that folder and LaTeX's own files (TeX Live, TinyTeX and MiKTeX are each told so). These measures are not complete: an independent review found a way around the filtering that is not fixed. So send only questions from sources you trust, and check the typeset PDF before you pass it on. A LaTeX run that goes round in a loop is stopped after three minutes, or as soon as it writes far too much. The app answers only its own page: other websites cannot start a paid run, read your answers, or change your profiles, even though the app runs on your computer. Other Windows accounts signed in to the same computer at the same time can open it, though, while it runs, since the address it answers on (127.0.0.1) is the same for all of them.

## Limits

- The PDF must contain real text. Scanned documents cannot be converted.
- It is tuned for Computer Modern / Latin Modern, the LaTeX defaults. Other font families work for ordinary text; some of their special math symbols may stay typeset.
- The handwriting is rebuilt from individual characters, so it reproduces print-style writing, not connected cursive.
- Line breaks and spacing are LaTeX's, so the result is neater than real handwriting.

## Testing without real handwriting

```bash
python tools/make_demo.py demo/
```

On Windows, in the extracted `handwriting-app` folder after `run_windows` has been run once: `.venv\Scripts\python tools\make_demo.py demo`

writes simulated phone photos of a filled-in template and a page of ordinary writing that you can upload to try the app.

## Layout

| Path | Purpose |
| --- | --- |
| `app.py` | Flask server and JSON API |
| `handwriting_app.pyw` | Windowed start (what the desktop icon runs) |
| `install_windows.bat`, `uninstall_windows.bat`, `run_windows.bat` | Windows installer, uninstaller, and run-without-installing |
| `tools/windows_install.py` | What the installer and uninstaller do |
| `hwlib/template.py` | Printable template and its geometry |
| `hwlib/loader.py` | Opens uploaded photos, scans and PDF scans |
| `hwlib/extract.py` | Recognises and reads photos of the template |
| `hwlib/freeform.py` | Cuts a page of ordinary writing into characters |
| `hwlib/suggest.py` | Guesses characters from those already in the profile |
| `hwlib/learn.py` | Adds template pages to a profile at one common scale |
| `hwlib/profile.py` | Stored glyphs and their metrics |
| `hwlib/pages.py` | Fingerprints of the pages a profile was made from |
| `hwlib/render.py` | PDF to handwritten PDF |
| `hwlib/solve.py` | Asks Claude for answers in LaTeX, and for corrections |
| `hwlib/tex.py` | Finds or downloads LaTeX, and typesets with it |
| `hwlib/charset.py` | Character sets, aliases, stretch rules |
| `static/` | Browser interface |
| `builtin/` | A profile made for this copy's user, when there is one (not in the repository) |
