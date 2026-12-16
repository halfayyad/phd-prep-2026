"""Install, update or remove the app as a normal Windows application.

    python tools/windows_install.py              install or update
    python tools/windows_install.py --uninstall  remove

Installing copies the program to a folder of its own under the user's local
application data, gives it a private Python environment with the libraries
it needs, and puts an icon on the desktop and in the Start menu.  No
administrator rights are needed and nothing outside that folder is changed
except the two shortcuts and the entry in Windows' list of installed apps.

Only the Python standard library is used here: this runs before the app's
own libraries exist.
"""
import functools
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

SOURCE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SOURCE)
from hwlib import tex  # noqa: E402 - the standard library only, like this file

ACCOUNT = tex.account_key()     # a copy of the app answering on 127.0.0.1 may be another account's
NAME = "LaTeX to Handwriting"
FOLDER = "HandwritingApp"
PROGRAM = ["app.py", "handwriting_app.pyw", "requirements.txt", "README.md",
           "hwlib", "static", "tools",
           "builtin"]                       # handwriting made for this copy's user: not in every copy
LIBRARIES = "import flask, cv2, numpy, PIL, pymupdf, anthropic"
WINDOWS = os.name == "nt"
REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall" + "\\" + FOLDER


@functools.lru_cache(maxsize=None)
def store_python():
    """True for Python from the Microsoft Store.  Windows keeps whatever that
    Python creates under AppData in a private copy that no other program sees
    under the usual name (not the desktop icon, not even the app's own
    python.exe), so the app cannot live there."""
    if not WINDOWS:
        return False
    if "\\windowsapps\\" in os.path.normcase(sys.base_prefix + "\\"):
        return True
    if not os.environ.get("LOCALAPPDATA"):
        return False
    probe = os.path.join(os.environ["LOCALAPPDATA"], FOLDER + ".check")
    try:
        os.makedirs(probe, exist_ok=True)
        real = os.path.normcase(os.path.realpath(probe))
        os.rmdir(probe)
    except OSError:
        return False
    return "\\packages\\" in real and "\\localcache\\" in real


def registered_dir():
    """The folder of an earlier install, from Windows' list of installed apps."""
    if not WINDOWS:
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY) as key:
            where = winreg.QueryValueEx(key, "InstallLocation")[0]
    except Exception:
        return None
    return where if where and os.path.isfile(os.path.join(where, "app.py")) else None


def install_dir():
    if os.environ.get("HW_INSTALL_DIR"):
        return os.path.abspath(os.environ["HW_INSTALL_DIR"])
    home = os.path.expanduser("~")
    if not WINDOWS:
        return os.path.join(home, ".local", "share", FOLDER)
    before, store = registered_dir(), store_python()
    if before and not (store and "\\appdata\\" in os.path.normcase(before)):
        return before                                           # update or remove it where it is
    return os.path.join(home if store else os.environ.get("LOCALAPPDATA") or home, FOLDER)


def venv_python(root, windowed=False):
    if WINDOWS:
        return os.path.join(root, ".venv", "Scripts", "pythonw.exe" if windowed else "python.exe")
    return os.path.join(root, ".venv", "bin", "python")


def version():
    scope = {}
    with open(os.path.join(SOURCE, "hwlib", "__init__.py"), encoding="utf-8") as fh:
        exec(fh.read(), scope)
    return scope.get("__version__", "1.0")


def say(text=""):
    print(text, flush=True)


def fail(text):
    say()
    say("Removal did not finish." if "--uninstall" in sys.argv else "Installation did not finish.")
    say(text)
    sys.exit(1)


def no_quick_edit():
    """A click inside the console window starts a text selection, which pauses
    everything written to it: the install would stop at its next message until
    a key is pressed.  (The same as app._console_no_quick_edit, which cannot be
    imported before the app's libraries exist.)"""
    if not WINDOWS:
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
            k32.SetConsoleMode(handle, (mode.value & ~0x0050) | 0x0080)   # no QUICK_EDIT / MOUSE_INPUT
    except Exception:
        pass


