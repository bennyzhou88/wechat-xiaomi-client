@echo off
rem Back up or restore WeChat keys on this PC. Keep this file ASCII only.
setlocal
cd /d "%~dp0"
set "PY=python"
python --version >nul 2>&1
if errorlevel 1 set "PY=py -3"
%PY% keys.py
pause
