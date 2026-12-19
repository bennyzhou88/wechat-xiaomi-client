@echo off
rem Opens this computer's WeChat helper web page. Keep this file ASCII only.
rem webcache\port.txt holds the port in use (5800, or the next free one).
set "P=5800"
if exist "%~dp0webcache\port.txt" set /p P=<"%~dp0webcache\port.txt"
start "" "http://127.0.0.1:%P%/"
