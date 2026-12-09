@echo off
setlocal
title LaTeX to Handwriting
cd /d "%~dp0" 2>nul || goto bad_folder

if exist "requirements.txt" goto find_python
echo.
echo This file must stay inside the "handwriting-app" folder.
echo If you opened it from inside a ZIP file, extract the ZIP first
echo (right-click the ZIP, choose "Extract All"), then run it from the extracted folder.
echo.
pause
exit /b 1

:find_python
echo Looking for Python. The first time, this can take a minute...
rem Python 3.11 or newer is needed: try the "py" launcher first, then "python".
set "PY="
py -3 -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>nul && set "PY=py -3"
if defined PY goto have_python
python -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>nul && set "PY=python"
if defined PY goto have_python

echo.
echo Python 3.11 or newer was not found on this computer.
echo.
echo 1. Get Python from https://www.python.org/downloads/
echo    - If you get the "Python install manager": click Install, accept the
echo      suggested answers to its questions, and let it install Python.
echo    - If you get the older "Windows installer": tick "Add python.exe to PATH",
echo      then choose Install Now.
echo 2. Run this file again.
echo.
pause
exit /b 1

:have_python
if exist ".venv\Scripts\python.exe" goto install
echo Setting up for the first time. This needs an internet connection.
%PY% -m venv .venv || goto failed

:install
echo Checking the app's libraries. The first time, they are downloaded,
echo which can take several minutes. Please wait...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q --only-binary=:all: -r requirements.txt || goto failed
".venv\Scripts\python.exe" -c "import flask, cv2, numpy, PIL, pymupdf" >nul 2>nul || goto broken

echo.
".venv\Scripts\python.exe" app.py --open
echo.
echo The app has stopped.
pause
exit /b 0

:broken
echo.
echo The libraries were installed, but Windows could not load them:
echo.
".venv\Scripts\python.exe" -c "import flask, cv2, numpy, PIL, pymupdf"
echo.
echo If the message above says "DLL load failed", install the Microsoft
echo Visual C++ Redistributable from https://aka.ms/vs/17/release/vc_redist.x64.exe
echo and run this file again.
echo If it says "Application Control policy", the Windows feature
echo "Smart App Control" is blocking the app on this computer.
echo.
pause
exit /b 1

:failed
echo.
echo Setup did not finish. Check your internet connection and run this file again.
echo If it keeps failing, delete the ".venv" folder next to this file and try once more.
echo.
pause
exit /b 1

:bad_folder
echo.
echo This folder cannot be used where it is. It may be on a network location.
echo Copy the whole "handwriting-app" folder onto this computer, for example
echo into Downloads, and run this file from there.
echo.
pause
exit /b 1
