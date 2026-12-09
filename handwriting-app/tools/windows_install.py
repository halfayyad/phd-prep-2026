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
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

SOURCE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = "LaTeX to Handwriting"
FOLDER = "HandwritingApp"
PROGRAM = ["app.py", "handwriting_app.pyw", "requirements.txt", "README.md",
           "hwlib", "static", "tools"]
LIBRARIES = "import flask, cv2, numpy, PIL, pymupdf"
WINDOWS = os.name == "nt"
REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall" + "\\" + FOLDER


def install_dir():
    if os.environ.get("HW_INSTALL_DIR"):
        return os.path.abspath(os.environ["HW_INSTALL_DIR"])
    base = os.environ.get("LOCALAPPDATA") if WINDOWS else None
    return os.path.join(base or os.path.join(os.path.expanduser("~"), ".local", "share"), FOLDER)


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
    say("Installation did not finish.")
    say(text)
    sys.exit(1)


# ------------------------------------------------------------ running copy

def app_running():
    """True if a copy of the app is answering on its port."""
    port = os.environ.get("HW_PORT", "5000")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/meta", timeout=2) as res:
            return "palette" in json.load(res)
    except Exception:
        return False


def wait_until_closed():
    if not app_running():
        return
    say("The app is running at the moment. Close it first: close its window,")
    say("and the black window too if you started it with run_windows.")
    for _ in range(600):
        time.sleep(1)
        if not app_running():
            time.sleep(1)
            return
    fail("The app is still running. Close it and run the installer again.")


# ------------------------------------------------------------ install steps

def copy_program(root):
    os.makedirs(root, exist_ok=True)
    if os.path.normcase(os.path.realpath(root)) == os.path.normcase(os.path.realpath(SOURCE)):
        return
    skip = shutil.ignore_patterns("__pycache__", "*.pyc")
    for item in PROGRAM:
        src, dst = os.path.join(SOURCE, item), os.path.join(root, item)
        if os.path.isdir(src):
            shutil.rmtree(dst, ignore_errors=True)        # no stale files from an older version
            shutil.copytree(src, dst, ignore=skip, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)


def run_quiet(cmd):
    """Run a command; returns (ok, combined output)."""
    try:
        done = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace")
    except OSError as err:
        return False, str(err)
    return done.returncode == 0, done.stdout or ""


def make_environment(root):
    python = venv_python(root)
    if os.path.exists(python) and not run_quiet([python, "-c", "import sys"])[0]:
        say("The app's Python environment is out of date; rebuilding it.")
        shutil.rmtree(os.path.join(root, ".venv"), ignore_errors=True)
    if not os.path.exists(python):
        ok, out = run_quiet([sys.executable, "-m", "venv", os.path.join(root, ".venv")])
        if not ok:
            fail("Python could not create the app's environment:\n" + out[-1500:])
    say("Getting the libraries the app needs. The first time, they are downloaded,")
    say("which can take several minutes. Please wait...")
    pip = [python, "-m", "pip", "install", "--disable-pip-version-check", "-q",
           "--only-binary=:all:", "-r", os.path.join(root, "requirements.txt")]
    ok, out = run_quiet(pip)
    if not ok:
        fail("The libraries could not be installed. Check your internet connection and run\n"
             "the installer again. What the download tool reported:\n\n" + out[-1500:])
    ok, out = run_quiet([python, "-c", LIBRARIES])
    if not ok:
        fail("The libraries were installed, but Windows could not load them:\n\n" + out[-1500:] +
             "\nIf this says \"DLL load failed\", install the Microsoft Visual C++ Redistributable\n"
             "from https://aka.ms/vs/17/release/vc_redist.x64.exe and run the installer again.")


def previous_profiles(root):
    """Profile folders made with a copy that was run without installing."""
    places = [os.path.join(SOURCE, "data", "profiles")]
    downloads = os.path.dirname(os.path.dirname(SOURCE))       # where ZIPs usually get extracted
    try:
        for outer in sorted(os.listdir(downloads)):
            for inner in ("handwriting-app", os.path.join(outer, "handwriting-app")):
                places.append(os.path.join(downloads, outer, inner, "data", "profiles"))
    except OSError:
        pass
    target = os.path.join(root, "data", "profiles")
    seen, found = set(), []
    for place in places:
        key = os.path.normcase(os.path.realpath(place))
        if key in seen or key == os.path.normcase(os.path.realpath(target)) or not os.path.isdir(place):
            continue
        seen.add(key)
        for name in sorted(os.listdir(place)):
            if os.path.isfile(os.path.join(place, name, "glyphs.json")):
                found.append((name, os.path.join(place, name)))
    return found


