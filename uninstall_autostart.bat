@echo off
setlocal
echo ============================================
echo   Campus Life Monitor - Uninstall AutoStart
echo ============================================
echo.

set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "VBS_FILE=%STARTUP_DIR%\CampusLifeMonitor_AutoStart.vbs"

if exist "%VBS_FILE%" (
    del /f /q "%VBS_FILE%" >nul 2>&1
    echo [OK] Removed: "%VBS_FILE%"
) else (
    echo [SKIP] Not found: "%VBS_FILE%"
)

schtasks /Delete /TN "CampusLifeMonitor_Panel" /F >nul 2>&1
schtasks /Delete /TN "CampusLifeMonitor_KeepAlive" /F >nul 2>&1

echo.
echo Done (running services are untouched; double-click stop.bat to stop them).
if not defined NO_PAUSE pause
