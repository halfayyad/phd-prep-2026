@echo off
setlocal
title LaTeX to Handwriting
cd /d "%~dp0"

if exist "requirements.txt" goto find_python
echo.
echo This file must stay inside the "handwriting-app" folder.
echo If you opened it from inside a ZIP file, extract the ZIP first
echo (right-click the ZIP, choose "Extract All"), then run it from the extracted folder.
echo.
pause
exit /b 1

:find_python
rem Look for Python 3.11 or newer: the "py" launcher first, then "python".
set "PY="
py -3 -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>nul
if not errorlevel 1 set "PY=py -3"
if defined PY goto have_python
python -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>nul
if not errorlevel 1 set "PY=python"
if defined PY goto have_python

echo.
echo Python 3.11 or newer was not found on this computer.
echo.
echo 1. Download it from https://www.python.org/downloads/windows/
echo 2. In the installer, tick "Add python.exe to PATH", then choose Install Now.
echo 3. Run this file again.
echo.
pause
exit /b 1

:have_python
if exist ".venv\Scripts\python.exe" goto install
echo Setting up for the first time. This needs an internet connection
echo and takes a few minutes...
echo.
%PY% -m venv .venv
if errorlevel 1 goto failed

:install
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 goto failed

echo.
".venv\Scripts\python.exe" app.py --open
echo.
echo The app has stopped.
pause
exit /b 0

:failed
echo.
echo Setup did not finish. Check your internet connection and run this file again.
echo If it keeps failing, delete the ".venv" folder next to this file and try once more.
echo.
pause
exit /b 1
