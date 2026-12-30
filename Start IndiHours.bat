@echo off
rem Double-click to start IndiHours and open it in the browser.
rem Close this window when you're done to stop the app.
title IndiHours
cd /d "%~dp0"

set "PY=python"
where python >nul 2>nul || set "PY=py -3"

%PY% -c "import flask" >nul 2>nul
if errorlevel 1 (
    echo Installing Flask, one time only...
    %PY% -m pip install -r requirements.txt
)

%PY% app.py --open
if errorlevel 1 pause
