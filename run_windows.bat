@echo off
chcp 65001 > nul
cd /d "%~dp0"
echo === NET-AUTO v0.2 (Windows TCP Lab) ===
py engine.py --mode lab --show-cli
echo.
pause
