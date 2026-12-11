"""LaTeX for the answers Claude writes: finding it, fetching it, running it.

The app uses a LaTeX already on the computer (MiKTeX, TeX Live) when it finds
one that works.  Otherwise it downloads TinyTeX, a small TeX Live, once, into
a folder of its own beside the app.
"""
import glob
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile

# TinyTeX-1 builds known to hold everything the answers use, newest first.
TINYTEX = ("v2026.03", "v2026.02", "v2026.01")
TINYTEX_URL = "https://github.com/rstudio/tinytex-releases/releases/download/{0}/TinyTeX-1-{0}.{1}"
WINDOWS = os.name == "nt"
DOWNLOAD_MB = 122 if WINDOWS else 92 if sys.platform == "darwin" else 71
NO_WINDOW = 0x08000000                       # CREATE_NO_WINDOW: no console flashes up on Windows

# What a document needs to be typeset: checked once for each LaTeX found.
PACKAGES = ("amsmath", "amssymb", "amsthm", "bm", "geometry")
CHECK = r"""\documentclass[11pt]{article}
\usepackage[paperwidth=3in,paperheight=4in,margin=0.3in]{geometry}
\usepackage{amsmath,amssymb,amsthm,bm}
\begin{document}
$\mathbb{R}\ \bm{x}$ \[ \int_0^1 x\,dx = \tfrac12 \]
\end{document}
"""


class TexError(Exception):
    """Something the user can read: why LaTeX could not be had or run."""


def _exe(name):
    return name + ".exe" if WINDOWS else name


def own_engine(folder):
    """pdflatex of the TinyTeX the app downloaded into ``folder``, or None."""
    for top in ("TinyTeX", ".TinyTeX"):
        for path in sorted(glob.glob(os.path.join(folder, top, "bin", "*", _exe("pdflatex")))):
            if os.path.isfile(path):
                return path
    return None


def system_engines():
    """pdflatex programs of other LaTeX installations, the likeliest first."""
    found = []
    on_path = shutil.which("pdflatex")
    if on_path:
        found.append(on_path)
    if WINDOWS:
        env = os.environ.get
        patterns = []
        for base in (env("LOCALAPPDATA"), env("ProgramFiles"), env("ProgramFiles(x86)")):
            if base:
                patterns += [os.path.join(base, "Programs", "MiKTeX", "miktex", "bin", "*", "pdflatex.exe"),
                             os.path.join(base, "MiKTeX*", "miktex", "bin", "*", "pdflatex.exe")]
        if env("APPDATA"):
            patterns.append(os.path.join(env("APPDATA"), "TinyTeX", "bin", "*", "pdflatex.exe"))
        patterns.append(os.path.join(env("SystemDrive") or "C:", os.sep, "texlive", "*", "bin", "*", "pdflatex.exe"))
        for pattern in patterns:
            found += sorted(glob.glob(pattern), reverse=True)      # the newest TeX Live year first
    seen, out = set(), []
    for path in found:
        key = os.path.normcase(os.path.realpath(path))
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out


def run_latex(engine, source, folder, timeout=180):
    """Typeset ``source`` in ``folder``: (PDF bytes or None, log text)."""
    for old in ("answers.pdf", "answers.log", "answers.aux"):
        try:
            os.remove(os.path.join(folder, old))
        except OSError:
            pass
    with open(os.path.join(folder, "answers.tex"), "w", encoding="utf-8") as f:
        f.write(source)
    # TeX Live reads these: no shell commands, and no files read or written
    # outside its own trees and this folder.  (MiKTeX has them off already.)
    env = dict(os.environ, openin_any="p", openout_any="p", shell_escape="f")
    cmd = [engine, "-interaction=nonstopmode", "-no-shell-escape", "-file-line-error", "answers.tex"]
    try:
        run = subprocess.run(cmd, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
                             creationflags=NO_WINDOW if WINDOWS else 0)
    except subprocess.TimeoutExpired:
        return None, "! LaTeX did not finish within %d seconds." % timeout
    except OSError as exc:
        raise TexError(f"LaTeX could not be started ({exc}).") from None
    try:
        with open(os.path.join(folder, "answers.log"), encoding="utf-8", errors="replace") as f:
            log = f.read()
    except OSError:
        log = run.stdout.decode("utf-8", "replace")
    pdf = os.path.join(folder, "answers.pdf")
    if os.path.isfile(pdf) and os.path.getsize(pdf) > 0:
        with open(pdf, "rb") as f:
            return f.read(), log
    return None, log


