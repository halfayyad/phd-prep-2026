"""Web app: LaTeX PDF -> PDF in your own handwriting.

Run:  python app.py          then open http://127.0.0.1:5000
      python app.py --open   also opens that page in your browser
      python app.py --app    opens it in a window of its own and stops
                             when that window is closed (desktop shortcut)
"""
import contextlib
import functools
import importlib.util
import json
import logging
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from collections import OrderedDict

import cv2
import pymupdf
import werkzeug.serving
from flask import Flask, Response, abort, jsonify, request, send_from_directory

from hwlib import __version__, extract, freeform, learn, loader, pages, render, suggest
from hwlib import solve as solver
from hwlib import tex
from hwlib.charset import PALETTE, TEMPLATE_CHARS
from hwlib.imageops import ExtractError
from hwlib.profile import NAME_RE, Profile, _retry, export_profile, import_profile, list_profiles, read_grey
from hwlib.template import build_template_pdf

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("HW_DATA", os.path.join(HERE, "data"))
PROFILES = os.path.join(DATA, "profiles")
PORT_NOTE = os.path.join(DATA, "port.txt")      # written by a copy that is not on the usual port
# Handwriting profiles that come with this copy of the app (made for its user
# from pages they sent), and the names of those put in the data folder before:
# a profile the user deleted is not put back unasked.
BUILTIN = os.environ.get("HW_BUILTIN", os.path.join(HERE, "builtin"))
BROUGHT = os.path.join(DATA, "brought-over.txt")  # the installer adds the profiles it brought over
# Solving questions with Claude: the API key the user saved, the runs, and the
# LaTeX downloaded for typesetting the answers (beside the app, not in the
# data folder, which is kept when the app is removed).
CLAUDE_KEY = os.path.join(DATA, "claude.json")
SOLUTIONS = os.path.join(DATA, "solutions")
TEX = os.environ.get("HW_TEX", os.path.join(HERE, "tex"))

# On Windows the registry can map these extensions to types browsers reject.
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/html", ".html")

