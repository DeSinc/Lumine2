@echo off
setlocal
cd /d "%~dp0"

echo ==================================================
echo   Lumine 2 (12 GB+ GPU) - Zero-Setup Control Panel
echo ==================================================
echo.

REM 1. Check WSL2 availability
where wsl.exe >nul 2>&1
if errorlevel 1 (
    echo [ERROR] WSL2 is not installed on this PC.
    echo Run this in an Administrator PowerShell, then reboot and run Start-Lumine2.bat again:
    echo   wsl --install -d Ubuntu-24.04
    echo.
    pause
    exit /b 1
)

wsl.exe -e true >nul 2>&1
if errorlevel 1 (
    echo [Setup 1/3] No WSL2 Linux distribution is ready yet.
    echo Installing Ubuntu-24.04 via WSL2 ^(may prompt for Administrator permission^)...
    wsl.exe --install -d Ubuntu-24.04
    echo.
    echo Once Ubuntu finishes installing ^(and after rebooting if prompted^),
    echo open Ubuntu once to create your Linux username, then double-click Start-Lumine2.bat again.
    pause
    exit /b 0
)

REM 2. Auto-install Windows Client venv (includes standalone Python 3.13)
set "CLIENT_PY=%~dp0client\.venv\Scripts\python.exe"
if not exist "%CLIENT_PY%" (
    echo [Setup 2/3] Installing Windows Client environment ^(first run only^)...
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0client\install.ps1"
    if errorlevel 1 (
        echo.
        echo [ERROR] Client installation failed. Press any key to exit.
        pause >nul
        exit /b 1
    )
)

REM 3. Auto-install WSL2 Server venv if missing
if not exist "%~dp0server\.venv\pyvenv.cfg" (
    echo [Setup 3/3] Installing WSL2 GPU Server environment ^(first run only, takes a few minutes^)...
    wsl.exe --cd "%~dp0." -e bash -lc "bash server/install_ampere.sh"
    if errorlevel 1 (
        echo.
        echo [WARNING] Server auto-install returned an error. You can retry it from the Web UI.
    )
)

echo.
echo Starting Lumine 2 Web Control Panel on http://127.0.0.1:7860 ...
echo Keep this window open while using the Control Panel ^(Ctrl+C stops everything^).
echo.

if exist "%CLIENT_PY%" (
    "%CLIENT_PY%" "%~dp0launcher\app.py" %*
) else (
    python "%~dp0launcher\app.py" %*
)

set "EXIT_CODE=%errorlevel%"
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] Control Panel exited with code %EXIT_CODE%.
    pause
)

endlocal
