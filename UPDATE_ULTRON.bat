@echo off
title ULTRON // 1-CLICK CLOUD & GITHUB UPDATE
cd /d "%~dp0"

echo =======================================================
echo   ULTRON 1-CLICK UPDATE (GitHub + Auto Cloud Deploy)
echo =======================================================
echo.

git status -s
echo.
set /p COMMIT_MSG="Update note (press Enter for 'update: sync latest ULTRON'): "
if "%COMMIT_MSG%"=="" set COMMIT_MSG=update: sync latest ULTRON

git add -A
git commit -m "%COMMIT_MSG%"
git push origin main

if %ERRORLEVEL%==0 (
    echo.
    echo [SUCCESS] Pushed to GitHub! Cloud deployment will update automatically.
) else (
    echo.
    echo [INFO] Push finished with exit code %ERRORLEVEL%. Check status above.
)
pause
