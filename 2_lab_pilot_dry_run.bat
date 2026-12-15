@echo off
chcp 65001 > nul
cd /d "%~dp0"
echo === Lab 2: Pilot 1-Switch Dry-Run + CLI Preview ===
py engine.py --template labs/lab1_pilot/template.yaml --inventory labs/lab1_pilot/inventory.yaml --dry-run --show-cli
echo.
pause
