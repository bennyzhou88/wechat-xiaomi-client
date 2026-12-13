@echo off
rem WeChat client launcher. Keep this file ASCII only: cmd misreads Chinese text in .bat files.
setlocal
cd /d "%~dp0"

set "PY=python"
python --version >nul 2>&1
if errorlevel 1 set "PY=py -3"
%PY% --version >nul 2>&1
if errorlevel 1 (
    echo Python was not found.
    echo Please install Python 3.14.11 from https://www.python.org/downloads/release/python-31411/
    echo and tick "Add Python to PATH" during setup, then double-click this file again.
    pause
    exit /b 1
)

%PY% run.py %*
if errorlevel 1 pause