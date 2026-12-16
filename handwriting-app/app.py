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
TEX = os.environ.get("HW_TEX") or tex.folder(HERE)   # None: a folder of this account's own in ProgramData
ACCOUNT = tex.account_key()     # the Windows account this copy runs for (see /api/meta)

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
    prof.changed()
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
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(409)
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


_LOCAL_NAMES = ("127.0.0.1", "localhost", "[::1]")


def _local_only():
    """Whether the app listens on this computer only (as it does unless HW_HOST says otherwise)."""
    return os.environ.get("HW_HOST", "127.0.0.1") in ("127.0.0.1", "localhost", "::1")


@app.before_request
def _own_page_only():
    """Only the app's own page may use the app.  It listens on this computer
    only, but a web page from any site can still send requests to it, and,
    with its own name pointed at this computer (DNS rebinding), read the
    answers too.  So:
    - the address asked for must be this computer's own name;
    - a request that changes something must not come from another site's
      page, as browsers say in Origin and Sec-Fetch-Site;
    - a request that can spend money or touches the API key must carry a
      header that only the app's own page sends: a page of another site
      cannot add it without the app agreeing, which it never does."""
    if _local_only():
        host = (request.host or "").lower()
        name = host[:host.rindex(":")] if host.rfind(":") > host.rfind("]") else host
        if name not in _LOCAL_NAMES:
            abort(403, "This app answers only its own page, at http://127.0.0.1.")
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    origin = request.headers.get("Origin")
    if origin is not None and origin.lower() != f"{request.scheme}://{request.host}".lower():
        abort(403, "A page of another site may not use this app.")
    if request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
        abort(403, "A page of another site may not use this app.")
    if request.path.startswith("/api/solve") and not request.headers.get("X-Handwriting-App"):
        abort(403, "Only the app's own page can do this.")
    return None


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
    if _busy(download=False):
        # Answers being made (paid for) would be lost: the installer waits, and asks
        # again (see close_running_app).  A LaTeX download is started again later.
        return jsonify(busy=True, error="The app is making answers."), 409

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
    # ``account``: every Windows account signed in at the same time shares 127.0.0.1, so a
    # copy that is found there may be another account's (see _this_app and the installer).
    return jsonify(palette=list(PALETTE), inks=list(render.INKS),
                   papers=["white", "cream", "lined", "grid"], version=__version__,
                   uptime=round(time.monotonic() - _started, 1), account=ACCOUNT)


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
_latex = tex.Latex(TEX, record=tex.account_record() or os.path.join(DATA, tex.RECORD))
_solves = OrderedDict()                         # run id -> state, oldest first; each also kept on disk
_solves_lock = threading.Lock()
_solving = threading.Lock()                     # one run with Claude at a time
MAX_SOLVES = 10
SOLVE_FILES = {"handwritten": ("answers-handwritten.pdf", "application/pdf"),
               "typeset": ("answers-typeset.pdf", "application/pdf"),
               "tex": ("answers.tex", "text/plain; charset=utf-8")}
RUN_FILE = "run.json"
# What the page is told about a run, and what is kept of it on disk.
RUN_KEYS = ("id", "created", "title", "state", "step", "detail", "error", "warning", "dollars", "report",
            "body", "files", "options", "retyped",
            "cost_floor",       # dollars is only the least it cost: a reply was cut off before Anthropic said
            "stale",            # the PDFs are of the LaTeX from before (the new LaTeX is being, or failed to be, typeset)
            "answers_note")     # what is missing from Claude's answers: told again each time they are typeset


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


