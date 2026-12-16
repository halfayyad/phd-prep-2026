"""LaTeX for the answers Claude writes: finding it, fetching it, running it.

The app uses a LaTeX already on the computer (MiKTeX, TeX Live) when it finds
one that works.  Otherwise it downloads TinyTeX, a small TeX Live, once, into
a folder of its own beside the app.
"""
import errno
import functools
import glob
import hashlib
import hmac
import http.client
import json
import os
import platform
import re
import secrets
import shutil
import stat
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
TINYTEX_FAILS = ("The LaTeX the app downloaded does not run on this computer{}: a security program may be "
                 "stopping it, or may have removed some of its files.")
TRY_AGAIN = (" Install MiKTeX (miktex.org), which the app then uses, or press “Try LaTeX again” under step 4 "
             "once the security program allows it.")
NOT_RUNNING = TINYTEX_FAILS.format("") + TRY_AGAIN
PRIVATE = "HandwritingApp-"                  # + 16 random hex digits: a folder of this account's own in ProgramData
RECORD = "HandwritingApp-tex.json"           # in this account's AppData: which folder that is, and its token
TOKEN = "made-by.txt"                        # in that folder: the token, which only this account knows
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


class Blocked(TexError):
    """The app's own TinyTeX does not run on this computer (see Latex.blocked)."""


class Stopped(Exception):
    """The user stopped the run while LaTeX was working."""


def folder(app_dir):
    """Where the app keeps the TinyTeX it downloads: beside the app; or None
    when that path has spaces or letters outside ASCII (a Windows user name
    can), which TeX Live on Windows does not cope with.  TinyTeX then goes
    into a folder of this account's own in ProgramData, as TinyTeX's own
    installer uses ProgramData (see Latex)."""
    beside = os.path.join(app_dir, "tex")
    if WINDOWS and not _plain(beside) and private_base():
        return None
    return beside


def private_base():
    """ProgramData, on Windows, if its path suits TeX.  Every account may make
    folders there, and by default write in those that others made, so the app
    makes one under a name drawn at random, that only this account (and SYSTEM
    and the administrators) may see or change (_make_private_folder), and notes
    its name, with a token written in it, in this account's AppData (see
    account_record)."""
    base = os.environ.get("ProgramData")
    return base if WINDOWS and base and _plain(base) else None


def account_record():
    """The file in which this account notes its folder in ProgramData (see
    recorded_folder), or None.  It is in the account's own AppData, which other
    accounts cannot change; and it is one for all the copies of the app the
    account runs (the installed one, one started from the extracted ZIP), so
    that LaTeX is downloaded once, and the uninstaller finds it even when the
    app's own folder is gone."""
    base = os.environ.get("LOCALAPPDATA")
    return os.path.join(base, RECORD) if base else None


def recorded_folder(record):
    """The folder in ProgramData that the file ``record`` names, if it is still
    the one this account made: a folder (not a link) that holds the token the
    record holds.  None otherwise.  Another account cannot know the token, nor
    change what is in the folder; it could only make a folder of that name
    once this account's is gone, and then the token would not be in it."""
    return _recorded(record)[0]


def _recorded(record):
    """(folder, token): see recorded_folder; (None, None) when there is none."""
    try:
        with open(record, encoding="utf-8") as f:
            info = json.load(f)
        name, token = info["folder"], info["token"]
    except (OSError, ValueError, KeyError, TypeError):
        return None, None
    base = private_base()
    if not (base and isinstance(name, str) and re.fullmatch(PRIVATE + "[0-9a-f]{16}", name)
            and isinstance(token, str) and re.fullmatch("[0-9a-f]{32}", token)):
        return None, None
    path = os.path.join(base, name)
    return (path, token) if _holds(path, token) else (None, None)


def _holds(path, token):
    """Whether ``path`` is a folder (not a link elsewhere) that holds ``token``."""
    if not token:
        return False
    try:
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            return False                                # FILE_ATTRIBUTE_REPARSE_POINT: a link elsewhere
        with open(os.path.join(path, TOKEN), encoding="ascii") as f:
            found = f.read().strip()
    except (OSError, ValueError):
        return False
    return hmac.compare_digest(found, token)


