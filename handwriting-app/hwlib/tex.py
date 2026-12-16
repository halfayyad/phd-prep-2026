"""LaTeX for the answers Claude writes: finding it, fetching it, running it.

The app uses a LaTeX already on the computer (MiKTeX, TeX Live) when it finds
one that works.  Otherwise it downloads TinyTeX, a small TeX Live, once, into
a folder of its own beside the app.
"""
import errno
import glob
import hashlib
import http.client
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
SPACE_MB = 500 if WINDOWS else 400           # free space it needs: the download, and then unpacked beside it
NO_WINDOW = 0x08000000                       # CREATE_NO_WINDOW: no console flashes up on Windows
MAX_OUTPUT = 100 * 2**20                     # bytes of log and PDF: more is a document that never ends
CHECK_SECONDS = 600                          # MiKTeX may first install what CHECK needs, or build a format
BLOCKED = "tinytex-does-not-run.txt"         # in the folder: the TinyTeX there did not run on this computer
NOT_RUNNING = ("The LaTeX the app downloaded does not run on this computer: a security program may be "
               "stopping it. Install MiKTeX (miktex.org), which the app then uses, or press "
               "“Try LaTeX again” under step 4.")
SAVE_FAILED = "The LaTeX download could not be saved on this computer"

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


class Stopped(Exception):
    """The user stopped the run while LaTeX was working."""


def folder(app_dir):
    """Where the app keeps the TinyTeX it downloads: beside the app, unless that
    path has spaces or letters outside ASCII (a Windows user name can), which
    TeX Live on Windows does not cope with; then in ProgramData, as TinyTeX's
    own installer does, in a folder of this Windows account's own: what one
    account unpacks there, the others may not be allowed to read or replace.
    (tools/windows_install.py removes it: keep the two in step.)"""
    beside = os.path.join(app_dir, "tex")
    if WINDOWS and not _plain(beside):
        base = os.environ.get("ProgramData")
        if base and _plain(base):
            return os.path.join(base, "HandwritingApp", "tex-" + account_key())
    return beside


def account_key():
    """A short ASCII name for the account the app runs as: from its home folder."""
    home = os.path.normcase(os.path.abspath(os.path.expanduser("~")))
    return hashlib.sha1(home.encode("utf-8", "surrogatepass")).hexdigest()[:10]


def _plain(path):
    return re.fullmatch(r"[!-~]+", path) is not None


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


def _environment():
    """The environment LaTeX runs in: it may not run other programs, or read or
    write files outside its own trees and the folder it works in."""
    env = dict(os.environ, openin_any="p", openout_any="p", shell_escape="f")       # TeX Live
    # MiKTeX: each setting is looked up for the program's own names first, then for all.
    for app in ("PDFLATEX", "PDFTEX", "LATEX", "TEX", "ETEX", "MIKTEX", ""):
        for value in ("ALLOWUNSAFEINPUTFILES", "ALLOWUNSAFEOUTPUTFILES"):
            env["_".join(filter(None, ("MIKTEX", app, "CORE", value)))] = "false"
    env["MIKTEX_ALLOWUNSAFEINPUTFILES"] = env["MIKTEX_ALLOWUNSAFEOUTPUTFILES"] = "false"
    return env


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _end(proc):
    """Stop a LaTeX run, and on Windows whatever it started (MiKTeX's programs
    start the engine as a program of its own)."""
    if proc.poll() is not None:
        return
    if WINDOWS:
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
                           creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
        proc.wait(20)
    except (OSError, subprocess.SubprocessError):
        pass


