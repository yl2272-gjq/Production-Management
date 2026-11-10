@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONNOUSERSITE=1"
set "PYTHONDONTWRITEBYTECODE=1"
echo ============================================
echo   PlanningPanel controlled offline launcher
echo ============================================
if not exist "python\python.exe" (
    echo CNC_CONFIG/STARTUP: bundled python.exe missing. Restore the full offline package.
    exit /b 1
)
"python\python.exe" -s -B "launch.py" %*
exit /b %errorlevel%
