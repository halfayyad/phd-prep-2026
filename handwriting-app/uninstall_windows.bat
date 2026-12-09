@echo off
setlocal
title Remove LaTeX to Handwriting
cd /d "%~dp0" 2>nul || goto bad_folder

if exist "tools\windows_install.py" goto find_python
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
echo.
%PY% "tools\windows_install.py" --uninstall --no-pause
set "RC=%errorlevel%"
echo.
pause
exit /b %RC%

:bad_folder
echo.
echo This folder cannot be used where it is. It may be on a network location.
echo Copy the whole "handwriting-app" folder onto this computer, for example
echo into Downloads, and run this file from there.
echo.
pause
exit /b 1
