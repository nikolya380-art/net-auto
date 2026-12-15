@echo off
chcp 65001 > nul
cd /d "%~dp0"
echo === Lab 1 (FMEA): Template Validation Check ===
py engine.py --template labs/lab3_validation_error/template_bad.yaml --dry-run
echo.
echo [OK] Bad template blocked before connecting to switches.
pause
