@echo off
setlocal
cd /d "%~dp0"

:: Request Administrator privileges if not already elevated
net session >nul 2>&1
if %errorLevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

:: Locate a working Python 3 installation (handles both 'python' on PATH and 'py' launcher)
set "PY_CMD="
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if %errorLevel% equ 0 (
    set "PY_CMD=python"
) else (
    py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
    if %errorLevel% equ 0 (
        set "PY_CMD=py -3"
    )
)

if not defined PY_CMD (
    echo [ERROR] Python 3.10+ was not found on this PC.
    echo Please install Python 3.10 or newer from https://www.python.org/downloads/
    echo ^(Check "Add python.exe to PATH" during installation^).
    echo.
    pause
    exit /b 1
)

:: Auto-install required packages on first run if missing
%PY_CMD% -c "import mss, PIL, win32gui, tkinter" >nul 2>&1
if %errorLevel% neq 0 (
    echo [Setup] Installing required Python packages from requirements.txt...
    %PY_CMD% -m pip install -r "%~dp0requirements.txt"
    if %errorLevel% neq 0 (
        echo.
        echo [ERROR] Failed to install dependencies. Check your internet connection or Python installation.
        pause
        exit /b 1
    )
)

echo Launching BrickByBrick...
%PY_CMD% "%~dp0coc_bot.py"
if %errorLevel% neq 0 (
    echo.
    echo [ERROR] Bot exited with code %errorLevel%.
    pause
)
