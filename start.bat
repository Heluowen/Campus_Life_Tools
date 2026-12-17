@echo off
setlocal EnableExtensions
chcp 65001 >nul 2>&1
cd /d "%~dp0"

echo ============================================
echo   Campus Life Monitor - One-Click Start
echo ============================================
echo.

REM Auto-detect Python interpreter WITH required deps (httpx + dotenv):
REM Priority: .venv -> venv -> PYTHONW_EXE -> first pythonw.exe in PATH that has httpx installed
set "PYW="
if exist "%~dp0.venv\Scripts\pythonw.exe" (
    set "PYW=%~dp0.venv\Scripts\pythonw.exe"
)
if not defined PYW if exist "%~dp0venv\Scripts\pythonw.exe" (
    set "PYW=%~dp0venv\Scripts\pythonw.exe"
)
if not defined PYW if defined PYTHONW_EXE (
    set "PYW=%PYTHONW_EXE%"
)
if not defined PYW (
    for /f "delims=" %%p in ('where pythonw.exe 2^>nul') do call :try_py "%%p"
)
if not defined PYW (
    for /f "delims=" %%p in ('where pythonw.exe 2^>nul') do (
        if not defined PYW set "PYW=%%p"
    )
)

if not defined PYW (
    echo [ERROR] pythonw.exe not found. Please create .venv or add Python to PATH.
    if not defined NO_PAUSE pause
    exit /b 1
)
echo [INFO] Python: "%PYW%"

REM Verify core dependency httpx before launching background pythonw processes
"%PYW:pythonw.exe=python.exe%" -c "import httpx, dotenv" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Selected Python lacks httpx/python-dotenv! Run: pip install -r requirements.txt
    if not defined NO_PAUSE pause
    exit /b 1
)

netstat -ano | findstr ":8877" | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [SKIP] Web panel already running: http://127.0.0.1:8877
) else (
    start "" "%PYW%" "%~dp0web\server.py" --port 8877
    echo [OK]   Web panel started: http://127.0.0.1:8877
)

REM keep_alive.py uses OS file lock for single-instance mutual exclusion
start "" "%PYW%" "%~dp0keep_alive.py" --interval 600 --log-file "%~dp0keepalive.log"
echo [OK]   Keepalive daemon launched (log: keepalive.log)

REM tray.py uses OS file lock for single-instance mutual exclusion
"%PYW:pythonw.exe=python.exe%" -c "import pystray, PIL" >nul 2>&1
if errorlevel 1 (
    echo [WARN] pystray/Pillow not installed; skipping system tray icon.
) else (
    start "" "%PYW%" "%~dp0tray.py" --port 8877
    echo [OK]   System tray icon launched: hover for balance, click for WebUI
)

ping -n 3 127.0.0.1 >nul
start "" http://127.0.0.1:8877

echo.
echo Done: Web panel, keepalive, and tray are running in the background.
echo Stop all: double-click stop.bat or use the tray menu.
echo View log: type keepalive.log
if not defined NO_PAUSE pause
exit /b 0

:try_py
if defined PYW exit /b 0
set "CAND=%~1"
"%CAND:pythonw.exe=python.exe%" -c "import httpx, dotenv" >nul 2>&1
if not errorlevel 1 set "PYW=%~1"
exit /b 0
