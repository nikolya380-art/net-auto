@echo off
cd /d "%~dp0"
start "" pyw gui.py
if errorlevel 1 py gui.py
