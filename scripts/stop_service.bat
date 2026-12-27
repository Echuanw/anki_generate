@echo off
rem ============================================================
rem  stop_service.bat - 停止占用 18765 端口的服务进程
rem  1) 按端口查找监听进程 PID
rem  2) 按 PID 终止进程（Stop-Process -Force）
rem  3) 若未找到进程则提示并退出
rem ============================================================

setlocal

rem ---- 1) 按端口查找监听进程 PID ----
for /f "tokens=5" %%P in ('netstat -aon ^| findstr ":18765" ^| findstr "LISTENING"') do (
    set "PID=%%P"
    goto :found
)

echo [提示] 端口 18765 无监听进程，服务可能未运行。
exit /b 0

:found
rem ---- 2) 按 PID 终止进程 ----
echo 正在停止进程 PID=%PID% ...
powershell -NoProfile -Command "Stop-Process -Id %PID% -Force"
if errorlevel 1 (
    echo [错误] 停止进程 PID=%PID% 失败
    exit /b 1
)

echo 服务已停止。
exit /b 0