# ------------------------------------------------------------ running copy

def running_port():
    """The port on which a copy of the app is answering, or None.  The app takes
    the first port it can from 5000 upwards, so the search ends at the first
    free port; a copy that is somewhere else has written its port down in its
    data folder (see _look and _note_port in app.py)."""
    first = int(os.environ.get("HW_PORT", "5000"))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def answers(port):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        except OSError:
            return None                                         # nothing listens there
        try:
            with opener.open(f"http://127.0.0.1:{port}/api/meta", timeout=3) as res:
                info = json.load(res)
            # Copies before 1.6 do not say whose they are.
            return "palette" in info and info.get("account", ACCOUNT) == ACCOUNT
        except Exception:
            return False                    # another program, or another account's copy of the app

    folders = [os.environ.get("HW_DATA"), os.path.join(install_dir(), "data"), os.path.join(SOURCE, "data")]
    for folder in filter(None, folders):
        try:
            with open(os.path.join(folder, "port.txt"), encoding="ascii") as fh:
                noted = int(fh.read().strip())
        except (OSError, ValueError):
            continue
        if 0 < noted < 65536 and answers(noted):
            return noted
    for port in range(first, first + 30):
        try:
            with socket.socket() as probe:
                if not WINDOWS:
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(("127.0.0.1", port))
            free = True
        except PermissionError:
            continue                                            # kept back by Windows: nobody has it
        except OSError:
            free = False
        found = answers(port)
        if found:
            return port
        if found is None and free:
            return None                                         # a running copy would have taken it
    return None


def ask_to_quit(port):
    """Ask the copy of the app on ``port`` to stop: "ok", "busy" (it is making
    answers or setting up LaTeX, and stops only once that is done), or None."""
    ask = urllib.request.Request(f"http://127.0.0.1:{port}/api/quit", data=b"", method="POST",
                                 headers={"X-Handwriting-App": "quit"})
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(ask, timeout=3).close()
        return "ok"
    except urllib.error.HTTPError as err:
        return "busy" if err.code == 409 else None
    except Exception:
        return None


def close_running_app():
    """The program cannot be replaced or removed while it runs."""
    port = running_port()
    if port is None:
        return
    say("The app is open at the moment; closing it...")
    tries, waited = 0, 0
    while tries < 3:                                            # ask it to stop (version 1.1 and later)
        if ask_to_quit(port) == "busy" and waited < 3600:
            if not waited:
                say("It is making answers just now, which closing it would lose.")
                say("This goes on by itself as soon as they are finished (or press Stop in the app).")
            time.sleep(5)
            waited += 5
        else:
            tries += 1
            time.sleep(2)
        port = running_port()
        if port is None:
            return
    say("It did not close by itself. Please close it now:")
    say("  - close the app's window,")
    say(f"  - close any browser tab that shows the app (its address starts with 127.0.0.1:{port}),")
    say("  - and close the other black window, if you started the app with run_windows.")
    say("This continues by itself as soon as the app is closed.")
    for _ in range(600):
        time.sleep(1)
        if running_port() is None:
            time.sleep(1)
            return
    fail("The app is still running. Close it as described above, or restart the computer,\n"
         "and run this file again.")


# ------------------------------------------------------------ install steps

def copy_program(root):
    os.makedirs(root, exist_ok=True)
    if os.path.normcase(os.path.realpath(root)) == os.path.normcase(os.path.realpath(SOURCE)):
        return
    skip = shutil.ignore_patterns("__pycache__", "*.pyc")
    for item in PROGRAM:
        src, dst = os.path.join(SOURCE, item), os.path.join(root, item)
        if item == "builtin" and not os.path.exists(src):
            continue                                    # no handwriting comes with this copy
        if os.path.isdir(src):
            shutil.rmtree(dst, ignore_errors=True)        # no stale files from an older version
            shutil.copytree(src, dst, ignore=skip, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)


