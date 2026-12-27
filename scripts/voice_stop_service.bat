@echo off
chcp 65001 >nul 2>&1
rem ============================================================
rem  voice_stop_service.bat - stop the service process on port 18765
rem  1) Find the PID that is listening on port 18765
rem  2) Kill that PID only (Stop-Process -Force)
rem  3) Print a notice and exit if nothing is listening
rem ============================================================

setlocal
set "PYTHONIOENCODING=utf-8"

rem ---- 1) find the PID listening on port 18765 ----
for /f "tokens=5" %%P in ('netstat -aon ^| findstr ":18765" ^| findstr "LISTENING"') do (
    set "PID=%%P"
    goto :found
)

echo [INFO] nothing is listening on port 18765; the service may not be running.
exit /b 0

:found
rem ---- 2) kill the process by PID ----
echo Stopping process PID=%PID% ...
powershell -NoProfile -Command "Stop-Process -Id %PID% -Force"
if errorlevel 1 (
    echo [ERROR] failed to stop process PID=%PID%
    exit /b 1
)

echo Service stopped.
exit /b 0