def refresh_path():
    """Add to this program's PATH what Windows' PATH has gained since the
    program started (Windows does not tell programs that are running): a LaTeX
    installed meanwhile, such as TeX Live, whose installer puts its programs on
    the PATH, is then found without starting the app again."""
    if not WINDOWS:
        return
    try:
        import winreg
    except ImportError:
        return
    have = os.environ.get("PATH", "")

    def key(part):
        return os.path.normcase(part.strip().rstrip("\\/"))
    known = {key(p) for p in have.split(os.pathsep) if p.strip()}
    new = []
    for root, where in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                        (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(root, where) as k:
                value, kind = winreg.QueryValueEx(k, "Path")
            if kind == winreg.REG_EXPAND_SZ:
                value = winreg.ExpandEnvironmentStrings(value)
        except (OSError, TypeError, ValueError):
            continue
        if not isinstance(value, str):
            continue
        for part in value.split(os.pathsep):
            if part.strip() and key(part) not in known:
                known.add(key(part))
                new.append(part.strip())
    if new:
        os.environ["PATH"] = os.pathsep.join([have] + new) if have else os.pathsep.join(new)


def account_key():
    """A short ASCII name for the account the app runs as: from its home folder."""
    home = os.path.normcase(os.path.abspath(os.path.expanduser("~")))
    return hashlib.sha1(home.encode("utf-8", "surrogatepass")).hexdigest()[:10]


@functools.lru_cache(maxsize=None)
def unsupported():
    """Why the TinyTeX the app downloads cannot run on this computer, or None.
    It is made for 64-bit Intel and AMD processors; Windows 11 on ARM runs such
    programs too, Windows 10 on ARM does not."""
    machine = platform.machine().lower()
    if WINDOWS:
        if machine in ("x86", "i386", "i686"):
            return ("The LaTeX the app downloads (TinyTeX) needs 64-bit Windows, and this computer has 32-bit "
                    "Windows. If a LaTeX that runs on it is installed, the app uses that.")
        if machine == "arm64":
            try:
                build = sys.getwindowsversion().platform_version[2]
            except (AttributeError, IndexError):
                build = sys.getwindowsversion().build
            if build < 22000:
                return ("The LaTeX the app downloads (TinyTeX) does not run on Windows 10 on an ARM processor "
                        "(it does on Windows 11). If a LaTeX that runs on this computer is installed, the app "
                        "uses that.")
    elif sys.platform.startswith("linux") and machine not in ("x86_64", "amd64"):
        return ("The LaTeX the app downloads (TinyTeX) runs only on 64-bit Intel and AMD processors. "
                "Install TeX Live, which the app then uses.")
    return None


def _user_sid(advapi, kernel):
    """This account's SID as text (S-1-5-21-...): from the program's token."""
    import ctypes
    from ctypes import wintypes
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                           ctypes.POINTER(wintypes.DWORD)]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):   # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))                   # TokenUser
        buffer = ctypes.create_string_buffer(max(size.value, ctypes.sizeof(ctypes.c_void_p)))
        if not advapi.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = ctypes.c_void_p.from_buffer(buffer).value                 # TOKEN_USER begins with it
        text = ctypes.c_void_p()
        if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            value = ctypes.wstring_at(text.value)
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)
    if not re.fullmatch(r"S-1-\d+(-\d+)+", value):
        raise OSError(f"unexpected account SID {value!r}")
    return value


def _make_private_folder(path):
    """Make the folder ``path`` so that only this account, SYSTEM and the
    administrators may see or change what is in it, whatever the folder it is
    in lets others do; and so that this account may, whether the app runs as
    administrator or not (an administrator's elevated programs make what the
    Administrators group owns).  Raises FileExistsError if it exists."""
    if not WINDOWS:
        os.mkdir(path, 0o700)
        return
    import ctypes
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                    ("bInheritHandle", wintypes.BOOL)]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    # A protected list (P: nothing taken from ProgramData's), each entry passed on to what is
    # made inside (OICI), all access (FA): SYSTEM, the Administrators group, this account.
    sddl = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;%s)" % _user_sid(advapi, kernel)
    to_descriptor = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    to_descriptor.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
                              ctypes.POINTER(wintypes.ULONG)]
    to_descriptor.restype = wintypes.BOOL
    create = kernel.CreateDirectoryW
    create.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(SecurityAttributes)]
    create.restype = wintypes.BOOL
    descriptor = ctypes.c_void_p()
    if not to_descriptor(sddl, 1, ctypes.byref(descriptor), None):                       # SDDL_REVISION_1
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor.value, False)
        if not create(path, ctypes.byref(attributes)):
            error = ctypes.get_last_error()
            if error == 183:                                                         # ERROR_ALREADY_EXISTS
                raise FileExistsError(errno.EEXIST, "The folder exists already", path)
            raise ctypes.WinError(error)
    finally:
        kernel.LocalFree(descriptor)