def run_quiet(cmd, dots=False):
    """Run a command; returns (ok, combined output).  With ``dots`` a dot is
    printed every few seconds, so that a long step does not look stuck."""
    try:
        with tempfile.TemporaryFile() as out:
            # The answer is read back as UTF-8, so the program is told to write it that way
            # (a Python writing to a file would otherwise use the PC's own code page).
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    env=dict(os.environ, PYTHONIOENCODING="utf-8"))
            waited = 0
            while True:
                try:
                    proc.wait(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    waited += 1
                    if dots and waited % 4 == 0:
                        print(".", end="", flush=True)
            if dots and waited >= 4:
                say()
            out.seek(0)
            return proc.returncode == 0, out.read().decode("utf-8", errors="replace")
    except OSError as err:
        return False, str(err)


def made_by_store_python(env):
    """True if the environment hangs on Python from the Microsoft Store."""
    try:
        with open(os.path.join(env, "pyvenv.cfg"), encoding="utf-8", errors="replace") as fh:
            return any(line.split("=")[0].strip().lower() == "home" and "\\windowsapps\\" in line.lower() + "\\"
                       for line in fh)
    except OSError:
        return False


def make_environment(root):
    python, env = venv_python(root), os.path.join(root, ".venv")
    # "-m pip" is what the next step needs: an environment whose creation was interrupted has a
    # python.exe that starts but no (or half a) pip, and would otherwise never be repaired.
    usable = os.path.exists(python) and run_quiet([python, "-m", "pip", "--version"])[0]
    if usable and made_by_store_python(env) and not store_python():
        usable = False                                          # Python was changed: move the app to the new one
    if not usable:
        if os.path.isdir(env):
            say("The app's Python environment is incomplete or out of date; rebuilding it.")
            shutil.rmtree(env, ignore_errors=True)
        say("Preparing the app's own copy of Python. This can take a minute...")
        ok, out = run_quiet([sys.executable, "-m", "venv", env], dots=True)
        if not ok:
            fail("Python could not create the app's environment:\n" + out[-1500:])
    say("Getting the libraries the app needs. The first time, they are downloaded,")
    say("which can take several minutes. Please wait...")
    pip = [python, "-m", "pip", "install", "--disable-pip-version-check", "-q",
           "--only-binary=:all:", "-r", os.path.join(root, "requirements.txt")]
    ok, out = run_quiet(pip, dots=True)
    if not ok:
        fail("The libraries could not be installed. Check your internet connection and run\n"
             "this file again. What the download tool reported:\n\n" + out[-1500:])
    ok, out = run_quiet([python, "-c", LIBRARIES])
    if not ok:
        fail("The libraries were installed, but Windows could not load them:\n\n" + out[-1500:] +
             "\nIf this says \"DLL load failed\", install the Microsoft Visual C++ Redistributable\n"
             "from https://aka.ms/vs/17/release/vc_redist.x64.exe and run this file again.")


def subfolders(folder):
    """The folders directly inside ``folder``; none if it cannot be read."""
    try:
        with os.scandir(folder) as entries:
            return sorted(entry.path for entry in entries if entry.is_dir())
    except OSError:
        return []


def previous_profiles(root):
    """Profile folders made with a copy that was run without installing, the
    most recently used first."""
    places = [os.path.join(SOURCE, "data", "profiles")]
    before = registered_dir()
    if before:
        places.append(os.path.join(before, "data", "profiles"))
    # Other extracted copies.  ZIPs get extracted side by side (in Downloads, usually), and
    # "Extract All" wraps a ZIP's own folder in one more folder named after the ZIP file, so
    # this copy is one to three folders below that place, and so are the others.
    home = os.path.normcase(os.path.realpath(os.path.expanduser("~")))
    above = SOURCE
    for _ in range(3):
        above = os.path.dirname(above)
        if os.path.dirname(above) == above:
            break                                               # a whole drive is not searched
        for outer in subfolders(above):
            places.append(os.path.join(outer, "handwriting-app", "data", "profiles"))
            for inner in subfolders(outer):
                places.append(os.path.join(inner, "handwriting-app", "data", "profiles"))
        if os.path.normcase(os.path.realpath(above)) == home:
            break                                               # nor other people's folders
    seen, found = {os.path.normcase(os.path.realpath(os.path.join(root, "data", "profiles")))}, []
    for place in places:
        if not os.path.isdir(place):
            continue
        key = os.path.normcase(os.path.realpath(place))
        if key in seen:
            continue
        seen.add(key)
        try:
            for name in os.listdir(place):
                stamp = os.path.join(place, name, "glyphs.json")
                if os.path.isfile(stamp):
                    found.append((os.path.getmtime(stamp), name, os.path.join(place, name)))
        except OSError:
            pass                                                # unreadable: nothing to bring
    return [(name, src) for _, name, src in sorted(found, reverse=True)]


def bring_profiles(root):
    target = os.path.join(root, "data", "profiles")
    record = os.path.join(root, "data", "brought-over.txt")     # names copied before: a profile deleted
    try:                                                        # since then must not come back on update
        with open(record, encoding="utf-8") as fh:
            known = set(fh.read().splitlines())
    except OSError:
        known = set()
    brought, earlier = [], previous_profiles(root)
    for name, src in earlier:
        dst = os.path.join(target, name)
        if os.path.exists(dst) or name in brought or name in known:
            continue                                            # never overwrite a profile
        try:
            os.makedirs(target, exist_ok=True)
            shutil.copytree(src, dst)
            brought.append(name)
        except OSError:
            shutil.rmtree(dst, ignore_errors=True)
    if brought:
        try:
            with open(record, "a", encoding="utf-8") as fh:
                fh.write("\n".join(brought) + "\n")
        except OSError:
            pass
        say("Brought over your handwriting profile" + ("s" if len(brought) > 1 else "") +
            ": " + ", ".join(brought))
    elif subfolders(os.path.join(SOURCE, "builtin")):
        say("Your handwriting comes with the app: it opens on it, ready to use.")
    elif not earlier and not (os.path.isdir(target) and os.listdir(target)):
        say("No handwriting profiles from an earlier copy were found near this folder.")
        say("(If you made some with run_windows, README.md says how to copy them over.)")


# ------------------------------------------------------------ Windows pieces

def powershell(script, **values):
    """Run a one-line PowerShell script; values reach it as $env:HW_... so no
    quoting can go wrong.  Returns (ok, output lines)."""
    env = dict(os.environ)
    env.update({"HW_" + k.upper(): v for k, v in values.items()})
    try:
        done = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              errors="replace", env=env, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False, []
    return done.returncode == 0, [ln.strip() for ln in done.stdout.splitlines() if ln.strip()]


# The desktop (which may be inside OneDrive) and Start menu > Programs, as .NET and as the
# Windows shell number them.
SHORTCUT_FOLDERS = [("desktop", "DesktopDirectory", 0x10), ("menu", "Programs", 0x02)]

MAKE_SHORTCUTS = (
    "$ErrorActionPreference = 'Stop'; "
    "$shell = New-Object -ComObject WScript.Shell; "
    "foreach ($kind in " + ", ".join("'" + kind + "'" for _, kind, _ in SHORTCUT_FOLDERS) + ") { try { "
    "$dir = [Environment]::GetFolderPath($kind); "              # one refused folder must not cost the other
    "if ($dir -and (Test-Path -LiteralPath $dir)) { "
    "$s = $shell.CreateShortcut((Join-Path $dir ($env:HW_NAME + '.lnk'))); "
    "$s.TargetPath = $env:HW_TARGET; "
    "$s.Arguments = $env:HW_ARGUMENTS; "
    "$s.WorkingDirectory = $env:HW_FOLDER; "
    "$s.IconLocation = $env:HW_ICON + ',0'; "
    "$s.Description = $env:HW_ABOUT; "
    "$s.Save(); "
    "Write-Output $kind } } catch { } }"
)

REMOVE_SHORTCUTS = (
    "foreach ($kind in " + ", ".join("'" + kind + "'" for _, kind, _ in SHORTCUT_FOLDERS) + ") { "
    "$dir = [Environment]::GetFolderPath($kind); "
    "if ($dir) { "
    "$path = Join-Path $dir ($env:HW_NAME + '.lnk'); "
    "if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force } } }"
)


def shortcut_files():
    """{'desktop': ..., 'menu': ...}: where the app's two shortcuts belong."""
    import ctypes
    files = {}
    for name, _, number in SHORTCUT_FOLDERS:
        folder = ctypes.create_unicode_buffer(520)
        if ctypes.windll.shell32.SHGetFolderPathW(None, number, None, 0, folder) == 0 \
                and os.path.isdir(folder.value):
            files[name] = os.path.join(folder.value, NAME + ".lnk")
    return files


def fits_code_page(*texts):
    """True if every letter exists in the PC's legacy code page.  WScript.Shell, which the
    PowerShell script uses, cannot store others: it refuses, or saves "?" in their place."""
    try:
        for text in texts:
            text.encode("mbcs")
        return True
    except (UnicodeError, LookupError):
        return False


def native_shortcut(path, target, arguments, folder, icon, about):
    """Write a shortcut through the Windows shell's own interface (IShellLinkW),
    which keeps every letter: an Arabic user folder on an English Windows, say."""
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("a", wintypes.DWORD), ("b", wintypes.WORD), ("c", wintypes.WORD),
                    ("d", ctypes.c_ubyte * 8)]

    ole32 = ctypes.OleDLL("ole32")                              # a failed call raises OSError

    def guid(text):
        value = GUID()
        ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(value))
        return value

    def method(obj, index, *argtypes):                          # entry ``index`` of a COM object's methods
        table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        return ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *argtypes)(table[index])

    text = wintypes.LPCWSTR
    try:
        ole32.CoInitialize(None)
    except OSError:
        pass                                                    # already set up differently: fine
    link, file = ctypes.c_void_p(), ctypes.c_void_p()
    ole32.CoCreateInstance(ctypes.byref(guid("{00021401-0000-0000-C000-000000000046}")), None, 1,
                           ctypes.byref(guid("{000214F9-0000-0000-C000-000000000046}")),
                           ctypes.byref(link))                 # a ShellLink object, as IShellLinkW
    method(link, 20, text)(link, target)                        # SetPath
    method(link, 11, text)(link, arguments)                     # SetArguments
    method(link, 9, text)(link, folder)                         # SetWorkingDirectory
    method(link, 17, text, ctypes.c_int)(link, icon, 0)         # SetIconLocation
    method(link, 7, text)(link, about)                          # SetDescription
    method(link, 0, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))(
        link, ctypes.byref(guid("{0000010B-0000-0000-C000-000000000046}")),
        ctypes.byref(file))                                     # QueryInterface: IPersistFile
    method(file, 6, text, wintypes.BOOL)(file, path, True)      # Save


