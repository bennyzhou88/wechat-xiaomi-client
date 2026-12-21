@echo off
rem WeChat client launcher. Keep this file ASCII only: cmd misreads Chinese text in .bat files.
setlocal
cd /d "%~dp0"

if not exist run.py (
    echo Please extract the whole zip file to a folder first, then open this file there.
    pause
    exit /b 1
)

set "PY=python"
python --version >nul 2>&1
if errorlevel 1 set "PY=py -3"
%PY% --version >nul 2>&1
if not errorlevel 1 goto run

rem Python comes with the package made by the master (new_client.py); install it for this user only.
set "PYHOME=%LocalAppData%\Programs\Python\Python314\python.exe"
if not exist "%PYHOME%" if exist python-3.14.11-amd64.exe (
    echo Installing Python, please wait...
    start "" /wait python-3.14.11-amd64.exe /passive InstallAllUsers=0 PrependPath=1 Include_test=0
)
set PY="%PYHOME%"
%PY% --version >nul 2>&1
if errorlevel 1 (
    echo Python was not found.
    echo Please install Python 3.14.11 from https://www.python.org/downloads/release/python-31411/
    echo and tick "Add Python to PATH" during setup, then double-click this file again.
    pause
    exit /b 1
)

:run
%PY% run.py %*
if errorlevel 1 pause