def _write_record(record, name, token):
    """Keep the name of the folder in ProgramData, and its token (see recorded_folder)."""
    os.makedirs(os.path.dirname(record) or ".", exist_ok=True)
    tmp = record + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"folder": name, "token": token}, f)
        f.flush()
        os.fsync(f.fileno())
    _replace(tmp, record)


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
        # Not C:\texlive: any account may make that folder, and put a program of its own in it.
        # TeX Live's installer puts its programs on the PATH, where they are found above.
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


class CannotHave(TexError):
    """The app cannot get TinyTeX on this computer (it would not run here, or it
    has nowhere to put it): only a LaTeX installed otherwise can be used."""


class Latex:
    """The LaTeX the app uses, and getting TinyTeX when there is none."""

    def __init__(self, folder, record=None):
        """``folder``: where TinyTeX goes; None for a folder of this account's
        own in ProgramData (see private_base), which the file ``record`` names."""
        self.record = record
        self.private = folder is None
        self._trust = not self.private        # what is in the folder was put there by this account
        self._token = None                    # private: the token in the folder (see recorded_folder)
        self._folder_lock = threading.RLock()
        if self.private:
            found, self._token = _recorded(record) if record else (None, None)
            self._trust = found is not None
            folder = found or self._new_name()
        self.folder = folder                  # where TinyTeX goes
        self._lock = threading.Lock()
        self._check_lock = threading.Lock()   # one LaTeX tried out at a time
        self._checked = {}                    # engine path -> works
        self._why = {}                        # engine path -> why it did not
        self.download = None                  # {"state", "done", "total", "error", "began", "kind"}

    @property
    def unsupported(self):
        return unsupported()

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
                    pdf, log = run_latex(engine, CHECK, timeout=CHECK_SECONDS, stopped=stopped)
                    why = None if pdf else ((problems(log)[0] or [(None, "it made no PDF")])[0][1])
                except TexError as exc:
                    pdf, why = None, str(exc).rstrip(".")
                self._why[engine] = why[:200] if why else None
                self._checked[engine] = pdf is not None
            return self._checked[engine]
        finally:
            self._check_lock.release()

    def _forget(self, *engines):
        """Have ``engines`` (all of them, with none) tried out again when next needed."""
        for engine in engines or list(self._checked):
            self._checked.pop(engine, None)
            self._why.pop(engine, None)

    @staticmethod
    def _new_name():
        return os.path.join(private_base() or ".", PRIVATE + secrets.token_hex(8))

    def _mine(self):
        """Whether what is in the folder was put there by this account.  In
        ProgramData, checked each time: if the folder was deleted (by hand,
        say), what was in it is forgotten, and TinyTeX goes into a new folder,
        under a new name, when it is next needed; a folder that another account
        makes under the old name is never used."""
        if not self.private:
            return True
        with self._folder_lock:
            if not self._trust:
                return False
            if _holds(self.folder, self._token):
                return True
            gone = os.path.normcase(self.folder) + os.sep
            self._forget(*[e for e in list(self._checked) if os.path.normcase(e).startswith(gone)])
            self._trust, self._token, self.folder = False, None, self._new_name()
            return False

    def _own(self):
        """pdflatex of the TinyTeX the app downloaded, if there is one it can trust."""
        path = own_engine(self.folder) if self._mine() else None
        return path or None

    def blocked(self):
        """Whether the TinyTeX the app downloaded was found not to run on this
        computer.  It is then neither tried again nor downloaded again by
        itself (every run would fetch it anew), only when the user asks."""
        return self._mine() and os.path.isfile(os.path.join(self.folder, BLOCKED))

    def broken(self):
        """blocked(), or found not to run by the last try when it could not be
        marked so (a disk that is full, say)."""
        state = self.download
        return self.blocked() or bool(state and state["state"] == "failed" and state.get("kind") == "blocked")

    def _blocked_reason(self):
        try:
            with open(os.path.join(self.folder, BLOCKED), encoding="utf-8", errors="replace") as f:
                return f.readline().strip()[:200]
        except OSError:
            return ""

    def _block(self, reason):
        """Mark the TinyTeX in the folder as not running here; the TexError to raise."""
        try:
            with open(os.path.join(self.folder, BLOCKED), "w", encoding="utf-8") as f:
                f.write((reason or "") + "\n")
        except OSError:
            pass
        return Blocked(self._broken_text(reason))

    def engine(self, stopped=None, blocked_too=False):
        """(pdflatex path, "own" or "system"), or (None, None) when there is
        none.  The app's own TinyTeX, if marked as not running, is tried again
        only ``blocked_too``."""
        own = self._own()
        if own and (blocked_too or not self.blocked()) and self.check(own, stopped):
            return own, "own"
        for path in system_engines():
            if self.check(path, stopped):
                return path, "system"
        return None, None

    def describe(self):
        """For the page: whether there is a LaTeX, and which; if not, why not.
        Only looks: a LaTeX found is tried out when it is first needed."""
        blocked = self.broken()
        path, kind = self._own(), "own"
        if not path or blocked or self._checked.get(path) is False:
            found = [p for p in system_engines() if self._checked.get(p) is not False]
            path, kind = (found[0], "system") if found else (None, None)
        downloading = bool(self.download and self.download["state"] == "running")
        info = {"ready": bool(path), "kind": kind, "blocked": blocked and not path,
                "unsupported": bool(self.unsupported) and not path,
                "download_mb": DOWNLOAD_MB, "downloading": downloading}
        if path:
            info["name"] = "the app's own TinyTeX" if kind == "own" else _name(path)
        elif not downloading:
            info["problem"], info["retry"] = self._problem()
        if self.download:
            info["download"] = {k: v for k, v in self.download.items() if k not in ("began", "kind")}
        return info

    def problem(self):
        """Why there is no LaTeX to typeset with: for a run that needs one."""
        return self._problem()[0]

    def _other(self):
        """What to say of a LaTeX of the computer's that was tried and failed, or None."""
        bad = next((p for p in system_engines() if self._checked.get(p) is False), None)
        if bad is None:
            return None
        return (f"{_name(bad)} on this computer did not typeset a test page "
                f"({self._why.get(bad) or 'it gave no reason'})")

    def _broken_text(self, reason):
        """The app's own TinyTeX does not run here: why, and what to do."""
        fails = TINYTEX_FAILS.format(f" ({reason})" if reason else "")
        other = self._other()
        if other:
            return (f"{fails} {other} either. Press “Try LaTeX again” under step 4 once the security "
                    "program allows the app's LaTeX, or once the other one works.")
        return fails + TRY_AGAIN

    def _problem(self):
        """Why there is no LaTeX to typeset with, and whether the button under
        step 4 reads "Try LaTeX again" (else "Download LaTeX now")."""
        state = self.download
        failed = state["error"] if state and state["state"] == "failed" and state.get("error") else None
        kind = state.get("kind") if failed else None
        other = self._other()
        own = self._own()
        if self.blocked() or (own and self._checked.get(own) is False):
            # A new download asked for and failed (the network, say): told too.
            lead = f"{failed} " if kind == "download" else ""
            return lead + self._broken_text(self._blocked_reason() or self._why.get(own)), True
        if kind == "blocked":               # found not to run, and it could not be marked so: what the try found
            return failed, True
        if kind == "cannot":
            return failed + (f" {other}." if other else ""), True
        if self.unsupported:
            return self.unsupported + (f" {other}." if other else ""), True
        lead = f"{failed} " if failed else ""
        if other:
            return (f"{lead}{other}, so the app downloads a LaTeX of its own ({DOWNLOAD_MB} MB, only once) "
                    "the first time it is needed."), False
        return (f"{lead or 'Not on this computer yet. '}The app downloads it ({DOWNLOAD_MB} MB, only once) "
                "the first time it is needed."), False

    def fetch(self, wait=True, again=False):
        """Get TinyTeX: download and unpack it, then try it out; unless that is
        under way: then, with ``wait``, wait for it.  ``again``: the user asked
        for it (see _fetch).  Raises TexError when it fails."""
        with self._lock:
            mine = not (self.download and self.download["state"] == "running")
            if mine:
                self.download = {"state": "running", "done": 0, "total": DOWNLOAD_MB * 2**20,
                                 "step": "check" if again else "download", "began": time.monotonic()}
                state = self.download
                worker = threading.Thread(target=self._fetch, args=(state, again), daemon=True)
                worker.start()
            state = self.download
        if wait:
            while state["state"] == "running":
                time.sleep(0.5)
            if state["state"] != "done":
                raise TexError(state.get("error") or "LaTeX could not be downloaded.")
        return state

    def _fetch(self, state, again):
        """Asked for by the user (``again``): every LaTeX on the computer is tried
        again, the app's own included, since one may have been installed,
        mended or allowed since; if none runs, TinyTeX is downloaded anew (a
        security program may have removed some of its files).  Otherwise (a
        run needs LaTeX, and there is none that runs): TinyTeX is downloaded,
        unless it is there already; then it is tried out.  A TinyTeX that does
        not run is marked (see blocked), and stays marked until one does."""
        try:
            if again:
                self._forget()
                refresh_path()                        # a LaTeX installed since the app started
                engine, kind = self.engine(blocked_too=True)
                if engine is not None:
                    if kind == "own":
                        _remove(os.path.join(self.folder, BLOCKED))
                    state["state"] = "done"
                    return
            if self.unsupported:
                raise CannotHave(self.unsupported)
            self._make_folder()
            own = self._own()
            if own is not None and not again:         # did not run just now (see engine): once more
                state.update(step="check", done=0, total=1)
                self._forget(own)
                if not self.check(own):
                    raise self._block(self._why.get(own))
                state["state"] = "done"
                return
            state.update(step="download", done=0, total=DOWNLOAD_MB * 2**20)
            self._get_tinytex(state)
            own = self._own()
            state.update(step="check", done=0, total=1)
            if own is None:                           # unpacked, and gone: removed by a security program
                raise self._block(f"its program {_exe('pdflatex')} is missing")
            self._forget(own)
            if not self.check(own):
                raise self._block(self._why.get(own))
            _remove(os.path.join(self.folder, BLOCKED))
            state["state"] = "done"
        except Blocked as exc:
            state.update(state="failed", error=str(exc), kind="blocked")
        except CannotHave as exc:
            state.update(state="failed", error=str(exc), kind="cannot")
        except TexError as exc:
            state.update(state="failed", error=str(exc), kind="download")
        except Exception as exc:                                         # noqa: BLE001 - told to the user
            state.update(state="failed", error=f"LaTeX could not be set up: {exc}", kind="download")

    def _make_folder(self):
        """Make the folder TinyTeX goes into, if need be.  In ProgramData: a new
        one, under a name drawn at random, and kept in the record."""
        if not self.private:
            os.makedirs(self.folder, exist_ok=True)
            return
        with self._folder_lock:
            self._make_private()

    def _make_private(self):
        if self._mine():
            return
        found, token = _recorded(self.record) if self.record else (None, None)
        if found:                                     # made meanwhile by another copy of the app
            self.folder, self._token, self._trust = found, token, True
            return
        base = private_base()
        if not base:
            raise CannotHave("LaTeX could not be set up: the app has no folder it can put it in. "
                             "Install MiKTeX (miktex.org), which the app then uses.")
        for _ in range(5):
            try:
                _make_private_folder(self.folder)
                break
            except FileExistsError:                   # made by someone else: another name
                self.folder = self._new_name()
            except Exception as exc:                  # noqa: BLE001 - told to the user
                raise CannotHave(f"LaTeX could not be set up: the app could not make a folder of its own for it in "
                                 f"{base} ({exc}). Install MiKTeX (miktex.org), which the app then uses.") from None
        else:
            raise CannotHave(f"LaTeX could not be set up: the app could not make a folder of its own for it in "
                             f"{base}. Install MiKTeX (miktex.org), which the app then uses.")
        token = secrets.token_hex(16)
        try:
            with open(os.path.join(self.folder, TOKEN), "w", encoding="ascii") as f:
                f.write(token + "\n")
            if self.record:
                _write_record(self.record, os.path.basename(self.folder), token)
        except OSError as exc:
            shutil.rmtree(self.folder, ignore_errors=True)
            self.folder = self._new_name()
            raise _disk_error(exc, "LaTeX could not be set up: the app could not note where it keeps it") from None
        self._token, self._trust = token, True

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


def _name(path):
    """What to call the LaTeX of ``path`` on the page."""
    low = path.lower()
    return ("MiKTeX" if "miktex" in low else "TeX Live" if "texlive" in low
            else "TinyTeX" if "tinytex" in low else "LaTeX")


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