def make_shortcuts(root):
    """Desktop and Start menu icons.  Returns which were made: 'desktop', 'menu'."""
    if not WINDOWS:
        return set()
    target = venv_python(root, windowed=True)
    if not os.path.isfile(target):
        target = venv_python(root)                              # works too, with a console window
    details = dict(target=target, arguments='"' + os.path.join(root, "handwriting_app.pyw") + '"',
                   folder=root, icon=os.path.join(root, "static", "icon.ico"),
                   about="Turn a LaTeX PDF into a page in your own handwriting")
    ok, reported = powershell(MAKE_SHORTCUTS, name=NAME, **details)
    names = {kind: name for name, kind, _ in SHORTCUT_FOLDERS}
    try:
        files = shortcut_files()
    except Exception:                                           # cannot check or repair: believe PowerShell
        return {names[kind] for kind in reported if kind in names} if ok else set()
    made = set()
    for name, path in files.items():
        good = os.path.isfile(path)
        if good and not fits_code_page(path, *details.values()):
            try:                                                # stored whole, or with "?" for some letters?
                with open(path, "rb") as fh:
                    good = details["arguments"].encode("utf-16-le") in fh.read()
            except OSError:
                good = False
        if not good:
            try:
                native_shortcut(path, **details)
                good = os.path.isfile(path)
            except Exception:
                good = False
        if good:
            made.add(name)
    return made