def problems(log, first_line=1, limit=5):
    """What went wrong, from a LaTeX log: ([(line in the body or None, message)],
    [(line in the body or None, points too wide)]).  ``first_line`` is the line
    of the source on which the body starts."""
    def body_line(n):
        n = int(n) - first_line + 1
        return n if n >= 1 else None
    errors, wide = [], []
    lines = log.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(?:(\S+?):(\d+): |! )(.*)", line)
        if m and len(errors) < limit:
            text = m.group(3).strip()
            context = " ".join(x.strip() for x in lines[i + 1:i + 3] if x.strip())
            at = re.search(r"\bl\.(\d+)", context)
            ours = m.group(1) is None or m.group(1).endswith("answers.tex")
            n = (m.group(2) if m.group(1) and ours else None) or (at.group(1) if at and ours else None)
            if text and not any(text == e[1] for e in errors):
                errors.append((body_line(n) if n else None, (text + " " + context).strip()[:300]))
        m = re.match(r"^Overfull \\hbox \(([\d.]+)pt too wide\) .*?lines? (\d+)", line)
        if m:
            wide.append((body_line(m.group(2)), float(m.group(1))))
    return errors, wide


class Latex:
    """The LaTeX the app uses, and getting TinyTeX when there is none."""

    def __init__(self, folder):
        self.folder = folder                  # where TinyTeX goes
        self._lock = threading.Lock()
        self._checked = {}                    # engine path -> works
        self.download = None                  # {"state", "done", "total", "error"} while/after fetching

    def check(self, engine):
        """Whether ``engine`` typesets the packages the answers use."""
        if engine not in self._checked:
            with tempfile.TemporaryDirectory(prefix="hw-check-") as tmp:
                try:
                    pdf, _ = run_latex(engine, CHECK, tmp, timeout=120)
                except TexError:
                    pdf = None
            self._checked[engine] = pdf is not None
        return self._checked[engine]

    def engine(self):
        """(pdflatex path, "own" or "system"), or (None, None) when there is none."""
        own = own_engine(self.folder)
        if own and self.check(own):
            return own, "own"
        for path in system_engines():
            if self.check(path):
                return path, "system"
        return None, None

    def describe(self):
        """For the page: whether there is a LaTeX, and which.  Only looks: a
        LaTeX found is tried out when it is first needed."""
        path, kind = own_engine(self.folder), "own"
        if not path:
            found = [p for p in system_engines() if self._checked.get(p) is not False]
            path, kind = (found[0], "system") if found else (None, None)
        info = {"ready": bool(path) and self._checked.get(path) is not False, "kind": kind,
                "download_mb": DOWNLOAD_MB,
                "downloading": bool(self.download and self.download["state"] == "running")}
        if path:
            info["name"] = "the app's own TinyTeX" if kind == "own" else (
                "MiKTeX" if "miktex" in path.lower() else "TeX Live" if "texlive" in path.lower()
                else "TinyTeX" if "tinytex" in path.lower() else "LaTeX")
        if self.download:
            info["download"] = dict(self.download)
        return info

    def fetch(self, wait=True):
        """Download and unpack TinyTeX, unless a download is under way: then,
        with ``wait``, wait for it.  Raises TexError when it fails."""
        with self._lock:
            mine = not (self.download and self.download["state"] == "running")
            if mine:
                self.download = {"state": "running", "done": 0, "total": DOWNLOAD_MB * 2**20,
                                 "step": "download"}
                state = self.download
                worker = threading.Thread(target=self._fetch, args=(state,), daemon=True)
                worker.start()
            state = self.download
        if wait:
            while state["state"] == "running":
                time.sleep(0.5)
            if state["state"] != "done":
                raise TexError(state.get("error") or "LaTeX could not be downloaded.")
        return state

    def _fetch(self, state):
        try:
            os.makedirs(self.folder, exist_ok=True)
            archive = self._get_archive(state)
            state.update(step="unpack", done=0, total=1)
            work = tempfile.mkdtemp(prefix="unpack-", dir=self.folder)
            try:
                top = _unpack(archive, work, state)
                dest = os.path.join(self.folder, top)
                if os.path.exists(dest):
                    shutil.rmtree(dest, ignore_errors=True)
                os.replace(os.path.join(work, top), dest)
            finally:
                shutil.rmtree(work, ignore_errors=True)
                try:
                    os.remove(archive)
                except OSError:
                    pass
            engine = own_engine(self.folder)
            self._checked.pop(engine, None)
            if not engine or not self.check(engine):
                raise TexError("LaTeX was downloaded but does not run on this computer.")
            state["state"] = "done"
        except TexError as exc:
            state.update(state="failed", error=str(exc))
        except Exception as exc:                                         # noqa: BLE001 - told to the user
            state.update(state="failed", error=f"LaTeX could not be set up: {exc}")

    def _get_archive(self, state):
        ext = "zip" if WINDOWS else "tgz" if sys.platform == "darwin" else "tar.gz"
        part = os.path.join(self.folder, "tinytex.download")
        last = None
        for version in TINYTEX:
            try:
                with urllib.request.urlopen(TINYTEX_URL.format(version, ext), timeout=60) as res, \
                        open(part, "wb") as out:
                    state["total"] = int(res.headers.get("Content-Length") or state["total"])
                    state["done"] = 0
                    while True:
                        chunk = res.read(1 << 20)
                        if not chunk:
                            break
                        out.write(chunk)
                        state["done"] += len(chunk)
                if state["done"] < 10 * 2**20:
                    raise TexError("The LaTeX download was cut short. Try again.")
                return part
            except urllib.error.HTTPError as exc:
                last = exc
                if exc.code != 404:
                    break
            except (urllib.error.URLError, OSError) as exc:
                raise TexError("LaTeX could not be downloaded: check the internet connection "
                               f"and try again ({getattr(exc, 'reason', exc)}).") from None
        raise TexError(f"LaTeX could not be downloaded ({last}).")


def _unpack(archive, dest, state):
    """Unpack the TinyTeX archive into ``dest``; return its top folder's name."""
    root = os.path.realpath(dest)

    def inside(name):
        target = os.path.realpath(os.path.join(dest, name))
        if target != root and not target.startswith(root + os.sep):
            raise TexError("The LaTeX download is damaged. Try again.")

    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            members = z.infolist()
            state["total"] = len(members)
            for i, info in enumerate(members):
                inside(info.filename)
                z.extract(info, dest)
                state["done"] = i + 1
    else:
        with tarfile.open(archive, "r:*") as t:
            members = t.getmembers()
            state["total"] = len(members)
            for i, info in enumerate(members):
                inside(info.name)
                if hasattr(tarfile, "data_filter"):
                    t.extract(info, dest, filter="data")
                else:                                                    # Python before 3.11.4
                    if info.issym() or info.islnk():
                        inside(os.path.join(os.path.dirname(info.name), info.linkname))
                    t.extract(info, dest)
                state["done"] = i + 1
    tops = [n for n in os.listdir(dest) if n in ("TinyTeX", ".TinyTeX")]
    if not tops:
        raise TexError("The LaTeX download did not hold TinyTeX.")
    return tops[0]
