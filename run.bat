@echo off
setlocal
cd /d "%~dp0"

:: Force UTF-8 encoding for Python and console
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
chcp 65001 >nul 2>nul

set "VENV_DIR=%~dp0.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "DEPS_STAMP=%VENV_DIR%\.deps_installed"

if exist "%VENV_PY%" (
    "%VENV_PY%" -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
    if errorlevel 1 (
        echo Existing virtual environment uses outdated Python. Recreating .venv with Python 3.11+...
        rmdir /s /q "%VENV_DIR%"
    )
)

if exist "%VENV_PY%" if exist "%DEPS_STAMP%" (
    "%VENV_PY%" -c "import hashlib,pathlib,sys; h=hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest(); sys.exit(0 if pathlib.Path(sys.argv[2]).read_text(encoding='utf-8').strip()==h else 1)" "%~dp0requirements.txt" "%DEPS_STAMP%" >nul 2>nul
    if not errorlevel 1 goto :RUN
)
if exist "%VENV_PY%" goto :INSTALL_DEPS

echo Preparing Python environment, please wait...

set "PY_CMD="
for %%P in ("py -3.12" "py -3.11" "py -3" "python") do (
    if not defined PY_CMD (
        %%~P -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
        if not errorlevel 1 set "PY_CMD=%%~P"
    )
)
if defined PY_CMD goto :VENV

echo [ERROR] Python 3.11+ was not found on this computer.
echo Please download and install Python 3.11+ from: https://www.python.org
echo IMPORTANT: Check the box "Add Python to PATH" during installation!
echo.
pause
exit /b 1

:VENV
echo Creating virtual environment (.venv)...
%PY_CMD% -m venv "%VENV_DIR%"
if errorlevel 1 (
    echo [ERROR] Could not create virtual environment.
    pause
    exit /b 1
)

:INSTALL_DEPS
echo Installing dependencies from requirements.txt...
"%VENV_PY%" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 (
    echo [ERROR] Could not install dependencies. Check your internet connection.
    pause
    exit /b 1
)
"%VENV_PY%" -c "import hashlib,pathlib,sys; pathlib.Path(sys.argv[2]).write_text(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest(), encoding='utf-8')" "%~dp0requirements.txt" "%DEPS_STAMP%"
if errorlevel 1 >"%DEPS_STAMP%" echo ok

:RUN
"%VENV_PY%" -u "%~dp0launcher.py"
if errorlevel 1 (
    pause
    exit /b 1
)