def remove_shortcuts():
    if not WINDOWS:
        return
    try:
        for path in shortcut_files().values():
            if os.path.isfile(path):
                os.remove(path)
    except Exception:
        powershell(REMOVE_SHORTCUTS, name=NAME)


def register(root):
    """List the app under Settings > Apps, with an Uninstall button."""
    if not WINDOWS:
        return
    try:
        import winreg
        size = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(root) for f in fs) // 1024
        uninstall = f'"{sys.executable}" "{os.path.join(root, "tools", "windows_install.py")}" --uninstall'
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_KEY) as key:
            for name, value in [("DisplayName", NAME), ("DisplayVersion", version()),
                                ("DisplayIcon", os.path.join(root, "static", "icon.ico")),
                                ("InstallLocation", root), ("UninstallString", uninstall)]:
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
            for name, value in [("NoModify", 1), ("NoRepair", 1), ("EstimatedSize", int(size))]:
                winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, value)
    except Exception:
        pass                                                    # a convenience, never a reason to fail


def unregister():
    if not WINDOWS:
        return
    try:
        import winreg
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, REG_KEY)
    except Exception:
        pass


def start_app(root):
    cmd = [venv_python(root, windowed=True), os.path.join(root, "handwriting_app.pyw")]
    flags = 0x00000008 | 0x00000200 if WINDOWS else 0           # detached, own process group
    try:
        subprocess.Popen(cmd, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True, creationflags=flags)
        return True
    except OSError:
        return False


