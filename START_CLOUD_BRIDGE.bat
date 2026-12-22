@echo off
title ULTRON // LITE CLOUD BRIDGE
cd /d "%~dp0"

echo =======================================================
echo   ULTRON LITE LAPTOP BRIDGE (Zero AI / Low RAM Mode)
echo =======================================================

where git >nul 2>&1
if %ERRORLEVEL%==0 (
    echo Checking for updates...
    git pull --ff-only >nul 2>&1
)

if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" laptop_bridge.py %*
) else (
    python laptop_bridge.py %*
)
pause
