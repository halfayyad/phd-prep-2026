"""Web app: LaTeX PDF -> PDF in your own handwriting.

Run:  python app.py          then open http://127.0.0.1:5000
      python app.py --open   also opens that page in your browser
"""
import json
import os
import shutil
import socket
import sys
import threading
import time
import uuid
import webbrowser
from collections import OrderedDict

import cv2
from flask import Flask, Response, abort, jsonify, request, send_from_directory

from hwlib import extract, render
from hwlib.charset import PALETTE, TEMPLATE_CHARS
from hwlib.profile import NAME_RE, Profile, list_profiles
from hwlib.template import build_template_pdf

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("HW_DATA", os.path.join(HERE, "data"))
PROFILES = os.path.join(DATA, "profiles")

app = Flask(__name__, static_folder=os.path.join(HERE, "static"), static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 80 * 1024 * 1024

# Free-form samples waiting to be labelled: session id -> list of glyph dicts.
_sessions = OrderedDict()
MAX_SESSIONS = 8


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


@app.get("/api/template.pdf")
def template_pdf():
    return Response(build_template_pdf(), mimetype="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=handwriting-template.pdf"})


@app.get("/api/meta")
def meta():
    return jsonify(palette=list(PALETTE), inks=list(render.INKS),
                   papers=["white", "cream", "lined", "grid"])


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
    prof = _profile(name)
    if not any(g["id"] == gid for g in prof.glyphs):
        abort(404, "No such glyph.")
    return _png(prof.mask(gid))


@app.delete("/api/profiles/<name>/glyphs/<gid>")
def delete_glyph(name, gid):
    prof = _profile(name)
    if not any(g["id"] == gid for g in prof.glyphs):
        abort(404, "No such glyph.")
    prof.remove(gid)
    prof.save()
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
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in stem)[:60]
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": f"attachment; filename={safe}-handwritten.pdf",
        "X-Report": json.dumps(report, ensure_ascii=True),
    })


def _open_when_ready(host, port):
    """Open the app in the default browser as soon as the server answers."""
    target = "127.0.0.1" if host in ("0.0.0.0", "") else host
    for _ in range(100):
        try:
            with socket.create_connection((target, port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.2)
    else:
        return
    webbrowser.open(f"http://{target}:{port}/")


if __name__ == "__main__":
    os.makedirs(PROFILES, exist_ok=True)
    host = os.environ.get("HW_HOST", "127.0.0.1")
    port = int(os.environ.get("HW_PORT", "5000"))
    print(f"LaTeX to Handwriting is running at http://{host}:{port}/")
    print("Keep this window open while you use it; close it (or press Ctrl+C) to stop.")
    if "--open" in sys.argv[1:]:
        threading.Thread(target=_open_when_ready, args=(host, port), daemon=True).start()
    app.run(host=host, port=port, debug=False, threaded=True)