# ------------------------------------------------------------ commands

def install():
    no_quick_edit()
    root = install_dir()
    say(f"Installing {NAME} {version()}")
    say(f"into {root}")
    say()
    store = store_python()
    if store:
        say("Note: this Python comes from the Microsoft Store. The app should work with it,")
        say("but if its icon does nothing, install Python from https://www.python.org/downloads/")
        say("and run this file again.")
        say()
    close_running_app()
    try:
        copy_program(root)
    except OSError as err:
        fail(f"The program files could not be copied:\n{err}")
    make_environment(root)
    bring_profiles(root)
    icons = make_shortcuts(root)
    if store:
        icons.discard("menu")                                   # Windows hides what that Python puts there
    register(root)
    say()
    say("Installed.")
    if "desktop" in icons:
        say(f"Start it with the \"{NAME}\" icon on your desktop"
            + (", or from the Start menu." if "menu" in icons else "."))
    elif "menu" in icons:
        say(f"Start it from the Start menu: look for \"{NAME}\".")
        say("(An icon on the desktop could not be made; you can drag that one there.)")
    elif WINDOWS:
        say("An icon could not be made automatically. To start the app, open the folder")
        say(f"  {root}")
        say("and double-click handwriting_app. To get an icon, right-click that file and")
        say("choose \"Send to > Desktop (create shortcut)\".")
    if "--no-start" not in sys.argv and WINDOWS:
        say()
        say("Starting it now (its window opens in a few seconds)...")
        start_app(root)


def tex_elsewhere(root):
    """Where the app installed in ``root`` keeps the LaTeX it downloaded when its
    own folder has spaces or letters outside ASCII in its path: a folder of this
    Windows account's own in ProgramData, which its data folder names (see
    hwlib/tex.py, private_base).  None if there is none."""
    return tex.recorded_folder(os.path.join(root, "data", tex.RECORD))


