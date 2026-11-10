@echo off
chcp 65001 >nul
cd /d "%~dp0"
"CardParser\python\python.exe" -s -B run_public.py PlanningPanel %*
pause