def _error_kind(exc):
    """The type Anthropic gave an error ("overloaded_error"...), or None.  An
    error that arrives in the middle of a reply has only this to go by: its
    HTTP status is the 200 the reply began with."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        inner = body.get("error")
        if isinstance(inner, dict) and isinstance(inner.get("type"), str):
            return inner["type"]
    return None


def _broken_connection(exc):
    """Whether ``exc`` is the HTTP library's own error for a connection that broke
    off while a reply streamed in (the library for Claude passes it on as it is)."""
    for name in ("httpx2", "httpx"):
        error = getattr(sys.modules.get(name), "TransportError", None)
        if isinstance(error, type) and isinstance(exc, error):
            return True
    return False


def _claude_error(exc):
    """What to tell the user about an error from Anthropic, or None if it is not one."""
    try:
        import anthropic
    except ImportError:
        return None
    kind = _error_kind(exc)
    busy = "Anthropic's service is busy or not answering right now. Try again in a few minutes."
    if isinstance(exc, anthropic.AuthenticationError) or kind == "authentication_error":
        return "Anthropic refused the API key. Check it under “Claude access”."
    if isinstance(exc, anthropic.PermissionDeniedError) or kind == "permission_error":
        return "This API key may not be used for this. Check its workspace and limits in the Anthropic Console."
    if isinstance(exc, anthropic.RateLimitError) or kind == "rate_limit_error":
        return "Anthropic's limit on requests was reached. Wait a minute and try again."
    if isinstance(exc, anthropic.APIStatusError):
        message = getattr(exc, "message", "") or str(exc)
        if "credit balance" in message.lower() or kind == "billing_error":
            return ("Your Anthropic account has no credit left. Add some in the Anthropic Console "
                    "(Settings, Billing) and try again.")
        if exc.status_code == 413 or kind == "request_too_large":
            return "The questions are too large to send at once. Send fewer pages at a time."
        if exc.status_code >= 500 or kind in ("overloaded_error", "api_error", "timeout_error"):
            return busy
        if exc.status_code == 200:
            return f"Anthropic's reply broke off partway ({kind or 'no reason given'}). Try again."
        return f"Anthropic could not take this request ({exc.status_code}): {message}"
    if getattr(exc, "began", False) and (isinstance(exc, anthropic.APIConnectionError) or _broken_connection(exc)):
        return ("The connection to Anthropic broke off while Claude was working on the answers. "
                "Check the internet connection and try again.")
    if isinstance(exc, anthropic.APIConnectionError):
        return "Anthropic could not be reached. Check the internet connection and try again."
    if _broken_connection(exc):
        return "The connection to Anthropic broke off. Check the internet connection and try again."
    if isinstance(exc, TypeError) and "authentication" in str(exc).lower():
        return "Claude is not set up yet: add your API key under “Claude access”."
    return None


def _solver_state():
    library = importlib.util.find_spec("anthropic") is not None
    key = _claude_key()
    with _solves_lock:
        runs = [{k: r.get(k) for k in ("id", "created", "title", "state")} for r in reversed(_solves.values())]
    running = [r["id"] for r in runs if r["state"] == "working"]
    return {"library": library, "access": _claude_access() if library else None,
            "key_end": key[-4:] if key else None, "latex": _latex.describe(),
            "running": running[0] if running else None, "runs": runs,
            "latest": runs[0]["id"] if runs else None, "model": solver.MODEL}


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
    _retry(lambda: os.replace(tmp, CLAUDE_KEY))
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
    """Get LaTeX now, before it is needed ("Download LaTeX now"), or try again
    once it did not run ("Try LaTeX again")."""
    if not _latex.describe()["ready"]:
        _latex.fetch(wait=False, again=True)
    return jsonify(_solver_state())


def _solve_folder(run):
    return os.path.join(SOLUTIONS, run["id"])


def _solve_public(run):
    return {k: run.get(k) for k in RUN_KEYS}


def _save_run(run):
    """Keep what the page shows of a run on disk, so that the answers are still
    there after the window is reloaded or the app is started again."""
    folder = _solve_folder(run)
    tmp = os.path.join(folder, RUN_FILE + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_solve_public(run), f)
            f.flush()
            os.fsync(f.fileno())        # on disk before it replaces the last: a power cut leaves one whole
        _retry(lambda: os.replace(tmp, os.path.join(folder, RUN_FILE)))
    except (OSError, TypeError, ValueError):
        app.logger.exception("could not keep run %s", run["id"])


def _remove_file(path):
    try:
        _retry(lambda: os.remove(path))
    except OSError:
        pass


def _evict():
    """Take the oldest runs off the list (never one at work) until MAX_SOLVES
    are left: their folders, to be removed.  Called with _solves_lock held."""
    gone = []
    while len(_solves) > MAX_SOLVES:
        old = next((k for k, r in _solves.items() if r["state"] != "working"), None)
        if old is None:
            break
        _solves.pop(old)
        gone.append(os.path.join(SOLUTIONS, old))
    return gone


def _load_runs():
    """At start: the runs kept on disk.  A run that was at work when the app
    ended is shown as stopped; folders that hold no run are removed."""
    try:
        names = os.listdir(SOLUTIONS)
    except OSError:
        return
    found = []
    for name in names:
        folder = os.path.join(SOLUTIONS, name)
        if not re.fullmatch(r"[0-9a-f]{12}", name) or not os.path.isdir(folder):
            continue
        saved = _read_run(folder, name)
        if saved is None:
            # Its record is lost (the computer stopped as it was written, say), but not
            # necessarily its answers: those are shown with what can be had of them.
            present = [k for k, (file, _) in SOLVE_FILES.items() if os.path.isfile(os.path.join(folder, file))]
            if not present:
                shutil.rmtree(folder, ignore_errors=True)       # a run that never got going
                continue
            saved = {"id": name, "title": "answers whose record was damaged", "state": "stopped",
                     "step": "Stopped", "files": present, "body": _body_of(folder),
                     "error": "The record of this run was damaged (the computer may have stopped suddenly), "
                              "so only its files are shown."}
        run = {k: saved.get(k) for k in RUN_KEYS}
        run["files"] = [k for k in (run["files"] or []) if k in SOLVE_FILES
                        and os.path.isfile(os.path.join(folder, SOLVE_FILES[k][0]))]
        run["dollars"] = float(run["dollars"] or 0)
        run["created"] = float(run["created"] or os.path.getmtime(folder))
        run["options"] = run["options"] if isinstance(run["options"], dict) else None
        if run["state"] == "working":
            run.update(state="stopped", step="Stopped", detail="",
                       error="The app was closed before this run finished.")
        run["stop"] = threading.Event()
        found.append(run)
    found.sort(key=lambda r: r["created"])
    with _solves_lock:
        for run in found:
            _solves[run["id"]] = run
        gone = _evict()
    for folder in gone:
        shutil.rmtree(folder, ignore_errors=True)


def _read_run(folder, name):
    """The record of a run kept in ``folder``, or None if it cannot be read:
    the last one written whole (run.json, or the copy written to replace it)."""
    for file in (RUN_FILE, RUN_FILE + ".tmp"):
        try:
            with open(os.path.join(folder, file), encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(saved, dict) and saved.get("id") == name:
            return saved
    return None


def _body_of(folder):
    """The body of the LaTeX kept in ``folder`` (see solver.document), or None."""
    try:
        with open(os.path.join(folder, SOLVE_FILES["tex"][0]), encoding="utf-8") as f:
            source = f.read()
    except (OSError, ValueError):
        return None
    head, begin, rest = source.partition("\\begin{document}\n")
    body, end, _ = rest.rpartition("\\end{document}")
    return body if begin and end and body.strip() else None


def _new_run(options, title):
    run = {"id": uuid.uuid4().hex[:12], "created": time.time(), "title": title, "state": "working",
           "step": "Starting", "detail": "", "error": None, "warning": None, "dollars": 0.0, "report": None,
           "body": None, "files": [], "options": options, "retyped": False, "cost_floor": False,
           "stale": False, "answers_note": None, "stop": threading.Event()}
    os.makedirs(_solve_folder(run))             # first: a run that cannot be kept is never listed
    _save_run(run)
    with _solves_lock:
        _solves[run["id"]] = run
        gone = _evict()
    for folder in gone:
        shutil.rmtree(folder, ignore_errors=True)
    return run


def _solve_options(form):
    """The options of a run, from the form the page sent (or the same as JSON)."""
    try:
        size = min(48.0, max(12.0, float(form.get("size", 30))))
    except (TypeError, ValueError):
        abort(400, "Bad writing size.")
    options = _convert_options(form)
    options["page_size"] = options["page_size"] if options["page_size"] in render.SHEETS else "letter"
    return {"size": size, "copy": str(form.get("copy")).lower() in ("1", "true", "on"),
            "profile": str(form.get("profile") or ""), "convert": options}


def _profile_with_writing(name):
    prof = _profile(name)
    if not prof.glyphs:
        abort(400, "This profile has no handwriting yet. Add some in step 2, or choose another profile.")
    return prof


@app.post("/api/solve")
def solve_start():
    options = _solve_options(request.form)
    _profile_with_writing(options["profile"])
    files = [(f.filename or "questions", f.read()) for f in request.files.getlist("questions")]
    if sum(len(d) for _, d in files) > 30 * 2**20:
        abort(400, "The questions are too large: send at most 30 MB at a time.")
    typed = request.form.get("text", "")
    try:
        blocks = solver.question_blocks(files, typed)
    except solver.SolveError as exc:
        abort(400, str(exc))
    title = ", ".join(os.path.basename(name) for name, _ in files) or " ".join(typed.split())
    if not _solving.acquire(timeout=3):          # a run that has just ended lets go of it a moment later
        abort(409, "Claude is already working on questions. Wait for that run to finish, or stop it.")
    run = None
    try:
        run = _new_run(options, title[:80])
        threading.Thread(target=_solve_run, args=(run, blocks), daemon=True).start()
    except BaseException:
        if run is not None:
            run.update(state="failed", step="Stopped", error="The run could not be started.")
            _save_run(run)
        _solving.release()
        raise
    return jsonify(_solve_public(run))


def _find_run(run_id):
    with _solves_lock:
        run = _solves.get(run_id)
    if run is None:
        abort(404, "That run is no longer kept: the app keeps the last ten.")
    return run


@app.get("/api/solve/<run_id>")
def solve_status(run_id):
    return jsonify(_solve_public(_find_run(run_id)))


@app.post("/api/solve/<run_id>/stop")
def solve_stop(run_id):
    run = _find_run(run_id)
    if run["state"] == "working" and not run["stop"].is_set():
        run["stop"].set()
        run.update(step="Stopping", detail="")
    return jsonify(_solve_public(run))


@app.post("/api/solve/<run_id>/typeset")
def solve_typeset(run_id):
    """Typeset a body the user corrected, and write it by hand again (no
    Claude), with the options the page has now."""
    run = _find_run(run_id)
    given = request.get_json(silent=True) or {}
    body = given.get("body")
    if not isinstance(body, str) or not body.strip():
        abort(400, "There is no LaTeX to typeset.")
    if len(body) > 400_000:
        abort(400, "That is too much LaTeX.")
    options = _solve_options(given["options"]) if isinstance(given.get("options"), dict) else run["options"]
    if not options:
        abort(400, "Choose the options again and retry.")
    _profile_with_writing(options["profile"])
    if not _solving.acquire(timeout=3):          # a run that has just ended lets go of it a moment later
        abort(409, "Claude is already working on questions. Wait for that run to finish.")
    begun = False
    try:
        if run["state"] == "working":
            abort(409, "This run is still working.")
        # The PDFs made before are kept until new ones replace them: they can still be
        # downloaded meanwhile, and stay if the new LaTeX cannot be typeset.
        run.update(state="working", step="Typesetting", detail="", error=None, warning=None,
                   options=options, retyped=True, body=solver.clean_body(body), stop=threading.Event(),
                   stale=any(k in run["files"] for k in ("typeset", "handwritten")))
        begun = True
        _save_run(run)
        threading.Thread(target=_solve_run, args=(run, None), daemon=True).start()
    except BaseException:
        if begun:
            run.update(state="failed", step="Stopped", error="Typesetting could not be started.")
            _save_run(run)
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


def _prepare_latex():
    """While Claude works: try out the LaTeX there is, or start downloading one."""
    try:
        engine, _ = _latex.engine()
        if (engine is None and not _latex.describe()["downloading"] and not _latex.broken()
                and not _latex.unsupported):
            _latex.fetch(wait=False)
    except Exception:                                           # noqa: BLE001 - tried again when needed
        app.logger.exception("getting LaTeX ready failed")


def _claude_progress(run, stopped, writing):
    """What the page is told while Claude works (see solver._ask)."""
    before = []                     # what the page said before it was told Anthropic is busy

    def progress(phase, n):
        if stopped():
            return
        if phase == "waiting":
            if not before:
                before.append((run["step"], run["detail"]))
            run.update(step="Anthropic is busy: Claude will be asked again in a moment",
                       detail=f"Try {n} of {solver.TRIES}")
        elif phase == "sending":
            if before:
                step, detail = before.pop()
                run.update(step=step, detail=detail)
        elif writing and phase == "thinking" and not n:
            run.update(step="Claude is working out the answers",
                       detail="This can take a few minutes for hard questions.")
        elif writing and phase == "writing":
            run.update(step="Claude is writing the answers", detail=f"{n:,} characters so far")
    return progress


def _solve_run(run, blocks):
    """A run, in its own thread: Claude's answers (unless ``blocks`` is None:
    the body is already there), typeset, then written by hand."""
    opts = run["options"]
    stopped = run["stop"].is_set
    since = time.monotonic()            # LaTeX is downloaded at most once in a run (see _wait_for_latex)
    client = None
    try:
        if blocks is not None:
            # Only a run with questions asks Claude, and may ask it again to correct the
            # LaTeX: answers the user corrected are typeset as they are, at no cost.
            threading.Thread(target=_prepare_latex, daemon=True).start()
            try:
                client = _claude_client()
            except ImportError:
                raise solver.SolveError("The library for Claude is missing: run the installer again.") from None
            if stopped():
                raise solver.Stopped()
            run.update(step="Claude is reading the questions", detail="")
            body, dollars, note, partly = solver.solve(client, blocks, opts["copy"], opts["size"],
                                                       opts["convert"]["page_size"],
                                                       _claude_progress(run, stopped, True), stopped)
            run["dollars"] += dollars
            run.update(body=body, warning=note, answers_note=note, cost_floor=bool(run.get("cost_floor") or partly))
            _save_run(run)
        _typeset_and_write(run, client, since)
        run.update(state="done", step="Done", detail="")
    except (solver.Stopped, tex.Stopped) as exc:
        dollars = getattr(exc, "dollars", 0.0)
        run["dollars"] += dollars
        if dollars:
            run["cost_floor"] = True                  # a reply cut off: Anthropic never said the whole cost
        if getattr(exc, "body", None):
            run.update(body=exc.body, warning=exc.note)
        elif getattr(exc, "note", None):             # a request all sent: it may be charged for
            run["warning"] = " ".join(filter(None, [run.get("warning"), exc.note]))
        run.update(state="stopped", step="Stopped", detail="", error=None)
    except (solver.SolveError, tex.TexError) as exc:
        _add_cost(run, exc)
        if getattr(exc, "body", None):              # a first answer Claude did not finish: kept to look at
            run.update(body=exc.body)
        run.update(state="failed", step="Stopped", detail="", error=str(exc))
    except Exception as exc:                                    # noqa: BLE001 - told to the user
        _add_cost(run, exc)
        message = _claude_error(exc)
        if message is None:
            app.logger.exception("solving failed")
            message = f"Something went wrong: {exc}"
        run.update(state="failed", step="Stopped", detail="", error=message)
    finally:
        _save_run(run)
        _solving.release()


def _add_cost(run, exc):
    """Count what a request that failed cost all the same (see solver.SolveError)."""
    try:
        dollars = float(getattr(exc, "dollars", 0.0) or 0.0)
    except (TypeError, ValueError):
        dollars = 0.0
    run["dollars"] += dollars
    if dollars and getattr(exc, "floor", False):
        run["cost_floor"] = True                    # a reply broke off: Anthropic never said the whole cost


def _write_solve_file(run, kind, data):
    """Write one of the run's files whole, in place of the one before (which
    can be downloaded until then)."""
    name = SOLVE_FILES[kind][0]
    path = os.path.join(_solve_folder(run), name)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data.encode("utf-8") if isinstance(data, str) else data)
    _retry(lambda: os.replace(tmp, path))
    if kind not in run["files"]:
        run["files"].append(kind)


def _wait_for_latex(run, since):
    """The LaTeX to typeset with: the one on the computer, or one downloaded
    now; once at most in a run (begun at ``since``), so a download that fails
    is not tried again and again (the page's button tries it again)."""
    stopped = run["stop"].is_set
    run.update(step="Getting LaTeX ready", detail="")
    while True:
        engine, _ = _latex.engine(stopped)
        if engine is not None:
            return engine
        if _latex.broken() or _latex.unsupported:   # not downloaded again: it would not run either
            raise tex.TexError(_latex.problem())
        state = _latex.download
        if state is None or state["state"] != "running":
            if state is not None and state.get("began", -1) >= since:      # tried in this run already
                raise tex.TexError(state.get("error") if state["state"] == "failed" and state.get("error")
                                   else _latex.problem())
            state = _latex.fetch(wait=False)        # the first try in this run
        while state["state"] == "running":
            if state.get("step") == "unpack":
                run.update(step="Setting up LaTeX (only the first time)",
                           detail=f"Unpacking: {state['done']:,} of {state['total']:,} files")
            elif state.get("step") == "check":
                run.update(step="Setting up LaTeX (only the first time)", detail="Trying it out")
            else:
                run.update(step="Downloading LaTeX (only the first time)",
                           detail=f"{state['done'] / 2**20:.0f} of {state['total'] / 2**20:.0f} MB")
            if stopped():
                raise solver.Stopped()
            time.sleep(0.5)


def _typeset_and_write(run, client, since):
    opts = run["options"]
    stopped = run["stop"].is_set
    size, sheet = opts["size"], opts["convert"]["page_size"]
    geometry, _ = solver.layout(size, sheet)
    too_wide = 0.8 * geometry["m"] * 72                         # points past the text that run off the sheet
    engine = _wait_for_latex(run, since)
    pdf = errors = wide = None
    best = None             # the try that typeset with the fewest problems: (problems, pdf, errors, wide, body, source)
    previous = None         # the version Claude was last asked to correct: (body, source, errors, wide)
    unfixed = None          # why Claude could not correct the LaTeX
    notes = [run["answers_note"]] if run.get("answers_note") else []        # answers missing, say

    def keep_before():
        """Claude's last correction is not used (it does not typeset, or the
        run was stopped before it was known how it typesets): the version that
        typeset best before it is kept, with its LaTeX shown."""
        nonlocal source
        if previous is None:                        # no correction asked yet: the answers are as they were
            return False
        body, source = (best[4], best[5]) if best is not None else (previous[0], previous[1])
        changed = body != run["body"]
        run["body"] = body
        _write_solve_file(run, "tex", source)
        _save_run(run)
        return changed

    source = None
    try:
        for attempt in range(4):
            if stopped():
                raise solver.Stopped()
            source, first = solver.document(run["body"], size, sheet)
            _write_solve_file(run, "tex", source)
            run.update(step="Typesetting the answers", detail="")
            try:
                pdf, log = tex.run_latex(engine, source, stopped=stopped)
            except tex.TexError as exc:
                if attempt == 0:
                    raise
                # Claude's correction does not typeset at all (LaTeX did not finish with it, say):
                # the best version before it is kept, and its LaTeX shown.
                keep_before()
                pdf = None
                if best is None:                        # the version before it did not typeset either
                    errors, wide = previous[2], previous[3]
                    unfixed = "LaTeX could not typeset its correction: " + str(exc).split(". ")[0].rstrip(".")
                break
            errors, wide = tex.problems(log, first)
            wide = [(n, pt) for n, pt in wide if pt > too_wide]
            if pdf is not None and (best is None or (len(errors), len(wide)) <= best[0]):
                best = ((len(errors), len(wide)), pdf, errors, wide, run["body"], source)
            if (not errors and not wide) or client is None or attempt == 3:
                break
            if stopped():
                raise solver.Stopped()
            what = f"LaTeX stopped at line {errors[0][0]}" if errors and errors[0][0] else \
                "LaTeX reported a problem" if errors else "Some lines are too wide for the page"
            run.update(step=f"{what}: Claude is correcting it", detail=f"Correction {attempt + 1} of 3")
            previous = (run["body"], source, errors, wide)
            try:
                body, dollars = solver.fix(client, run["body"], errors, wide, size, sheet,
                                           _claude_progress(run, stopped, False), stopped)
            except solver.Stopped:
                raise
            except Exception as exc:                    # noqa: BLE001 - the answers as they are, with why
                _add_cost(run, exc)
                unfixed = str(exc) if isinstance(exc, solver.SolveError) else _claude_error(exc)
                if unfixed is None:
                    app.logger.exception("correcting the LaTeX failed")
                    unfixed = f"something went wrong: {exc}"
                unfixed = unfixed.rstrip(".")
                break
            run["dollars"] += dollars
            run["body"] = body
            _save_run(run)
    except (solver.Stopped, tex.Stopped):
        # Stopped while Claude or LaTeX worked on a correction, or between the two: what is kept
        # is what is known to typeset best, not the correction (which may typeset worse, or not at all).
        if keep_before():
            run["warning"] = " ".join(filter(None, [run.get("warning"), (
                "The LaTeX below is the version that typeset best before you stopped; you can typeset it again."
                if best is not None else
                "The LaTeX below is the version from before Claude's last correction, which had not been "
                "typeset when you stopped; you can typeset it again.")]))
        raise
    if best is not None and best[1] is not pdf:
        # Claude's last correction typeset worse than what came before: that is used.
        _, pdf, errors, wide, run["body"], source = best
        _write_solve_file(run, "tex", source)
        _save_run(run)
        notes.append("Claude's last correction made the LaTeX worse, so the version before it is used.")
    if pdf is None:
        where = f" (line {errors[0][0]} of the LaTeX)" if errors and errors[0][0] else ""
        reason = errors[0][1] if errors else "it stopped without saying why"
        also = f" Claude could not correct it ({unfixed})." if unfixed else ""
        raise solver.SolveError(f"LaTeX could not typeset the answers{where}: {reason}.{also} "
                                "You can correct the LaTeX below and typeset it again.")
    if unfixed:
        notes.append(f"Claude could not correct the LaTeX ({unfixed}).")
    if errors:
        notes.append("LaTeX reported problems, so parts of the answers may be missing or wrong: "
                     + errors[0][1] + ". Check the typeset PDF.")
    if wide:
        many = len(wide) > 1
        at = f" (the first is line {wide[0][0]} of the LaTeX)" if wide[0][0] else ""
        notes.append(f"{len(wide)} line{'s' if many else ''} {'are' if many else 'is'} too wide for the page{at}, "
                     "so the end may run off the sheet. Split it in the LaTeX below and typeset it again.")
    run["warning"] = " ".join(notes) or None
    if not run.get("stale"):
        _write_solve_file(run, "typeset", pdf)
    # else the PDFs made before stay until both new ones are made: they are replaced together.
    run.update(step="Writing the answers by hand", detail="")
    prof = Profile(PROFILES, opts["profile"])
    if not prof.exists() or not prof.glyphs:
        raise solver.SolveError("The handwriting profile was deleted or emptied while the answers were "
                                "being made. Choose another and typeset the LaTeX again.")

    def progress(done, total):
        if stopped():
            raise solver.Stopped()
        run.update(detail=f"Page {done} of {total}")
    out, report = render.convert_pdf(pdf, prof, progress=progress, **opts["convert"])
    if run.get("stale"):
        _write_solve_file(run, "typeset", pdf)
    _write_solve_file(run, "handwritten", out)
    run.update(report=report, stale=False)


def _busy(download=True):
    """Whether something is under way that ending the app would lose: a run,
    or (with ``download``) the LaTeX download."""
    with _solves_lock:
        if any(r["state"] == "working" for r in _solves.values()):
            return True
    if not download:
        return False
    state = _latex.download
    return bool(state and state["state"] == "running")


_load_runs()


def _listening(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _this_app(host, port):
    """What /api/meta says if the program answering on host:port is another
    copy of this app, run by this Windows account; otherwise None.  (Copies
    before 1.6 do not say whose they are.)"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{host}:{port}/api/meta", timeout=3) as res:
            info = json.load(res)
        return info if "palette" in info and info.get("account", ACCOUNT) == ACCOUNT else None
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
    linger unseen.  While questions are being answered the program does not
    end: it ends once they are finished.

    Seconds are counted one per turn of the loop instead of being read from a
    clock, so that time the PC spends asleep does not count."""
    idle, told = 0, False
    while True:
        time.sleep(1)
        with _pages_lock:
            opened, ever = _pages["open"], _pages["ever"]
            closed, goodbye = _pages["last_closed"], _pages["goodbye"]
        if opened:
            idle = 0
            continue
        if _busy():
            # Claude's answers (or the LaTeX download) would be lost: they are kept,
            # and shown the next time the app is opened.
            if not told:
                print("The window was closed while answers were being made; "
                      "the app stops once they are finished.", flush=True)
                told = True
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
