@echo off
rem ============================================================
rem  start_service.bat - 启动服务（监听 127.0.0.1:18765）
rem  1) 若 src\voice_service\config.json 不存在，从示例创建并提示填写
rem  2) 探测 evoice(18000) 与本地模型(8080)，绕过系统代理
rem  3) 后台启动 voice_service.server（PYTHONPATH=src）并轮询 /health
rem ============================================================

setlocal

for %%I in ("%~dp0..") do set "ROOT=%%~fI"
cd /d "%ROOT%"

rem ---- 1) 配置文件不存在时从示例创建并提示填写口令 ----
if not exist "src\voice_service\config.json" (
    if not exist "src\voice_service\config.example.json" (
        echo [错误] 缺少 src\voice_service\config.example.json，无法生成配置。
        exit /b 1
    )
    copy "src\voice_service\config.example.json" "src\voice_service\config.json" >nul
    echo 已从示例创建 src\voice_service\config.json
    echo 请打开该文件填写 evoice 密码后重新运行本脚本。
    exit /b 1
)

rem ---- 2) 探测 evoice(18000) 与本地模型(8080)，绕过系统代理 ----
rem 探测 evoice 端口 18000
curl --noproxy "*" -s -m 2 http://127.0.0.1:18000 >nul 2>&1
if errorlevel 1 (
    echo [警告] evoice 端口 18000 未响应，部分功能将不可用。
) else (
    echo evoice 端口 18000 在线。
)

rem 探测本地模型端口 8080
curl --noproxy "*" -s -m 2 http://127.0.0.1:8080 >nul 2>&1
if errorlevel 1 (
    echo [警告] 本地模型端口 8080 未响应，部分功能将不可用。
) else (
    echo 本地模型端口 8080 在线。
)

rem ---- 3) 后台启动 voice_service.server 并轮询 /health ----
set "PYTHONPATH=%ROOT%\src"
start "voice_service" /min "%ROOT%\.venv-voice\Scripts\python.exe" -m voice_service.server

rem 轮询健康检查（最多 10 次，每次 1 秒）
for /L %%i in (1,1,10) do (
    curl --noproxy "*" -s -m 2 http://127.0.0.1:18765/health >nul 2>&1
    if not errorlevel 1 (
        echo 服务就绪: http://127.0.0.1:18765
        exit /b 0
    )
    timeout /t 1 /nobreak >nul
)

echo [错误] 服务在 10 秒内未就绪：http://127.0.0.1:18765/health 无响应。
exit /b 1
