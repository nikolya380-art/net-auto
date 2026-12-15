@echo off
chcp 65001 > nul
cd /d "%~dp0"
set "PATH=C:\Program Files\Docker\Docker\resources\bin;%PATH%"
echo === NET-AUTO Docker Run ===
docker compose up --abort-on-container-exit
echo.
pause