app = Flask(__name__, static_folder=os.path.join(HERE, "static"), static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024

# Pages of ordinary handwriting waiting to be labelled: id -> {"name", "glyphs"}.
_samples = OrderedDict()
_samples_lock = threading.Lock()
MAX_SAMPLES, MAX_PIECES = 300, 100000
_profile_lock = threading.Lock()                # one change to a profile at a time

# Pages that currently have the app open (see /api/alive and _stop_when_closed).
_pages = {"open": 0, "ever": False, "last_closed": time.monotonic(), "goodbye": None}
_pages_lock = threading.Lock()
_started = time.monotonic()
_quitting = threading.Event()                   # set by /api/quit: open pages are told before the app ends


def _profile(name, must_exist=True):
    if not NAME_RE.match(name or ""):
        abort(400, "Invalid profile name: use letters, digits, '-' or '_'.")
    prof = Profile(PROFILES, name)
    if must_exist and not prof.exists():
        abort(404, "No such profile.")
    return prof


def _png(mask):
    ok, buf = cv2.imencode(".png", 255 - mask)
    return Response(buf.tobytes(), mimetype="image/png",
                    headers={"Cache-Control": "private, max-age=3600"})


def _summary(prof):
    have = set(prof.chars())
    wanted = list(dict.fromkeys(TEMPLATE_CHARS))
    real = {g["char"] for g in prof.glyphs if g.get("source") != "standin"}
    out = {"name": prof.name, "glyphs": len(prof.glyphs), "chars": len(have),
           "missing": [c for c in wanted if not prof.variants(c)],     # aliases count: ∼ is written as ~
           # letters the sample did not contain, put together from other strokes
           "standins": sorted(have - real)}
    if prof.builtin:
        out["builtin"] = {"pages": prof.builtin.get("pages")}
    return out


# ---- profiles that come with the app ---------------------------------------

def _builtins():
    """name -> folder of each profile that came with the app."""
    found = {}
    try:
        names = sorted(os.listdir(BUILTIN))
    except OSError:
        return found
    for name in names:
        if NAME_RE.match(name) and os.path.isfile(os.path.join(BUILTIN, name, "glyphs.json")):
            found[name] = os.path.join(BUILTIN, name)
    return found


def _brought():
    try:
        with open(BROUGHT, encoding="utf-8") as fh:
            return set(fh.read().splitlines())
    except OSError:
        return set()


def _note_brought(name):
    if name in _brought():
        return
    try:
        os.makedirs(DATA, exist_ok=True)
        with open(BROUGHT, "a", encoding="utf-8") as fh:
            fh.write(name + "\n")
    except OSError:
        pass


def _find_copy(name):
    """The name of the profile in the data folder that is the copy of the
    built-in profile ``name``, or None.  A copy made by this version says so
    in its "builtin" entry; one from 1.3.0 has the same name and shares at
    least 90% of the samples of the first release.  A profile of the user's
    own that only has the same name is not a copy."""
    for prof in list_profiles(PROFILES):
        if (prof.builtin or {}).get("name") == name:
            return prof.name
    prof = Profile(PROFILES, name)
    if not prof.exists():
        return None
    if prof.builtin:
        return name if prof.builtin.get("name", name) == name else None
    first = {g["id"] for g in Profile(BUILTIN, name).glyphs if g.get("since", 1) == 1}
    have = {g["id"] for g in prof.glyphs}
    return name if first and len(first & have) >= 0.9 * len(first) else None


def _free_name(name):
    """``name``, or ``name-2``, ``name-3``...: the first not taken in the data folder."""
    n, candidate = 1, name
    while Profile(PROFILES, candidate).exists():
        n += 1
        candidate = f"{name[:36]}-{n}"
    return candidate


def _copy_builtin(name, src, target):
    """Put the built-in profile ``name`` in the data folder as ``target``.
    It is copied to a folder of this start's own and checked before it takes
    its place, so that a copy cut short never looks like a profile."""
    dst = os.path.join(PROFILES, target)
    tmp = os.path.join(PROFILES, f".{target}.copying-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    try:
        shutil.copytree(src, tmp)
        meta_path = os.path.join(tmp, "glyphs.json")
        with open(meta_path, encoding="utf-8") as fh:
            meta = json.load(fh)
        wanted = {g["id"] + ".png" for g in meta["glyphs"]}
        if not wanted <= set(os.listdir(os.path.join(tmp, "glyphs"))):
            raise OSError("the copy is missing pictures")
        entry = {k: v for k, v in (meta.get("builtin") or {}).items() if k != "withdrawn"}
        meta["builtin"] = dict(entry, name=name, checked=CHECKED)    # it holds no labels of the user's yet
        with open(meta_path, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False)
        if os.path.isdir(dst) and not os.path.exists(os.path.join(dst, "glyphs.json")):
            shutil.rmtree(dst, ignore_errors=True)          # what is left of a profile, not a profile
        _retry(lambda: os.replace(tmp, dst), tries=100, delay=0.1)   # a scanner may hold a new file a moment
    except (OSError, ValueError, KeyError):
        shutil.rmtree(tmp, ignore_errors=True)
        app.logger.exception("copying the built-in profile %s failed", name)
        return False
    _note_brought(name)
    return True


# Copies that versions before 1.5.0 looked after can hold samples the user
# labelled on pages of ordinary writing under guesses the app pre-filled, and
# many of those were wrong.  A copy that this version has made or looked
# through says so with "checked": see _update_builtin.
CHECKED = 1


def _builtin_entry(new, name, release):
    """The "builtin" entry of a copy: what the built-in profile says of itself,
    less the list of samples it no longer has."""
    entry = {k: v for k, v in (new.builtin or {}).items() if k != "withdrawn"}
    return dict(entry, release=release, name=name, checked=CHECKED)


def _update_builtin(target, name):
    """The copy ``target`` of the built-in profile ``name``, made by an earlier
    version of the app, gets what this version changes: the new samples, the
    fingerprints of the pages, and the samples taken out.  Samples the user
    removed stay removed.

    Samples that are taken out are set aside (kept in the profile's file, no
    longer used), not deleted: the built-in samples that read as another
    character, and, once, in a copy that versions before 1.5.0 looked after,
    the samples the user labelled on pages of ordinary writing.  Those were
    mostly the very pages it was made from, so they add nothing, and the
    app's guesses that the user confirmed on them were often wrong: half an E
    became an "E", a B became a "b", a smudge became a "*".  Samples from the
    template sheet, whose labels are certain, stay, and so do the user's own
    samples of a character whose built-in samples the user removed."""
    new = Profile(BUILTIN, name)
    release = (new.builtin or {}).get("release", 1)
    prof = Profile(PROFILES, target)
    mine = (prof.builtin or {}).get("release", 1)
    checked = (prof.builtin or {}).get("checked")
    checked = checked if isinstance(checked, int) and not isinstance(checked, bool) else 0
    known = pages.read(prof.pages_path)                     # fingerprints of an older kind are left out
    if mine >= release and checked >= CHECKED and (known or not os.path.exists(new.pages_path)):
        return                                              # up to date
    have = {g["id"] for g in prof.glyphs}
    added = 0
    for g in new.glyphs:
        if g.get("since", 1) > mine and g["id"] not in have:
            try:
                os.makedirs(prof.glyph_dir, exist_ok=True)
                shutil.copy2(new.glyph_path(g["id"]), prof.glyph_path(g["id"]))
            except OSError:
                continue
            prof.glyphs.append(dict(g))
            added += 1
    gone = (new.builtin or {}).get("withdrawn")
    gone = gone if isinstance(gone, dict) else {}
    withdrawn = {gid for gid, r in gone.items() if isinstance(r, int) and r > mine}
    since = {g["id"]: g.get("since", 1) for g in new.glyphs}
    labelled = set()
    if checked < CHECKED:
        labelled = {g["id"] for g in prof.glyphs
                    if g.get("source") == "freeform" and "since" not in g
                    and g["id"] not in since and g["id"] not in gone}
    out = withdrawn | labelled
    # where the user removed the samples that came with the app, their own stay
    left = {g["char"] for g in prof.glyphs if g["id"] not in out}
    came = {g["char"] for g in new.glyphs}
    out -= {g["id"] for g in prof.glyphs if g["id"] in labelled and g["char"] in came and g["char"] not in left}

    aside = [dict(g, aside=release) for g in prof.glyphs if g["id"] in out]
    prof.glyphs = [g for g in prof.glyphs if g["id"] not in out]
    prof.aside += aside
    for g in prof.glyphs:
        if g["id"] in since and "since" not in g:
            g["since"] = since[g["id"]]                     # copies from 1.3.0 did not say
    seen = {e["w"] for e in known}
    known += [e for e in pages.read(new.pages_path) if e["w"] not in seen]
    if known:
        pages.write(prof.pages_path, known)
    prof.builtin = _builtin_entry(new, name, max(release, mine))
    prof.__dict__.pop("_by_char", None)
    prof.save()
    app.logger.info("built-in profile %s: %d samples added, %d set aside", name, added, len(aside))


@contextlib.contextmanager
def _placing_lock(wait=30, stale=120):
    """One start of the app at a time sets up the built-in profiles (two can
    run for a moment, when the icon is clicked twice)."""
    os.makedirs(DATA, exist_ok=True)
    path = os.path.join(DATA, "placing.lock")
    end = time.monotonic() + wait
    while True:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(path) > stale:
                    os.remove(path)                         # left by a start that was killed
                    continue
            except OSError:
                continue
            if time.monotonic() > end:
                raise TimeoutError("another start of the app is setting up the profiles")
            time.sleep(0.2)
    try:
        yield
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def _place_builtins():
    """Make sure the profiles that came with the app are in the data folder."""
    made = _builtins()
    if not made:
        return
    with _profile_lock, _placing_lock():
        brought = _brought()
        os.makedirs(PROFILES, exist_ok=True)
        for name, src in made.items():
            try:
                copy = _find_copy(name)
                if copy:
                    _update_builtin(copy, name)
                    _note_brought(name)
                elif name not in brought:                   # deleted by the user: not put back unasked
                    _copy_builtin(name, src, _free_name(name))
            except Exception:
                app.logger.exception("setting up the built-in profile %s failed", name)


_placed = threading.Event()


def _builtins_placed():
    if not _placed.is_set():
        try:
            _place_builtins()
        except Exception:
            app.logger.exception("setting up the built-in profiles failed")
            return                                          # tried again at the next request
        _placed.set()


@app.errorhandler(400)
@app.errorhandler(404)
def _error(err):
    return jsonify(error=getattr(err, "description", str(err))), err.code


@app.errorhandler(413)
def _too_large(err):
    return jsonify(error="This file is too large for the app (over 200 MB). "
                         "Save it at a lower quality, or split it into smaller files."), 413


@app.errorhandler(500)
def _broken(err):
    return jsonify(error="Something went wrong inside the app while it handled this. "
                         "Please try again; if it keeps happening, the reason is in app.log."), 500


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "icon.ico")


@app.get("/api/alive")
def alive():
    """A stream each open page holds for as long as it is open.

    In --app mode the server uses it to notice that its window was closed."""
    def stream():
        with _pages_lock:
            _pages["open"] += 1
            _pages["ever"] = True
        try:
            while not _quitting.is_set():
                yield ": still here\n\n"
                _quitting.wait(2)
            # See app.js: the page closes itself instead of waiting for the next copy.
            yield "event: quit\ndata: -\n\n"
        finally:
            with _pages_lock:
                _pages["open"] -= 1
                _pages["last_closed"] = time.monotonic()
    return Response(stream(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.post("/api/goodbye")
def goodbye():
    """Sent by a page as it is closed or reloaded (see app.js)."""
    with _pages_lock:
        _pages["goodbye"] = time.monotonic()
    return "", 204


@app.post("/api/quit")
def quit_app():
    """Stop the app.  The installer asks for this before it updates or removes
    the program.  Only a program on this computer can ask, and a web page cannot:
    browsers do not let pages of other sites send the extra header."""
    if request.remote_addr not in ("127.0.0.1", "::1") or request.headers.get("X-Handwriting-App") != "quit":
        abort(403)

    def stop():
        print("Asked to stop; stopping.", flush=True)
        os._exit(0)
    _quitting.set()
    threading.Timer(1.0, stop).start()
    return jsonify(ok=True)


@app.get("/api/template.pdf")
def template_pdf():
    return Response(build_template_pdf(), mimetype="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=handwriting-template.pdf"})


@functools.lru_cache(maxsize=1)
def _template_picture():
    doc = pymupdf.open(stream=build_template_pdf(), filetype="pdf")
    return doc[0].get_pixmap(dpi=36, alpha=False).tobytes("png")


@app.get("/api/template.png")
def template_png():
    """A small picture of the template's first page, so the page can show what it looks like."""
    return Response(_template_picture(), mimetype="image/png",
                    headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/meta")
def meta():
    return jsonify(palette=list(PALETTE), inks=list(render.INKS),
                   papers=["white", "cream", "lined", "grid"], version=__version__,
                   uptime=round(time.monotonic() - _started, 1))


@app.get("/api/profiles")
def profiles():
    _builtins_placed()
    return jsonify([_summary(p) for p in list_profiles(PROFILES)])


@app.get("/api/builtins")
def builtins():
    """The profiles that came with the app, and whether each is in use."""
    _builtins_placed()
    out = []
    for name in _builtins():
        prof = Profile(BUILTIN, name)
        copy = _find_copy(name)
        out.append({"name": name, "present": copy is not None, "profile": copy,
                    "pages": (prof.builtin or {}).get("pages")})
    return jsonify(out)


@app.post("/api/builtins/<name>/restore")
def restore_builtin(name):
    """Put back a profile that came with the app, after it was deleted."""
    src = _builtins().get(name)
    if src is None:
        abort(404, "No such profile came with the app.")
    with _profile_lock, _placing_lock():
        copy = _find_copy(name)
        if copy:
            abort(400, f"This handwriting is there already, as the profile \"{copy}\".")
        os.makedirs(PROFILES, exist_ok=True)
        target = _free_name(name)
        if not _copy_builtin(name, src, target):
            abort(500, "The profile could not be copied.")
    return jsonify(_summary(_profile(target)))


@app.post("/api/profiles")
def create_profile():
    prof = _profile((request.get_json(silent=True) or {}).get("name", ""), must_exist=False)
    if not prof.exists():
        prof.save()
    return jsonify(_summary(prof))


@app.get("/api/profiles/<name>")
def get_profile(name):
    prof = _profile(name)
    out = _summary(prof)
    out["items"] = [{"id": g["id"], "char": g["char"], "source": g["source"]} for g in prof.glyphs]
    return jsonify(out)


@app.get("/api/profiles/<name>/export")
def export_profile_file(name):
    """The whole profile as one file, to keep or to move to another computer."""
    prof = _profile(name)
    return Response(export_profile(prof), mimetype="application/zip",
                    headers={"Content-Disposition": f"attachment; filename={name}-handwriting.zip",
                             "Cache-Control": "no-store"})


@app.post("/api/profiles/import")
def import_profile_file():
    """Add a profile from a file saved with the route above.  It gets the
    file's name, with a number added when that name is taken."""
    f = request.files.get("file")
    if f is None:
        abort(400, "No file uploaded.")
    stem = os.path.splitext(os.path.basename((f.filename or "").replace("\\", "/")))[0]
    stem = re.sub(r"-handwriting( ?\(\d+\))?$", "", stem)             # "name-handwriting (1).zip"
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-_")[:30] or "imported"
    data = f.read()
    with _profile_lock:
        name, n = base, 1
        while Profile(PROFILES, name).exists():
            n += 1
            name = f"{base}-{n}"
        try:
            prof = import_profile(PROFILES, data, name)
        except ValueError as exc:
            abort(400, str(exc))
    return jsonify(_summary(prof))


@app.delete("/api/profiles/<name>")
def delete_profile(name):
    prof = _profile(name)
    shutil.rmtree(prof.dir)
    return jsonify(ok=True)


@app.get("/api/profiles/<name>/glyphs/<gid>.png")
def glyph_png(name, gid):
    # Served straight from the image file: the profile view asks for hundreds
    # of these at once, so the glyph list is not re-read for each one.
    if not NAME_RE.match(name) or not re.fullmatch(r"[0-9a-f]{12}", gid):
        abort(404, "No such glyph.")
    mask = read_grey(os.path.join(PROFILES, name, "glyphs", gid + ".png"))
    if mask is None:
        abort(404, "No such glyph.")
    return _png(mask)


@app.delete("/api/profiles/<name>/glyphs/<gid>")
def delete_glyph(name, gid):
    with _profile_lock:
        prof = _profile(name)
        if not any(g["id"] == gid for g in prof.glyphs):
            abort(404, "No such glyph.")
        prof.remove(gid)
    return jsonify(_summary(prof))


def _sample(sid):
    sample = _samples.get(sid)
    if sample is None:
        abort(404, "This page is no longer in the app's memory. Please upload it again.")
    return sample


def _keep_sample(name, glyphs, wanted=()):
    """Remember a page of ordinary handwriting until it has been labelled.
    Returns its id, or None when too many pages are waiting already.

    ``wanted``: the pages the user's window is still waiting to label.  Pages
    nobody waits for any more (their window was closed or reloaded) make room
    first; a page that is waiting, such as the one on screen, is never dropped."""
    sid = uuid.uuid4().hex
    with _samples_lock:
        def full():
            pieces = sum(len(v["glyphs"]) for v in _samples.values())
            return len(_samples) >= MAX_SAMPLES or pieces + len(glyphs) > MAX_PIECES
        for old in [k for k in _samples if k not in wanted]:
            if not full():
                break
            del _samples[old]
        if _samples and full():
            return None
        _samples[sid] = {"name": name, "glyphs": glyphs}
    return sid


_known_pages = pages.Index()


def _page_files(first):
    """name -> pages.json of each profile that has one, the profile ``first``
    first; then those of profiles that came with the app and were deleted, so
    that their pages are still recognised (the page offers to bring them back)."""
    try:
        names = sorted(os.listdir(PROFILES), key=lambda n: n != first)
    except OSError:
        names = []
    found = {}
    for name in names:
        path = os.path.join(PROFILES, name, "pages.json")
        if NAME_RE.match(name) and os.path.isfile(path) and Profile(PROFILES, name).exists():
            found[name] = path
    for name, src in _builtins().items():
        path = os.path.join(src, "pages.json")
        if name not in found and os.path.isfile(path) and _find_copy(name) is None:
            found[name] = path
    return found


def _read_page(name, img, typeset, label, ordinary=False, wanted=()):
    """Work out what one uploaded image is and deal with it; returns its line of
    the report, or None for nothing to report.

    ``typeset``: the image is a PDF page of printed text.

    ``ordinary``: the user says that the app was wrong about this file: what it
    took for an unreadable template page is a page of ordinary writing, and
    what it called a printed page has handwriting on it (the image is then that
    page without its text).  Only those pages are dealt with; the others were
    dealt with when the file was first uploaded."""
    what = extract.read_page(img)
    if not typeset and what[0] != "template":       # a template page is never one of those pages
        files = _page_files(name)
        found = _known_pages.owner(img, files)
        if found:
            owner, n = found
            result = {"kind": "known", "file": label, "profile": owner, "page": n,
                      "of": _known_pages.count(files[owner])}
            if not files[owner].startswith(os.path.join(PROFILES, "")):
                result["gone"] = True               # came with the app, and the user deleted it
            return result
    if ordinary:
        if what[0] == "template" or (what[0] == "other" and not typeset):
            return None
    elif what[0] == "template":
        with _profile_lock:
            prof = _profile(name)                       # the newest state: uploads may overlap
            added = learn.add_template_page(prof, what[2], extract.SCALE)
        return {"kind": "template", "file": label, "page": what[1] + 1, "found": len(what[2]), "added": added}
    elif what[0] == "unreadable":
        return {"kind": "unreadable", "file": label, "message": what[1]}
    elif typeset:
        return {"kind": "typeset", "file": label}
    try:
        glyphs = freeform.segment_freeform(img)
    except ExtractError as exc:
        return {"kind": "error", "file": label, "message": str(exc)}
    except Exception:
        app.logger.exception("reading a page of handwriting failed")
        return {"kind": "error", "file": label, "message": "This picture could not be read."}
    sid = _keep_sample(label, glyphs, wanted)
    if sid is None:
        return {"kind": "full", "file": label}
    return {"kind": "freeform", "file": label, "sample": sid, "pieces": len(glyphs)}


@app.post("/api/profiles/<name>/upload")
def upload(name):
    """Take one uploaded file (a photo, a scan, or a PDF of scans) and work out
    what each image in it is.

    A page of the template is read into the profile at once.  Anything else is
    treated as a page of ordinary handwriting: it is cut into pieces and kept
    for the user to label (see the /api/samples routes).  A typeset PDF, which
    belongs in step 3, is reported as such.

    Form fields: ``ordinary=1`` when the user overrules what the app said about
    this file (see _read_page); ``waiting``, the ids of the pages the window is
    still waiting to label (see _keep_sample)."""
    _profile(name)
    f = request.files.get("file")
    if f is None:
        abort(400, "No file uploaded.")
    filename = os.path.basename((f.filename or "").replace("\\", "/")) or "file"
    ordinary = request.form.get("ordinary") == "1"
    wanted = {sid for sid in request.form.get("waiting", "").split(",") if sid}
    results, total, done = [], 1, 0
    try:
        info, pages = loader.open_upload(f.read(), filename, ink_only=ordinary)
        total = info["pages"]
        for img, typeset in pages:
            done += 1
            label = filename if total == 1 else f"{filename}, page {done}"
            result = _read_page(name, img, typeset, label, ordinary, wanted)
            del img
            if result is None:
                continue
            if result["kind"] == "error" and info["typeset"] and not typeset and not ordinary:
                continue                    # an empty page, or a figure, in a printed document
            results.append(result)
            if result["kind"] == "freeform":
                wanted.add(result["sample"])
            if (info["all_typeset"] and not ordinary and done == min(total, 3) and len(results) == done
                    and all(r["kind"] == "typeset" for r in results)):
                # The document to convert, given here by mistake: no need to go through all of it.
                pages.close()
                break
    except ExtractError as exc:
        results.append({"kind": "error", "file": filename, "message": str(exc)})
    except Exception:
        app.logger.exception("reading an upload failed")
        results.append({"kind": "error", "file": filename,
                        "message": "This file could not be opened as a picture or a PDF."})
    else:
        if results and all(r["kind"] == "typeset" for r in results):
            results = [{"kind": "typeset", "file": filename, "whole": True}]
        elif (results and done < total and len(results) == done
              and all(r["kind"] == "known" and r["profile"] == results[0]["profile"]
                      and r.get("page") == i + 1 and r.get("of") == total for i, r in enumerate(results))):
            pass                            # the very file a profile was made from: the rest are known too
        elif done < total and not ordinary:
            results.append({"kind": "note", "file": filename,
                            "message": f"This PDF has more pages than the app reads in one go: only the "
                                       f"first {done} were read. To use the others, save them as a PDF "
                                       "of their own."})
    return jsonify(results=results, profile=_summary(_profile(name)))


@app.get("/api/samples/<sid>")
def sample_pieces(sid):
    """The pieces of a page of ordinary handwriting, each with a guess at what
    it is.  The guesses use the profile as it is now, so each labelled page
    improves the guesses for the next."""
    sample = _sample(sid)
    glyphs = sample["glyphs"]
    guesses = [""] * len(glyphs)
    name = request.args.get("profile", "")
    if NAME_RE.match(name):
        try:
            guesses = suggest.suggest_from_profile(Profile(PROFILES, name), glyphs)
        except Exception:
            app.logger.exception("guessing failed")
    return jsonify(name=sample["name"], glyphs=[
        {"index": i, "line": g["line"], "suggestion": guesses[i] or g.get("suggestion", ""),
         "w": g["box"][2] - g["box"][0], "h": g["box"][3] - g["box"][1]}
        for i, g in enumerate(glyphs)])


@app.get("/api/samples/<sid>/<int:index>.png")
def sample_png(sid, index):
    glyphs = _sample(sid)["glyphs"]
    if not 0 <= index < len(glyphs):
        abort(404, "No such piece.")
    return _png(glyphs[index]["mask"])


@app.post("/api/profiles/<name>/samples/<sid>")
def save_sample(name, sid):
    """Store the pieces of a page that the user has labelled."""
    glyphs = _sample(sid)["glyphs"]
    body = request.get_json(silent=True) or {}
    labels = {}
    for key, value in (body.get("labels") or {}).items():
        if isinstance(value, str) and len(value.strip()) == 1 and str(key).isdigit():
            labels[int(key)] = value.strip()
    with _profile_lock:
        prof = _profile(name)
        result = freeform.add_freeform_glyphs(prof, glyphs, labels)
    with _samples_lock:
        _samples.pop(sid, None)
    result["profile"] = _summary(prof)
    return jsonify(result)


@app.delete("/api/samples/<sid>")
def drop_sample(sid):
    with _samples_lock:
        _samples.pop(sid, None)
    return "", 204


def _convert_options(form):
    """The conversion options a form asks for, checked."""
    try:
        mess = min(2.5, max(0.0, float(form.get("messiness", 1))))
        dpi = min(300, max(100, int(form.get("dpi", 200))))
    except ValueError:
        abort(400, "Bad option value.")
    page_size = form.get("page_size", "auto")
    if page_size not in render.PAGE_SIZES:
        abort(400, "Bad page size.")
    return {"ink": form.get("ink", "blue"), "paper": form.get("paper", "white"),
            "messiness": mess, "dpi": dpi, "page_size": page_size}


@app.post("/api/convert")
def convert():
    prof = _profile(request.form.get("profile", ""))
    upload = request.files.get("pdf")
    if upload is None:
        abort(400, "No PDF uploaded.")
    data = upload.read()
    if data[:5] != b"%PDF-":
        abort(400, "That file is not a PDF.")
    options = _convert_options(request.form)
    try:
        pdf, report = render.convert_pdf(data, prof, **options)
    except ValueError as exc:
        abort(400, str(exc))
    except Exception:
        app.logger.exception("conversion failed")
        abort(400, "Could not process that PDF.")
    stem = os.path.splitext(os.path.basename(upload.filename or "document"))[0] or "document"
    # HTTP headers are Latin-1 only; the page names the download itself anyway.
    safe = "".join(c if (c.isascii() and c.isalnum()) or c in "-_" else "_" for c in stem)[:60]
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": f"attachment; filename={safe}-handwritten.pdf",
        "X-Report": json.dumps(report, ensure_ascii=True),
    })


# ---------------------------------------------------------------- solving questions
_latex = tex.Latex(TEX)
_solves = OrderedDict()                         # run id -> state, as the page sees it
_solves_lock = threading.Lock()
_solving = threading.Lock()                     # one run with Claude at a time
MAX_SOLVES = 10
SOLVE_FILES = {"handwritten": ("answers-handwritten.pdf", "application/pdf"),
               "typeset": ("answers-typeset.pdf", "application/pdf"),
               "tex": ("answers.tex", "text/plain; charset=utf-8")}


def _claude_key():
    try:
        with open(CLAUDE_KEY, encoding="utf-8") as f:
            key = json.load(f).get("api_key")
    except (OSError, ValueError, AttributeError):
        return None
    return key.strip() if isinstance(key, str) and key.strip() else None


def _claude_access():
    """Where access to Claude comes from: "key" (saved in the app),
    "environment" (ANTHROPIC_API_KEY), "signin" (``ant auth login``) or None."""
    if _claude_key():
        return "key"
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return "environment"
    try:
        from anthropic.lib.credentials import default_credentials
        if default_credentials():
            return "signin"
    except Exception:
        pass
    return None


def _claude_client(key=None):
    import anthropic                                            # only needed here: the app starts without it
    key = key or _claude_key()
    return anthropic.Anthropic(api_key=key, max_retries=3) if key else anthropic.Anthropic(max_retries=3)


def _claude_error(exc):
    """What to tell the user about an error from Anthropic, or None if it is not one."""
    try:
        import anthropic
    except ImportError:
        return None
    if isinstance(exc, anthropic.AuthenticationError):
        return "Anthropic refused the API key. Check it under “Claude access”."
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "This API key may not be used for this. Check its workspace and limits in the Anthropic Console."
    if isinstance(exc, anthropic.RateLimitError):
        return "Anthropic's limit on requests was reached. Wait a minute and try again."
    if isinstance(exc, anthropic.APIStatusError):
        message = getattr(exc, "message", "") or str(exc)
        if "credit balance" in message.lower():
            return ("Your Anthropic account has no credit left. Add some in the Anthropic Console "
                    "(Settings, Billing) and try again.")
        if exc.status_code == 413:
            return "The questions are too large to send at once. Send fewer pages at a time."
        if exc.status_code >= 500:
            return "Anthropic's service is busy or not answering right now. Try again in a few minutes."
        return f"Anthropic could not take this request ({exc.status_code}): {message}"
    if isinstance(exc, anthropic.APIConnectionError):
        return "Anthropic could not be reached. Check the internet connection and try again."
    if isinstance(exc, TypeError) and "authentication" in str(exc).lower():
        return "Claude is not set up yet: add your API key under “Claude access”."
    return None


def _solver_state():
    library = importlib.util.find_spec("anthropic") is not None
    key = _claude_key()
    with _solves_lock:
        running = [j["id"] for j in _solves.values() if j["state"] == "working"]
    return {"library": library, "access": _claude_access() if library else None,
            "key_end": key[-4:] if key else None, "latex": _latex.describe(),
            "running": running[0] if running else None, "model": solver.MODEL}


@app.get("/api/solver")
def solver_state():
    return jsonify(_solver_state())


@app.post("/api/solver/key")
def solver_key():
    key = str((request.get_json(silent=True) or {}).get("api_key") or "").strip()
    if not re.fullmatch(r"sk-ant-[A-Za-z0-9_\-]{20,300}", key):
        abort(400, "That is not an Anthropic API key: those begin with sk-ant-.")
    try:
        _claude_client(key).models.list(limit=1)               # free, and tells a refused key
    except ImportError:
        abort(500, "The library for Claude is missing: run the installer again.")
    except Exception as exc:
        message = _claude_error(exc)
        if message and "refused" in message:
            abort(400, "Anthropic refused this key. Copy it again from the Anthropic Console.")
        if not message or "could not be reached" not in message:
            abort(400, message or "The key could not be checked.")
        # Offline: keep it anyway; it is tried when it is used.
    os.makedirs(DATA, exist_ok=True)
    tmp = CLAUDE_KEY + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump({"api_key": key}, f)
    os.replace(tmp, CLAUDE_KEY)
    return jsonify(_solver_state())


@app.delete("/api/solver/key")
def solver_key_remove():
    try:
        os.remove(CLAUDE_KEY)
    except OSError:
        pass
    return jsonify(_solver_state())


@app.post("/api/solver/latex")
def solver_latex():
    """Download LaTeX now, before it is needed."""
    if not _latex.describe()["ready"]:
        _latex.fetch(wait=False)
    return jsonify(_solver_state())


def _solve_folder(run):
    return os.path.join(SOLUTIONS, run["id"])


def _solve_public(run):
    keys = ("id", "state", "step", "detail", "error", "warning", "dollars", "report", "body", "files",
            "latex_download", "options", "retyped")
    return {k: run.get(k) for k in keys}


def _new_run(options):
    run = {"id": uuid.uuid4().hex[:12], "state": "working", "step": "Starting", "detail": "",
           "error": None, "warning": None, "dollars": 0.0, "report": None, "body": None, "defs": "",
           "files": [], "options": options, "retyped": False, "stop": threading.Event()}
    with _solves_lock:
        _solves[run["id"]] = run
        while len(_solves) > MAX_SOLVES:
            old = next(iter(_solves))
            if _solves[old]["state"] == "working":
                break
            _solves.pop(old)
            shutil.rmtree(os.path.join(SOLUTIONS, old), ignore_errors=True)
    os.makedirs(_solve_folder(run), exist_ok=True)
    return run


def _solve_options(form):
    try:
        size = min(48.0, max(12.0, float(form.get("size", 30))))
    except ValueError:
        abort(400, "Bad writing size.")
    options = _convert_options(form)
    options["page_size"] = options["page_size"] if options["page_size"] in render.SHEETS else "letter"
    return {"size": size, "copy": form.get("copy") in ("1", "true", "on"),
            "profile": form.get("profile", ""), "convert": options}


@app.post("/api/solve")
def solve_start():
    options = _solve_options(request.form)
    _profile(options["profile"])                                # exists
    files = [(f.filename or "questions", f.read()) for f in request.files.getlist("questions")]
    if sum(len(d) for _, d in files) > 30 * 2**20:
        abort(400, "The questions are too large: send at most 30 MB at a time.")
    try:
        blocks = solver.question_blocks(files, request.form.get("text", ""))
    except solver.SolveError as exc:
        abort(400, str(exc))
    if not _solving.acquire(blocking=False):
        abort(409, "Claude is already working on questions. Wait for that run to finish, or stop it.")
    try:
        run = _new_run(options)
        threading.Thread(target=_solve_run, args=(run, blocks), daemon=True).start()
    except BaseException:
        _solving.release()
        raise
    return jsonify(_solve_public(run))


def _find_run(run_id):
    with _solves_lock:
        run = _solves.get(run_id)
    if run is None:
        abort(404, "That run is no longer here.")
    return run


@app.get("/api/solve/<run_id>")
def solve_status(run_id):
    return jsonify(_solve_public(_find_run(run_id)))


@app.post("/api/solve/<run_id>/stop")
def solve_stop(run_id):
    run = _find_run(run_id)
    run["stop"].set()
    return jsonify(_solve_public(run))


@app.post("/api/solve/<run_id>/typeset")
def solve_typeset(run_id):
    """Typeset a body the user corrected, and write it by hand again (no Claude)."""
    run = _find_run(run_id)
    body = (request.get_json(silent=True) or {}).get("body")
    if not isinstance(body, str) or not body.strip():
        abort(400, "There is no LaTeX to typeset.")
    if len(body) > 400_000:
        abort(400, "That is too much LaTeX.")
    if not _solving.acquire(blocking=False):
        abort(409, "Claude is already working on questions. Wait for that run to finish.")
    try:
        if run["state"] == "working":
            abort(409, "This run is still working.")
        run.update(state="working", step="Typesetting", detail="", error=None, warning=None, retyped=True,
                   stop=threading.Event())
        run["body"], defs = solver.clean_body(body)
        run["defs"] = defs or run["defs"]
        threading.Thread(target=_solve_run, args=(run, None), daemon=True).start()
    except BaseException:
        _solving.release()
        raise
    return jsonify(_solve_public(run))


@app.get("/api/solve/<run_id>/file/<kind>")
def solve_file(run_id, kind):
    run = _find_run(run_id)
    if kind not in SOLVE_FILES or kind not in run["files"]:
        abort(404, "That file is not ready.")
    name, mime = SOLVE_FILES[kind]
    as_file = request.args.get("download") == "1"
    return send_from_directory(_solve_folder(run), name, mimetype=mime, as_attachment=as_file,
                               download_name=name, max_age=0)


def _solve_run(run, blocks):
    """A run, in its own thread: Claude's answers (unless ``blocks`` is None:
    the body is already there), typeset, then written by hand."""
    opts = run["options"]
    stopped = run["stop"].is_set
    client = None
    try:
        engine, _ = _latex.engine()
        if engine is None and not _latex.describe()["downloading"]:
            _latex.fetch(wait=False)                            # while Claude works
        if blocks is not None:
            # Only a run with questions asks Claude, and may ask it again to correct the
            # LaTeX: answers the user corrected are typeset as they are, at no cost.
            try:
                client = _claude_client()
            except ImportError:
                raise solver.SolveError("The library for Claude is missing: run the installer again.") from None
            run.update(step="Claude is reading the questions", detail="")

            def progress(phase, written):
                if phase == "thinking" and not written:
                    run.update(step="Claude is working out the answers",
                               detail="This can take a few minutes for hard questions.")
                elif phase == "writing":
                    run.update(step="Claude is writing the answers", detail=f"{written:,} characters so far")
            body, defs, dollars = solver.solve(client, blocks, opts["copy"], opts["size"],
                                               opts["convert"]["page_size"], progress, stopped)
            run["dollars"] += dollars
            run.update(body=body, defs=defs)
        _typeset_and_write(run, client)
        run.update(state="done", step="Done", detail="")
    except solver.Stopped:
        run.update(state="stopped", step="Stopped", detail="")
    except (solver.SolveError, tex.TexError) as exc:
        run.update(state="failed", step="Stopped", detail="", error=str(exc))
    except Exception as exc:                                    # noqa: BLE001 - told to the user
        message = _claude_error(exc)
        if message is None:
            app.logger.exception("solving failed")
            message = f"Something went wrong: {exc}"
        run.update(state="failed", step="Stopped", detail="", error=message)
    finally:
        _solving.release()


def _write_solve_file(run, kind, data):
    name = SOLVE_FILES[kind][0]
    mode = "w" if isinstance(data, str) else "wb"
    with open(os.path.join(_solve_folder(run), name), mode, **({"encoding": "utf-8"} if mode == "w" else {})) as f:
        f.write(data)
    if kind not in run["files"]:
        run["files"].append(kind)


def _wait_for_latex(run):
    engine, _ = _latex.engine()
    while engine is None:
        state = _latex.download or _latex.fetch(wait=False)
        if state["state"] == "failed":
            raise tex.TexError(state.get("error") or "LaTeX could not be downloaded.")
        if state["state"] == "running":
            mb = lambda n: n / 2**20                            # noqa: E731
            if state.get("step") == "unpack":
                run.update(step="Setting up LaTeX (only the first time)",
                           detail=f"Unpacking: {state['done']:,} of {state['total']:,} files")
            else:
                run.update(step="Downloading LaTeX (only the first time)",
                           detail=f"{mb(state['done']):.0f} of {mb(state['total']):.0f} MB")
            if run["stop"].is_set():
                raise solver.Stopped()
            time.sleep(0.5)
        elif state["state"] == "done":
            engine, _ = _latex.engine()
            if engine is None:
                raise tex.TexError("LaTeX was downloaded but does not run on this computer.")
        else:
            _latex.download = None
    return engine


def _typeset_and_write(run, client):
    opts = run["options"]
    size, sheet = opts["size"], opts["convert"]["page_size"]
    geometry, _ = solver.layout(size, sheet)
    too_wide = 0.8 * geometry["m"] * 72                         # points past the text that run off the sheet
    engine = _wait_for_latex(run)
    folder = _solve_folder(run)
    pdf = errors = None
    for attempt in range(4):
        source, first = solver.document(run["body"], run["defs"], size, sheet)
        _write_solve_file(run, "tex", source)
        run.update(step="Typesetting the answers", detail="")
        pdf, log = tex.run_latex(engine, source, folder)
        errors, wide = tex.problems(log, first)
        wide = [(n, pt) for n, pt in wide if pt > too_wide]
        if (not errors and not wide) or client is None or attempt == 3:
            break
        what = f"LaTeX stopped at line {errors[0][0]}" if errors and errors[0][0] else \
            "LaTeX reported a problem" if errors else "Some lines are too wide for the page"
        run.update(step=f"{what}: Claude is correcting it", detail=f"Correction {attempt + 1} of 3")
        body, defs, dollars = solver.fix(client, run["body"], errors, wide, size, sheet,
                                         lambda *_: None, run["stop"].is_set)
        run["dollars"] += dollars
        run["body"] = body
        run["defs"] = "\n".join(dict.fromkeys(filter(None, (run["defs"] + "\n" + defs).splitlines())))
    if pdf is None:
        where = f" (line {errors[0][0]} of the LaTeX)" if errors and errors[0][0] else ""
        reason = errors[0][1] if errors else "it stopped without saying why"
        raise solver.SolveError(f"LaTeX could not typeset the answers{where}: {reason}. "
                                "You can correct the LaTeX below and typeset it again.")
    if errors:
        run["warning"] = ("LaTeX reported problems, so parts of the answers may be missing or wrong: "
                          + errors[0][1] + ". Check the typeset PDF.")
    _write_solve_file(run, "typeset", pdf)
    run.update(step="Writing the answers by hand", detail="")
    prof = _profile(opts["profile"])

    def progress(done, total):
        run.update(detail=f"Page {done} of {total}")
    out, report = render.convert_pdf(pdf, prof, progress=progress, **opts["convert"])
    _write_solve_file(run, "handwritten", out)
    run["report"] = report


def _listening(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _this_app(host, port):
    """What /api/meta says if the program answering on host:port is another
    copy of this app; otherwise None."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{host}:{port}/api/meta", timeout=3) as res:
            info = json.load(res)
        return info if "palette" in info else None
    except Exception:
        return None


def _port_state(host, port):
    """Whether this program could listen on the port: "free", "taken" (another
    program holds it) or "kept" (the system refuses it to everyone: Windows keeps
    ranges of ports back for Hyper-V, WSL and Docker)."""
    try:
        with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as probe:
            if os.name != "nt":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)     # as the web server does
            probe.bind((host, port))
        return "free"
    except PermissionError:
        return "kept"
    except OSError:
        return "taken"


def _noted_port():
    """The port a copy wrote down because it could not have the usual one, or None."""
    try:
        with open(PORT_NOTE, encoding="ascii") as fh:
            port = int(fh.read().strip())
        return port if 0 < port < 65536 else None
    except (OSError, ValueError):
        return None


def _note_port(port, first):
    """Write down where this copy is, so that a later start and the installer find
    it even if the ports before it are free again by then."""
    try:
        if port == first:
            os.remove(PORT_NOTE)
        else:
            with open(PORT_NOTE, "w", encoding="ascii") as fh:
                fh.write(str(port))
    except OSError:
        pass


def _look(host, local, first, refused=()):
    """Look for a copy of the app that is already running and for a port to use.

    Returns ((port, what the copy says about itself) or None, a free port or
    None, the ports that are held by a program that does not answer).

    A copy takes the first port it can from ``first`` upwards, so the search
    ends at the first free port.  Each port is tried before it is asked: a port
    that another start took a moment ago is then found to be taken, instead of
    being passed over for the next one (asking a port where nothing answers
    takes half a second on Windows, long enough for that to happen)."""
    noted = _noted_port()
    if noted is not None and _listening(local, noted):
        info = _this_app(local, noted)
        if info:
            return (noted, info), None, []
    silent = []
    for port in range(first, first + 30):
        state = "taken" if port in refused else _port_state(host, port)
        if state == "kept":
            continue                        # no program can have it, a copy of the app included
        if _listening(local, port):
            info = _this_app(local, port)
            if info:
                return (port, info), None, silent
        elif state == "free":
            return None, port, silent
        else:
            silent.append(port)
    return None, None, silent


def _any_port(host):
    """A port the system picks itself, for when a whole block of ports is kept back."""
    try:
        with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as probe:
            probe.bind((host, 0))
            return probe.getsockname()[1]
    except OSError:
        return None


def _app_browser():
    """A Chromium-based browser that can show a page in a plain window of its
    own (no tabs or address bar): Microsoft Edge, which every Windows 10/11
    PC has, or Chrome.  HW_BROWSER overrides the choice.  None if not found."""
    override = os.environ.get("HW_BROWSER")
    if override:
        return override if os.path.isfile(override) else shutil.which(override)
    found = []
    if os.name == "nt":
        roots = [os.environ.get(v) for v in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        for sub in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            found += [os.path.join(root, sub) for root in roots if root]
    elif sys.platform == "darwin":
        found += ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                  "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
    for path in found:
        if os.path.isfile(path):
            return path
    for name in ("msedge", "microsoft-edge", "google-chrome", "chrome", "chromium", "chromium-browser"):
        path = shutil.which(name)
        if path:
            return path
    return None


def _show(url, own_window):
    """Open the app: in its own window when asked and possible, else a browser tab."""
    browser = _app_browser() if own_window else None
    if browser:
        try:
            subprocess.Popen([browser, f"--app={url}", "--window-size=1180,920"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True)
            return
        except OSError:
            pass
    webbrowser.open(url)


def _show_running(host, port, own_window):
    """Show the copy of the app that is already running.  False if it has stopped.

    That copy stops a few seconds after its last window is closed, so it is
    first held open the way a page holds it, until the new window has had time
    to connect: otherwise an icon clicked just after the window was closed
    would open a window onto a program that is about to end."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        held = opener.open(f"http://{host}:{port}/api/alive", timeout=5)
    except urllib.error.HTTPError:
        held = None                         # an older version: it does not stop by itself
    except Exception:
        return False
    _show(f"http://{host}:{port}/", own_window)
    if held is not None:
        time.sleep(20)
        held.close()
    return True


def _open_when_ready(host, port, own_window):
    """Show the app as soon as the server answers."""
    for _ in range(150):
        if _listening(host, port):
            _show(f"http://{host}:{port}/", own_window)
            return
        time.sleep(0.2)


def _stop_when_closed(grace=8, lost=120, never_opened=300):
    """--app mode: end the program once its window has been closed.

    A page says goodbye as it closes (see app.js); the program then ends after
    ``grace`` seconds, which is long enough for a page that was only reloaded
    to come back.  A connection that just breaks is not a closed window:
    browsers cut every connection when the PC goes to sleep and reconnect once
    it is awake again.  The page then gets ``lost`` seconds to come back.
    ``never_opened`` ends a copy whose window failed to appear, so it does not
    linger unseen.

    Seconds are counted one per turn of the loop instead of being read from a
    clock, so that time the PC spends asleep does not count."""
    idle = 0
    while True:
        time.sleep(1)
        with _pages_lock:
            opened, ever = _pages["open"], _pages["ever"]
            closed, goodbye = _pages["last_closed"], _pages["goodbye"]
        if opened:
            idle = 0
            continue
        idle += 1
        # The goodbye comes just before the connection is seen to close; an older one
        # belongs to an earlier reload.
        said_goodbye = goodbye is not None and goodbye > closed - 8
        if idle > (never_opened if not ever else grace if said_goodbye else lost):
            print("Window closed; stopping." if ever else "No window opened; stopping.", flush=True)
            os._exit(0)


def _console_no_quick_edit():
    """Windows console: a click inside the window starts a text selection,
    which pauses every program writing to it, and so every request."""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetStdHandle.argtypes = [wintypes.DWORD]
        k32.GetStdHandle.restype = wintypes.HANDLE
        k32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetConsoleMode.restype = wintypes.BOOL
        k32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.SetConsoleMode.restype = wintypes.BOOL
        handle = k32.GetStdHandle(0xFFFFFFF6)                  # STD_INPUT_HANDLE
        mode = wintypes.DWORD()
        if handle and k32.GetConsoleMode(handle, ctypes.byref(mode)):
            # clear QUICK_EDIT (0x40) and MOUSE_INPUT (0x10), set EXTENDED_FLAGS (0x80)
            k32.SetConsoleMode(handle, (mode.value & ~0x0050) | 0x0080)
    except Exception:
        pass


def main():
    _console_no_quick_edit()
    os.makedirs(PROFILES, exist_ok=True)
    host = os.environ.get("HW_HOST", "127.0.0.1")
    first = int(os.environ.get("HW_PORT", "5000"))
    local = "127.0.0.1" if host in ("0.0.0.0", "") else host
    own_window = "--app" in sys.argv[1:]
    want_browser = own_window or "--open" in sys.argv[1:]
    if os.name == "nt":
        # With this option Windows lets two programs listen on one port without
        # complaint; without it the second is refused, as everywhere else.
        werkzeug.serving.BaseWSGIServer.allow_reuse_address = False

    server, refused, stopped = None, set(), 0
    while server is None:
        running, port, silent = _look(host, local, first, refused)
        if running and (refused or (want_browser and running[1].get("uptime", 99) < 12)):
            # It was started a moment before this one (the icon was clicked twice,
            # say): its own window is on its way, so a second one is not opened.
            print("The app is just starting already; leaving the window to that start.")
            return
        if running:
            print(f"The app is already running at http://{local}:{running[0]}/")
            if not want_browser or _show_running(local, running[0], own_window):
                return
            stopped += 1
            if stopped > 3:
                sys.exit("A copy of the app is running but does not answer.\n"
                         "Restarting the computer clears this.")
            print("It has just stopped (its window was closed); starting it again.")
            continue
        if port is None and len(refused) < 40:
            port = _any_port(host)
        if port is None:
            sys.exit(f"The app could not open a port to work on (it tried {first} and the ports after it).\n"
                     "Restarting the computer usually clears this.")
        try:
            # Request handling is threaded: a long conversion must not block the page.
            server = werkzeug.serving.make_server(host, port, app, threaded=True)
        except (SystemExit, OSError):       # werkzeug reports a refused port by exiting
            refused.add(port)
            time.sleep(0.5)
            continue
        if silent:
            # A port before this one was held by a program that did not answer.  If
            # that was another start of the app, caught between taking its port and
            # listening on it, it answers by now and this start gives way to it.
            time.sleep(0.5)
            for earlier in silent:
                info = _this_app(local, earlier) if _listening(local, earlier) else None
                if info and info.get("uptime", 99) < 12:
                    server.server_close()
                    print("The app is just starting already; leaving the window to that start.")
                    return

    _note_port(port, first)
    if port != first:
        print(f"Port {first} cannot be used (another program has it, or Windows keeps it for itself), "
              f"so the app is using port {port}.")
    print(f"LaTeX to Handwriting {__version__} is running at http://{local}:{port}/")
    if own_window:
        threading.Thread(target=_stop_when_closed, daemon=True).start()
    else:
        print("Keep this window open while you use it. To stop the app, close this window.")
    if want_browser:
        threading.Thread(target=_open_when_ready, args=(local, port, own_window), daemon=True).start()
    # Requests are not logged: errors still are.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    server.serve_forever()


if __name__ == "__main__":
    main()
