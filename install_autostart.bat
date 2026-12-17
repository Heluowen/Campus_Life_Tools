@echo off
setlocal EnableExtensions
chcp 65001 >nul 2>&1
cd /d "%~dp0"

echo ============================================
echo   Campus Life Monitor - Install AutoStart
echo ============================================
echo.

REM Auto-detect pythonw.exe WITH required deps (httpx + dotenv)
set "PYW="
if exist "%~dp0.venv\Scripts\pythonw.exe" set "PYW=%~dp0.venv\Scripts\pythonw.exe"
if not defined PYW if exist "%~dp0venv\Scripts\pythonw.exe" set "PYW=%~dp0venv\Scripts\pythonw.exe"
if not defined PYW if defined PYTHONW_EXE set "PYW=%PYTHONW_EXE%"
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

set "PROJ_DIR=%~dp0"
if "%PROJ_DIR:~-1%"=="\" set "PROJ_DIR=%PROJ_DIR:~0,-1%"
set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "VBS_FILE=%STARTUP_DIR%\CampusLifeMonitor_AutoStart.vbs"

echo [INFO] Python:  "%PYW%"
echo [INFO] Project: "%PROJ_DIR%"
echo [INFO] Script:  "%VBS_FILE%"
echo.

REM Generate a silent VBScript launcher in the current user's Startup folder (no admin rights required)
> "%VBS_FILE%" (
    echo Set WshShell = CreateObject^("WScript.Shell"^)
    echo WshShell.CurrentDirectory = "%PROJ_DIR%"
    echo WshShell.Run """%PYW%"" ""%PROJ_DIR%\web\server.py"" --port 8877", 0, False
    echo WshShell.Run """%PYW%"" ""%PROJ_DIR%\keep_alive.py"" --interval 600 --log-file ""%PROJ_DIR%\keepalive.log""", 0, False
    echo WshShell.Run """%PYW%"" ""%PROJ_DIR%\tray.py"" --port 8877", 0, False
)

if not exist "%VBS_FILE%" (
    echo [ERROR] Failed to write Startup script.
    if not defined NO_PAUSE pause
    exit /b 1
)

echo [OK] Installed Windows logon AutoStart (no admin, zero console window):
echo      1. Local Web panel (http://127.0.0.1:8877)
echo      2. Keepalive daemon (keepalive.log)
echo      3. System tray icon (tray.py)
echo.
echo To uninstall, double-click uninstall_autostart.bat.
if not defined NO_PAUSE pause
exit /b 0

:try_py
if defined PYW exit /b 0
set "CAND=%~1"
"%CAND:pythonw.exe=python.exe%" -c "import httpx, dotenv" >nul 2>&1
if not errorlevel 1 set "PYW=%~1"
exit /b 0