def run_latex(engine, source, timeout=180, stopped=None):
    """Typeset ``source``: (PDF bytes or None, log text).

    LaTeX works in a new, empty folder of its own, so there is nothing beside
    the document for it to read.  Raises Stopped when ``stopped()`` turns
    true, and TexError when LaTeX cannot be started or does not finish."""
    folder = tempfile.mkdtemp(prefix="hw-tex-")
    try:
        with open(os.path.join(folder, "answers.tex"), "w", encoding="utf-8") as f:
            f.write(source)
        cmd = [engine, "-interaction=nonstopmode", "-no-shell-escape", "-file-line-error"]
        if "miktex" in engine.lower():
            cmd.append("--enable-installer")    # a package it lacks is fetched, not asked about in a window
        cmd.append("answers.tex")
        log_path, pdf_path = os.path.join(folder, "answers.log"), os.path.join(folder, "answers.pdf")
        said_path = os.path.join(folder, "terminal.txt")      # what it says before it has a log, if it fails
        try:
            with open(said_path, "wb") as said:
                proc = subprocess.Popen(cmd, cwd=folder, env=_environment(), stdin=subprocess.DEVNULL,
                                        stdout=said, stderr=subprocess.STDOUT,
                                        creationflags=NO_WINDOW if WINDOWS else 0)
        except OSError as exc:
            raise TexError(f"LaTeX could not be started ({exc}).") from None
        try:
            waited = 0.0
            while True:
                try:
                    proc.wait(0.25)
                    break
                except subprocess.TimeoutExpired:
                    waited += 0.25
                if stopped is not None and stopped():
                    raise Stopped()
                if waited > timeout:
                    raise TexError(f"LaTeX did not finish within {timeout // 60} minutes, so it was stopped. "
                                   "The LaTeX may go round in a loop: check it, or try again.")
                if _size(log_path) + _size(pdf_path) + _size(said_path) > MAX_OUTPUT:
                    raise TexError("LaTeX kept writing without end, so it was stopped. "
                                   "The LaTeX may go round in a loop: check it.")
        finally:
            _end(proc)
        log = ""
        for path in (log_path, said_path):
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    log = f.read() if path == log_path else f.read()[-20000:]
                break
            except OSError:
                pass
        if _size(pdf_path) > 0:
            with open(pdf_path, "rb") as f:
                return f.read(), log
        return None, log
    finally:
        shutil.rmtree(folder, ignore_errors=True)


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
        self._check_lock = threading.Lock()   # one LaTeX tried out at a time
        self._checked = {}                    # engine path -> works
        self.download = None                  # {"state", "done", "total", "error"} while/after fetching

    def check(self, engine, stopped=None):
        """Whether ``engine`` typesets the packages the answers use.  Raises
        Stopped (and is asked again next time) when ``stopped()`` turns true."""
        if engine in self._checked:
            return self._checked[engine]
        while not self._check_lock.acquire(timeout=0.25):       # another run is trying it out
            if stopped is not None and stopped():
                raise Stopped()
        try:
            if engine not in self._checked:
                try:
                    pdf, _ = run_latex(engine, CHECK, timeout=CHECK_SECONDS, stopped=stopped)
                except TexError:
                    pdf = None
                self._checked[engine] = pdf is not None
            return self._checked[engine]
        finally:
            self._check_lock.release()

    def blocked(self):
        """Whether the TinyTeX the app downloaded was found not to run on this
        computer.  It is then neither tried again nor downloaded again by
        itself (every run would fetch it anew), only when the user asks."""
        return os.path.isfile(os.path.join(self.folder, BLOCKED))

    def engine(self, stopped=None):
        """(pdflatex path, "own" or "system"), or (None, None) when there is none."""
        own = own_engine(self.folder)
        if own and not self.blocked() and self.check(own, stopped):
            return own, "own"
        for path in system_engines():
            if self.check(path, stopped):
                return path, "system"
        return None, None

    def describe(self):
        """For the page: whether there is a LaTeX, and which.  Only looks: a
        LaTeX found is tried out when it is first needed."""
        blocked = self.blocked()
        path, kind = own_engine(self.folder), "own"
        if not path or blocked or self._checked.get(path) is False:
            found = [p for p in system_engines() if self._checked.get(p) is not False]
            path, kind = (found[0], "system") if found else (None, None)
        info = {"ready": bool(path) and self._checked.get(path) is not False, "kind": kind,
                "blocked": blocked and not path, "download_mb": DOWNLOAD_MB,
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
                _remove(os.path.join(self.folder, BLOCKED))      # asked for: a TinyTeX that did not run is tried again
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
            engine = own_engine(self.folder)
            if engine is None:
                self._get_tinytex(state)
                engine = own_engine(self.folder)
            # Tried out before it is used. A TinyTeX that does not run is kept (a new download
            # would not run either), and is tried again only when the user asks.
            state.update(step="check", done=0, total=1)
            self._checked.pop(engine, None)
            if not self.check(engine):
                try:
                    with open(os.path.join(self.folder, BLOCKED), "w", encoding="utf-8") as f:
                        f.write(engine + "\n")
                except OSError:
                    pass
                raise TexError(NOT_RUNNING)
            state["state"] = "done"
        except TexError as exc:
            state.update(state="failed", error=str(exc))
        except Exception as exc:                                         # noqa: BLE001 - told to the user
            state.update(state="failed", error=f"LaTeX could not be set up: {exc}")

    def _get_tinytex(self, state):
        """Download TinyTeX (or use the archive kept from before) and unpack it into the folder."""
        for old in glob.glob(os.path.join(self.folder, "unpack-*")):     # left by a run that was cut off
            shutil.rmtree(old, ignore_errors=True)
        archive = self._get_archive(state)
        state.update(step="unpack", done=0, total=1)
        work = tempfile.mkdtemp(prefix="unpack-", dir=self.folder)
        try:
            try:
                top = _unpack(archive, work, state)
            except OSError as exc:          # the archive is kept: no new download after freeing space
                raise _disk_error(exc, "LaTeX could not be unpacked") from None
            except Exception as exc:        # a damaged archive: downloaded again next time
                _remove(archive)
                if isinstance(exc, TexError):
                    raise
                raise TexError("The LaTeX download is damaged. Try again.") from None
            try:
                _move_into_place(os.path.join(work, top), os.path.join(self.folder, top))
            except OSError as exc:
                raise _disk_error(exc, "LaTeX could not be put in place") from None
        finally:
            shutil.rmtree(work, ignore_errors=True)
        _remove(archive)
        if own_engine(self.folder) is None:
            raise TexError("The LaTeX download holds no LaTeX for this computer.")

    def _get_archive(self, state):
        """The TinyTeX archive: one downloaded whole before, or a new download."""
        ext = "zip" if WINDOWS else "tgz" if sys.platform == "darwin" else "tar.gz"
        for version in TINYTEX:
            kept = os.path.join(self.folder, f"TinyTeX-1-{version}.{ext}")
            if os.path.isfile(kept) and _size(kept) >= 10 * 2**20:
                state.update(done=_size(kept), total=_size(kept))
                return kept
        try:
            free = shutil.disk_usage(self.folder).free
        except OSError:
            free = None
        if free is not None and free < SPACE_MB * 2**20:
            raise TexError(f"There is not enough free space on the disk for LaTeX: it needs about {SPACE_MB} MB, "
                           f"and {free / 2**20:.0f} MB are free. Free some space and try again.")
        part = os.path.join(self.folder, "tinytex.download")
        last = None
        try:
            for version in TINYTEX:
                try:
                    with urllib.request.urlopen(TINYTEX_URL.format(version, ext), timeout=60) as res:
                        length = int(res.headers.get("Content-Length") or 0)
                        state["total"] = length or state["total"]
                        state["done"] = 0
                        _save(res, part, state)
                    if state["done"] < 10 * 2**20 or (length and state["done"] != length):
                        raise TexError("The LaTeX download was cut short. Try again.")
                except urllib.error.HTTPError as exc:
                    last = exc
                    if exc.code != 404:
                        break
                    continue                                 # not there: an older build
                except http.client.HTTPException:            # the connection ended before the end of the file
                    raise TexError("The LaTeX download was cut short. Try again.") from None
                except OSError as exc:                       # reading: writing to the disk raises TexError
                    raise TexError("LaTeX could not be downloaded: check the internet connection "
                                   f"and try again ({getattr(exc, 'reason', exc)}).") from None
                kept = os.path.join(self.folder, f"TinyTeX-1-{version}.{ext}")
                try:
                    _replace(part, kept)
                except OSError as exc:
                    raise _disk_error(exc, SAVE_FAILED) from None
                return kept
            raise TexError(f"LaTeX could not be downloaded ({last}).")
        finally:
            _remove(part)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _disk_full(exc):
    return isinstance(exc, OSError) and exc.errno == errno.ENOSPC


def _disk_error(exc, what):
    if _disk_full(exc):
        return TexError(f"There is not enough free space on the disk for LaTeX: it needs about {SPACE_MB} MB. "
                        "Free some space and try again.")
    return TexError(f"{what} ({exc}). Try again.")


def _save(res, part, state):
    """Write the download ``res`` into the file ``part``.  What goes wrong in
    writing is this computer's (TexError); in reading, the connection's
    (OSError, passed on)."""
    try:
        out = open(part, "wb")
    except OSError as exc:
        raise _disk_error(exc, SAVE_FAILED) from None
    try:
        while True:
            chunk = res.read(1 << 20)
            if not chunk:
                break
            try:
                out.write(chunk)
            except OSError as exc:
                raise _disk_error(exc, SAVE_FAILED) from None
            state["done"] += len(chunk)
    finally:
        try:
            out.close()
        except OSError as exc:
            raise _disk_error(exc, SAVE_FAILED) from None


def _replace(source, dest, seconds=30):
    """os.replace, tried again for a while if Windows refuses it: a virus
    scanner holds a file it has just seen written."""
    for waited in range(seconds * 4 + 1):
        try:
            os.replace(source, dest)
            return
        except PermissionError:
            if waited == seconds * 4:
                raise
            time.sleep(0.25)


def _move_into_place(source, dest, seconds=30):
    """Move the unpacked TinyTeX to where it is used.  On Windows a virus
    scanner can hold new files for a while, so a refused move is tried again."""
    for waited in range(seconds + 1):
        try:
            if os.path.exists(dest):
                shutil.rmtree(dest)
            os.replace(source, dest)
            return
        except OSError as exc:
            if _disk_full(exc) or waited == seconds:
                raise
            time.sleep(1)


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
