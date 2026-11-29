@echo off
setlocal
cd /d "%~dp0"
title Molecule
where py >nul 2>nul && (set "PY=py") || (set "PY=python")
%PY% --version >nul 2>nul
if errorlevel 1 (
  echo Python 3.10 or newer is required. Install it from https://www.python.org/downloads/ and run this again.
  pause
  exit /b 1
)
if not exist ".deps-installed" (
  echo Installing the Video Finder dependencies once...
  %PY% -m pip install -r requirements.txt
  if errorlevel 1 (
    echo The optional dependencies could not be installed. Molecule still runs; only the Video Finder needs them.
  ) else (
    echo installed> .deps-installed
  )
)
echo.
echo When it says "listening", open http://127.0.0.1:8091 in your browser.
echo Sign in as "owner" with the library password you choose below.
echo.
%PY% server.py
pause
