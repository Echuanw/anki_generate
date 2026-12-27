@echo off
rem ============================================================
rem  install_addon.bat - 安装 Anki 插件（Junction 方式）
rem  1) 将 src\anki_addon\ 目录以 Junction 链接到 Anki addons21
rem  2) 已存在则跳过（幂等）
rem  3) 完成后提示重启 Anki 生效
rem ============================================================

setlocal

rem ---- 定位项目根目录 ----
for %%I in ("%~dp0..") do set "ROOT=%%~fI"

set "SRC=%ROOT%\src\anki_addon"
set "DST=%APPDATA%\Anki2\addons21\anki_voice"

rem ---- 1) 确保目标父目录存在 ----
if not exist "%APPDATA%\Anki2\addons21" (
    mkdir "%APPDATA%\Anki2\addons21" >nul 2>nul
)

rem ---- 2) 幂等：链接已存在则跳过 ----
if exist "%DST%" (
    echo [提示] 目标已存在，跳过创建: %DST%
    exit /b 0
)

rem ---- 3) 创建 Junction ----
mklink /J "%DST%" "%SRC%"
if errorlevel 1 (
    echo [错误] 创建 Junction 失败
    exit /b 1
)

echo 已创建链接: %DST% -^> %SRC%
echo 请重启 Anki 生效。
exit /b 0
