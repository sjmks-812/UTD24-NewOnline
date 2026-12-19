@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

echo.
echo   UTD24 Radar - starting local service
echo.

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [1/3] Creating Python virtual environment in .venv ...
    py -3 -m venv .venv 2>nul
    if errorlevel 1 (
        python -m venv .venv
    )
    if not exist "%PY%" (
        echo.
        echo [ERROR] Python 3.10+ was not found. Install it from https://www.python.org/downloads/
        echo         and tick "Add python.exe to PATH", then run start.bat again.
        pause
        exit /b 1
    )
)

"%PY%" -c "import fastapi, sqlalchemy, alembic, httpx, apscheduler, feedparser, yaml, uvicorn" >nul 2>nul
if errorlevel 1 (
    echo [2/3] Installing dependencies. First run may take a few minutes ...
    "%PY%" -m pip install --upgrade pip
    "%PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo [ERROR] Dependency installation failed. Check the network and try again.
        pause
        exit /b 1
    )
) else (
    echo [2/3] Dependencies already installed.
)

echo [3/3] Starting UTD24 Radar. Keep this window open; press Ctrl+C to stop.
echo       Data and logs stay inside the project data directory; nothing is stored in AppData.
set "UTD_OPEN_BROWSER=1"
"%PY%" -m app
if errorlevel 1 pause
endlocal
