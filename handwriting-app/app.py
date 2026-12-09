"""Web app: LaTeX PDF -> PDF in your own handwriting.

Run:  python app.py          then open http://127.0.0.1:5000
      python app.py --open   also opens that page in your browser
      python app.py --app    opens it in a window of its own and stops
                             when that window is closed (desktop shortcut)
"""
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
import urllib.request
import uuid
import webbrowser
from collections import OrderedDict

import cv2
from flask import Flask, Response, abort, jsonify, request, send_from_directory

from hwlib import __version__, extract, render
from hwlib.charset import PALETTE, TEMPLATE_CHARS
from hwlib.profile import NAME_RE, Profile, list_profiles, read_grey
from hwlib.template import build_template_pdf

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("HW_DATA", os.path.join(HERE, "data"))
PROFILES = os.path.join(DATA, "profiles")

# On Windows the registry can map these extensions to types browsers reject.
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/html", ".html")

app = Flask(__name__, static_folder=os.path.join(HERE, "static"), static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 80 * 1024 * 1024

# Free-form samples waiting to be labelled: session id -> list of glyph dicts.
_sessions = OrderedDict()
MAX_SESSIONS = 8

# Pages that currently have the app open (see /api/alive).
_pages = {"open": 0, "ever": False, "last_closed": time.monotonic()}
_pages_lock = threading.Lock()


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
    return {"name": prof.name, "glyphs": len(prof.glyphs), "chars": len(have),
            "missing": [c for c in wanted if c not in have]}


@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(413)
def _error(err):
    return jsonify(error=getattr(err, "description", str(err))), err.code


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
            while True:
                yield ": still here\n\n"
                time.sleep(2)
        finally:
            with _pages_lock:
                _pages["open"] -= 1
                _pages["last_closed"] = time.monotonic()
    return Response(stream(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.get("/api/template.pdf")
def template_pdf():
    return Response(build_template_pdf(), mimetype="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=handwriting-template.pdf"})


@app.get("/api/meta")
def meta():
    return jsonify(palette=list(PALETTE), inks=list(render.INKS),
                   papers=["white", "cream", "lined", "grid"], version=__version__)


@app.get("/api/profiles")
def profiles():
    return jsonify([_summary(p) for p in list_profiles(PROFILES)])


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
    prof = _profile(name)
    if not any(g["id"] == gid for g in prof.glyphs):
        abort(404, "No such glyph.")
    prof.remove(gid)
    return jsonify(_summary(prof))


def _uploaded_images():
    files = request.files.getlist("files")
    if not files:
        abort(400, "No file uploaded.")
    images = []
    for f in files:
        try:
            images += extract.load_images(f.read(), f.filename or "")
        except extract.ExtractError as exc:
            abort(400, str(exc))
        except Exception:
            abort(400, f"Could not read '{f.filename}'.")
    return images


@app.post("/api/profiles/<name>/template")
def upload_template(name):
    prof = _profile(name)
    result = extract.add_template_glyphs(prof, _uploaded_images())
    result["profile"] = _summary(prof)
    return jsonify(result)


@app.post("/api/freeform")
def upload_freeform():
    glyphs = []
    for img in _uploaded_images():
        try:
            found = extract.segment_freeform(img)
        except extract.ExtractError as exc:
            abort(400, str(exc))
        offset = (max(g["line"] for g in glyphs) + 1) if glyphs else 0
        for g in found:
            g["line"] += offset
        glyphs += found
    if len(glyphs) > 3000:
        abort(400, "That sample has too many separate marks; try a cleaner, smaller sample.")
    sid = uuid.uuid4().hex
    _sessions[sid] = glyphs
    while len(_sessions) > MAX_SESSIONS:
        _sessions.popitem(last=False)
    return jsonify(session=sid, glyphs=[
        {"index": i, "line": g["line"], "suggestion": g["suggestion"],
         "w": g["box"][2] - g["box"][0], "h": g["box"][3] - g["box"][1]}
        for i, g in enumerate(glyphs)])


@app.get("/api/freeform/<sid>/<int:index>.png")
def freeform_png(sid, index):
    glyphs = _sessions.get(sid)
    if glyphs is None or not 0 <= index < len(glyphs):
        abort(404, "Sample expired; upload it again.")
    return _png(glyphs[index]["mask"])


@app.post("/api/profiles/<name>/freeform")
def save_freeform(name):
    prof = _profile(name)
    body = request.get_json(silent=True) or {}
    glyphs = _sessions.get(body.get("session"))
    if glyphs is None:
        abort(404, "Sample expired; upload it again.")
    labels = {}
    for key, value in (body.get("labels") or {}).items():
        if isinstance(value, str) and len(value.strip()) == 1 and str(key).isdigit():
            labels[int(key)] = value.strip()
    result = extract.add_freeform_glyphs(prof, glyphs, labels)
    result["profile"] = _summary(prof)
    return jsonify(result)


@app.post("/api/convert")
def convert():
    prof = _profile(request.form.get("profile", ""))
    upload = request.files.get("pdf")
    if upload is None:
        abort(400, "No PDF uploaded.")
    data = upload.read()
    if data[:5] != b"%PDF-":
        abort(400, "That file is not a PDF.")
    try:
        mess = min(2.5, max(0.0, float(request.form.get("messiness", 1))))
        dpi = min(300, max(100, int(request.form.get("dpi", 200))))
    except ValueError:
        abort(400, "Bad option value.")
    try:
        pdf, report = render.convert_pdf(
            data, prof, ink=request.form.get("ink", "blue"),
            paper=request.form.get("paper", "white"), messiness=mess, dpi=dpi)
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


def _listening(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _is_this_app(host, port):
    """True if the program answering on host:port is another copy of this app."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{host}:{port}/api/meta", timeout=3) as res:
            return "palette" in json.load(res)
    except Exception:
        return False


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


def _open_when_ready(host, port, own_window):
    """Show the app as soon as the server answers."""
    for _ in range(150):
        if _listening(host, port):
            _show(f"http://{host}:{port}/", own_window)
            return
        time.sleep(0.2)


def _stop_when_closed(grace=8.0, never_opened=300.0):
    """--app mode: end the program once its window has been closed.

    ``grace`` covers page reloads; ``never_opened`` ends a copy whose window
    failed to appear, so it does not linger unseen."""
    started = time.monotonic()
    while True:
        time.sleep(1)
        with _pages_lock:
            opened, ever, closed = _pages["open"], _pages["ever"], _pages["last_closed"]
        now = time.monotonic()
        if opened == 0 and ((ever and now - closed > grace) or (not ever and now - started > never_opened)):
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
    port = int(os.environ.get("HW_PORT", "5000"))
    local = "127.0.0.1" if host in ("0.0.0.0", "") else host
    own_window = "--app" in sys.argv[1:]
    want_browser = own_window or "--open" in sys.argv[1:]

    # Windows lets two programs listen on one port without complaint, so check first.
    if _listening(local, port):
        if _is_this_app(local, port):
            print(f"The app is already running at http://{local}:{port}/")
            if want_browser:
                _show(f"http://{local}:{port}/", own_window)
            return
        busy = port
        port = next((p for p in range(port + 1, port + 30) if not _listening(local, p)), None)
        if port is None:
            sys.exit(f"Port {busy} and the ports after it are in use. Set HW_PORT to a free port.")
        print(f"Port {busy} is used by another program, so the app is using port {port}.")

    print(f"LaTeX to Handwriting {__version__} is running at http://{local}:{port}/")
    if own_window:
        threading.Thread(target=_stop_when_closed, daemon=True).start()
    else:
        print("Keep this window open while you use it. To stop the app, close this window.")
    if want_browser:
        threading.Thread(target=_open_when_ready, args=(local, port, own_window), daemon=True).start()
    # Requests are not logged: errors still are.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    app.run(host=host, port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
