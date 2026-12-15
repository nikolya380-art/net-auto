@echo off
cd /d "%~dp0"
echo === 0. NET-AUTO Unit Tests ===
py -m unittest discover -s tests -v
echo.
pause
