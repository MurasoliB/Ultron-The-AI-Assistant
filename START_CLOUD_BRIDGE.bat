@echo off
title ULTRON // FLOATING CLOUD EYE + LITE BRIDGE
cd /d "%~dp0"

echo =======================================================
echo   ULTRON CLOUD FLOATING EYE + LITE BRIDGE (~30 MB RAM)
echo   - Hold Left-Click on the Eye to Speak (Push-to-Talk)
echo   - Drag to move position
echo =======================================================

where git >nul 2>&1
if %ERRORLEVEL%==0 (
    echo Checking for updates...
    git pull --ff-only >nul 2>&1
)

if exist "venv\Scripts\pythonw.exe" (
    start "" "venv\Scripts\pythonw.exe" cloud_mic.py %*
) else if exist "venv\Scripts\python.exe" (
    start "" "venv\Scripts\python.exe" cloud_mic.py %*
) else (
    python cloud_mic.py %*
)