def bring_profiles(root):
    target = os.path.join(root, "data", "profiles")
    brought = []
    for name, src in previous_profiles(root):
        dst = os.path.join(target, name)
        if os.path.exists(dst) or name in brought:
            continue                                            # never overwrite a profile
        try:
            os.makedirs(target, exist_ok=True)
            shutil.copytree(src, dst)
            brought.append(name)
        except OSError:
            shutil.rmtree(dst, ignore_errors=True)
    if brought:
        say("Brought over your handwriting profile" + ("s" if len(brought) > 1 else "") +
            ": " + ", ".join(brought))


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


SHORTCUT_FOLDERS = "@([Environment]::GetFolderPath('DesktopDirectory'), [Environment]::GetFolderPath('Programs'))"

MAKE_SHORTCUTS = (
    "$ErrorActionPreference = 'Stop'; "
    "$shell = New-Object -ComObject WScript.Shell; "
    "foreach ($dir in " + SHORTCUT_FOLDERS + ") { "
    "if ($dir -and (Test-Path -LiteralPath $dir)) { "
    "$path = Join-Path $dir ($env:HW_NAME + '.lnk'); "
    "$s = $shell.CreateShortcut($path); "
    "$s.TargetPath = $env:HW_TARGET; "
    "$s.Arguments = $env:HW_ARGUMENTS; "
    "$s.WorkingDirectory = $env:HW_FOLDER; "
    "$s.IconLocation = $env:HW_ICON + ',0'; "
    "$s.Description = $env:HW_ABOUT; "
    "$s.Save(); "
    "Write-Output $path } }"
)

REMOVE_SHORTCUTS = (
    "foreach ($dir in " + SHORTCUT_FOLDERS + ") { "
    "if ($dir) { "
    "$path = Join-Path $dir ($env:HW_NAME + '.lnk'); "
    "if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force; Write-Output $path } } }"
)


def make_shortcuts(root):
    """Desktop and Start menu icons. Returns the shortcut files created."""
    if not WINDOWS:
        return []
    ok, made = powershell(
        MAKE_SHORTCUTS, name=NAME, target=venv_python(root, windowed=True),
        arguments='"' + os.path.join(root, "handwriting_app.pyw") + '"', folder=root,
        icon=os.path.join(root, "static", "icon.ico"),
        about="Turn a LaTeX PDF into a page in your own handwriting")
    return made if ok else []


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
    root = install_dir()
    say(f"Installing {NAME} {version()}")
    say(f"into {root}")
    say()
    wait_until_closed()
    try:
        copy_program(root)
    except OSError as err:
        fail(f"The program files could not be copied:\n{err}")
    make_environment(root)
    bring_profiles(root)
    shortcuts = make_shortcuts(root)
    register(root)
    say()
    say("Installed.")
    if shortcuts:
        say(f"Start it with the \"{NAME}\" icon on your desktop, or from the Start menu.")
    elif WINDOWS:
        say("The desktop icon could not be created automatically. To start the app, open")
        say(f"  {root}")
        say("and double-click handwriting_app (you can right-click it and choose")
        say("\"Send to > Desktop (create shortcut)\" to make your own icon).")
    if "--no-start" not in sys.argv and WINDOWS:
        say()
        say("Starting it now...")
        start_app(root)


def uninstall():
    root = install_dir()
    say(f"Removing {NAME}")
    say(f"from {root}")
    say()
    if not os.path.isdir(root):
        say("It is not installed.")
    wait_until_closed()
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
    if WINDOWS:
        powershell(REMOVE_SHORTCUTS, name=NAME)
    unregister()
    os.chdir(os.path.expanduser("~"))                           # never stand in the folder being removed
    if os.path.isdir(root):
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
    try:
        uninstall() if "--uninstall" in sys.argv else install()
    except KeyboardInterrupt:
        sys.exit("\nStopped.")
    if "--uninstall" in sys.argv and WINDOWS and sys.stdin and sys.stdin.isatty() and "--no-pause" not in sys.argv:
        try:
            input("\nPress Enter to close this window.")
        except EOFError:
            pass
