@echo off
rem ============================================================
rem  install_addon.bat - 本地运行环境校验 + 安装 Anki 插件（Junction 方式）
rem  1) 检查 uv 是否可用（PATH 或常见安装目录）；缺失则报错退出
rem  2) 检查 .venv-voice 是否存在；缺失则 uv venv --python 3.12 创建
rem  3) 检查 requirements.txt 依赖是否齐全；缺失则 uv pip install 安装并复验
rem  4) 将 src\anki_addon\ 目录以 Junction 链接到 Anki addons21（已存在则跳过，幂等）
rem  5) 完成后提示重启 Anki 生效
rem ============================================================

setlocal

rem ---- 定位项目根目录 ----
for %%I in ("%~dp0..") do set "ROOT=%%~fI"

set "SRC=%ROOT%\src\anki_addon"
set "DST=%APPDATA%\Anki2\addons21\anki_voice"
set "VENV=%ROOT%\.venv-voice"
set "VPY=%VENV%\Scripts\python.exe"
set "REQ=%ROOT%\src\voice_service\requirements.txt"

rem ---- 1) 检查 uv ----
set "UV="
for /f "delims=" %%U in ('where uv 2^>nul') do if not defined UV set "UV=%%U"
if not defined UV if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV=%USERPROFILE%\.local\bin\uv.exe"
if not defined UV if exist "%LOCALAPPDATA%\Programs\Python\Python312\Scripts\uv.exe" set "UV=%LOCALAPPDATA%\Programs\Python\Python312\Scripts\uv.exe"
if not defined UV if exist "%USERPROFILE%\.cargo\bin\uv.exe" set "UV=%USERPROFILE%\.cargo\bin\uv.exe"
if not defined UV (
    echo [错误] 未找到 uv，无法创建或维护虚拟环境。
    echo        请先安装 uv（如 winget install astral-sh.uv 或 pip install uv），再重新运行本脚本。
    exit /b 1
)
echo [1/4] uv 可用: %UV%

rem ---- 2) 检查 .venv-voice ----
if exist "%VPY%" (
    echo [2/4] 虚拟环境已存在: %VENV%
) else (
    echo [2/4] 未找到虚拟环境，正在创建: %VENV%
    "%UV%" venv --python 3.12 "%VENV%"
    if errorlevel 1 (
        echo [错误] 创建虚拟环境失败：请确认已安装 Python 3.12（或 uv 可自动下载）。
        exit /b 1
    )
    if not exist "%VPY%" (
        echo [错误] 虚拟环境创建后仍未找到解释器: %VPY%
        exit /b 1
    )
    echo 虚拟环境创建完成。
)

rem ---- 3) 检查依赖包（对照 requirements.txt 逐包 import 校验） ----
echo [3/4] 检查依赖包...
set "PYCHK=import importlib.util as u, sys, re, pathlib; lines = [l.split('#')[0].strip() for l in pathlib.Path(sys.argv[1]).read_text(encoding='utf-8').splitlines()]; names = [re.split(r'[<>=!~;\[\] ]', l)[0].replace('-', '_').lower() for l in lines if l]; miss = [n for n in names if u.find_spec(n) is None]; print('missing: ' + ' '.join(miss) if miss else 'all deps ok'); sys.exit(1 if miss else 0)"
"%VPY%" -c "%PYCHK%" "%REQ%"
if not errorlevel 1 goto :deps_ok
echo 依赖不齐全，正在安装: %REQ%
"%UV%" pip install --python "%VPY%" -r "%REQ%"
if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络或 requirements.txt。
    exit /b 1
)
"%VPY%" -c "%PYCHK%" "%REQ%"
if errorlevel 1 (
    echo [错误] 依赖安装后复验仍缺失，请手动检查虚拟环境: %VENV%
    exit /b 1
)
:deps_ok
echo [3/4] 依赖包齐全。

rem ---- 4) 确保目标父目录存在 ----
if not exist "%APPDATA%\Anki2\addons21" (
    mkdir "%APPDATA%\Anki2\addons21" >nul 2>nul
)

rem ---- 4) 幂等：链接已存在则跳过 ----
if exist "%DST%" (
    echo [4/4] 目标已存在，跳过创建: %DST%
    echo 请重启 Anki 生效。
    exit /b 0
)

rem ---- 4) 创建 Junction ----
mklink /J "%DST%" "%SRC%"
if errorlevel 1 (
    echo [错误] 创建 Junction 失败
    exit /b 1
)

echo [4/4] 已创建链接: %DST% -^> %SRC%
echo 请重启 Anki 生效。
exit /b 0
