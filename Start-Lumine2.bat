@echo off
setlocal
cd /d "%~dp0"

echo ==================================================
echo   Lumine 2 (12 GB+ GPU) - Native Windows Launcher
echo ==================================================
echo.

REM 1. Auto-install Windows Client venv (includes standalone Python 3.13)
set "CLIENT_PY=%~dp0client\.venv\Scripts\python.exe"
if not exist "%CLIENT_PY%" (
    echo [Setup 1/2] Installing Windows Client environment ^(first run only^)...
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0client\install.ps1"
    if errorlevel 1 (
        echo.
        echo [ERROR] Client installation failed. Press any key to exit.
        pause >nul
        exit /b 1
    )
)

REM 2. Auto-install Native Windows Server venv (zero WSL2 / zero CUDA Toolkit)
set "SERVER_PY=%~dp0server\.venv-windows\Scripts\python.exe"
if not exist "%SERVER_PY%" (
    echo [Setup 2/2] Installing Native Windows GPU Server environment ^(first run only, takes a few minutes^)...
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0server\install_windows.ps1"
    if errorlevel 1 (
        echo.
        echo [WARNING] Server auto-install returned an error. You can retry it from the Web UI.
    )
)

echo.
echo Starting Lumine 2 Control Panel on http://127.0.0.1:7860 ...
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