def elevated():
    """Whether this runs with administrator rights (then any account's folders may be removed)."""
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return True


def remove_tex_elsewhere(folder, any_of_mine=False):
    """Remove that folder.  With ``any_of_mine`` (the app's own folder, which
    names it, is gone), every such folder in ProgramData that this account may
    remove: without administrator rights, only its own."""
    if folder and os.path.isdir(folder):
        shutil.rmtree(folder, ignore_errors=True)
    base = tex.private_base()
    if any_of_mine and base and not elevated():
        for name in os.listdir(base):
            path = os.path.join(base, name)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if (name.startswith(tex.PRIVATE) and os.path.isdir(path)
                    and not getattr(info, "st_file_attributes", 0) & 0x400):     # not a link elsewhere
                shutil.rmtree(path, ignore_errors=True)


def uninstall():
    root = install_dir()
    before = registered_dir()
    if before and not os.environ.get("HW_INSTALL_DIR") and os.path.normcase(before) != os.path.normcase(root):
        # Only with Python from the Microsoft Store and an install under AppData (see install_dir).
        other = tex_elsewhere(before)
        latex = f"\n(and the LaTeX it downloaded, in {other})" if other else ""
        fail(f"The app is installed in\n  {before}\n"
             "where this Python (the one from the Microsoft Store) cannot remove it.\n"
             "Install Python from https://www.python.org/downloads/ and run this file again,\n"
             f"or delete that folder and the \"{NAME}\" icon yourself{latex}.")
    say(f"Removing {NAME}")
    say(f"from {root}")
    say()
    if not os.path.isdir(root):
        remove_shortcuts()
        unregister()
        remove_tex_elsewhere(None, any_of_mine=True)  # the LaTeX it downloaded, if the folder was deleted by hand
        say("It is not installed.")
        return
    close_running_app()
    latex = tex_elsewhere(root)
    keep = False
    profiles = os.path.join(root, "data", "profiles")
    if os.path.isdir(profiles) and os.listdir(profiles) and "--delete-profiles" not in sys.argv:
        if "--keep-profiles" in sys.argv:
            keep = True
        else:
            try:
                answer = input("Delete your handwriting profiles too? Type y to delete them, "
                               "or just press Enter to keep them: ")
            except EOFError:
                answer = ""
            keep = answer.strip().lower() not in ("y", "yes")
    remove_shortcuts()
    unregister()
    os.chdir(os.path.expanduser("~"))                           # never stand in the folder being removed
    if os.path.isdir(root):
        if keep:
            # Only the handwriting is kept: not the Claude API key, nor answers solved.
            for item in ("claude.json", "solutions", tex.RECORD):
                path = os.path.join(root, "data", item)
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                elif os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
        for item in os.listdir(root):
            if keep and item == "data":
                continue
            path = os.path.join(root, item)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    os.remove(path)
                except OSError:
                    pass
        if not keep:
            shutil.rmtree(root, ignore_errors=True)
    remove_tex_elsewhere(latex)
    say("Removed.")
    if keep:
        say(f"Your handwriting profiles were kept in {os.path.join(root, 'data')}")
        say("and will be used again if you reinstall.")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:                       # a folder name the console cannot show must not stop the install
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    code = 0
    try:
        uninstall() if "--uninstall" in sys.argv else install()
    except KeyboardInterrupt:
        code = "\nStopped."
    except SystemExit as stop:
        code = stop.code
    # Started from Windows' Settings there is no .bat file to keep the window open.
    if "--uninstall" in sys.argv and WINDOWS and sys.stdin and sys.stdin.isatty() and "--no-pause" not in sys.argv:
        try:
            input("\nPress Enter to close this window.")
        except EOFError:
            pass
    sys.exit(code)
