@echo off
chcp 65001 > nul
cd /d "%~dp0"
echo === NET-AUTO + GNS3 Auto-Start ===
py engine.py --mode gns3 --gns3-autostart --show-cli
pause
