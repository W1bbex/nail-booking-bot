@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ===================================================
echo [i] Zapusk testov pytest...
echo ===================================================
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo [!] Virtualenv .venv not found. Run run.bat first.
    pause
    exit /b 1
)
call "%~dp0.venv\Scripts\python.exe" -u -m pytest -v
echo.
pause
