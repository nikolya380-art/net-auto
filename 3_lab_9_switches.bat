@echo off
chcp 65001 > nul
cd /d "%~dp0"
echo === Lab 3: 9 Switches (6 Vendors) + Report ===
py engine.py --mode lab
echo.
echo Opening report.html...
start "" "%~dp0report.html"
pause
