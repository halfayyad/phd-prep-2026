"""Windowed entry point: what the desktop shortcut starts (no console window).

Output goes to data/app.log, and a start-up failure is shown in a message box,
because a windowless program has nowhere else to say what went wrong.
"""
import os
import sys
import traceback

ROOT = os.path.dirname(os.path.abspath(__file__))
TITLE = "LaTeX to Handwriting"


def _tell(text):
    if os.name == "nt":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, TITLE, 0x10)      # error icon, OK button
    else:
        print(text, file=sys.__stderr__ or sys.stderr)


def _log_file():
    folder = os.environ.get("HW_DATA", os.path.join(ROOT, "data"))
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "app.log")
    if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
        os.replace(path, path + ".old")
    return path, open(path, "a", encoding="utf-8", buffering=1)


def run():
    own = os.path.join(ROOT, ".venv", "Scripts", "pythonw.exe")
    if os.name == "nt" and sys.prefix == sys.base_prefix and os.path.isfile(own):
        # Started by a double-click on this file: Windows then uses the PC's general
        # Python, which does not have the app's libraries.  Hand over to the app's own.
        import subprocess
        try:
            subprocess.Popen([own, os.path.abspath(__file__)], cwd=ROOT)
            return
        except OSError:
            pass
    log_path = None
    try:
        os.chdir(ROOT)
        sys.path.insert(0, ROOT)
        log_path, log = _log_file()
        sys.stdout = sys.stderr = log
        import app                      # needs the libraries of the app's own environment
        sys.argv = [sys.argv[0], "--app"]
        app.main()
    except SystemExit as stop:
        if stop.code not in (None, 0):
            _tell(stop.code if isinstance(stop.code, str) else
                  "The app could not start.\n\nThe reason is at the end of this file:\n" + str(log_path))
        raise
    except ModuleNotFoundError as err:
        _tell(f"A part the app needs is missing ({err.name}).\n\n"
              "Run install_windows.bat from the downloaded folder again to repair it.")
    except Exception:
        details = traceback.format_exc()
        if sys.stderr:
            print(details, file=sys.stderr)
        _tell("The app could not start.\n\n" + details[-1200:]
              + (f"\nA full log is in:\n{log_path}" if log_path else ""))


if __name__ == "__main__":
    run()
