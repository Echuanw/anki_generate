@echo off
chcp 65001 >nul 2>&1
rem ============================================================
rem  voice_install_addon.bat - check local env + install Anki add-on (Junction)
rem  1) Check uv (PATH or common install dirs); exit with error if missing
rem  2) Check .venv; create it with "uv venv --python 3.12" if missing
rem  3) Check packages from requirements.txt; install with uv pip install if missing
rem  4) Link src\anki_addon to Anki addons21 as a Junction (skip if it exists)
rem  5) Tell the user to restart Anki
rem ============================================================

setlocal
set "PYTHONIOENCODING=utf-8"

rem ---- locate project root (parent folder of this script) ----
for %%I in ("%~dp0..") do set "ROOT=%%~fI"

set "SRC=%ROOT%\src\anki_addon"
set "DST=%APPDATA%\Anki2\addons21\anki_voice"
set "VENV=%ROOT%\.venv"
set "VPY=%VENV%\Scripts\python.exe"
set "REQ=%ROOT%\src\voice_service\requirements.txt"

rem ---- 1) check uv ----
set "UV="
for /f "delims=" %%U in ('where uv 2^>nul') do if not defined UV set "UV=%%U"
if not defined UV if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV=%USERPROFILE%\.local\bin\uv.exe"
if not defined UV if exist "%LOCALAPPDATA%\Programs\Python\Python312\Scripts\uv.exe" set "UV=%LOCALAPPDATA%\Programs\Python\Python312\Scripts\uv.exe"
if not defined UV if exist "%USERPROFILE%\.cargo\bin\uv.exe" set "UV=%USERPROFILE%\.cargo\bin\uv.exe"
if not defined UV (
    echo [ERROR] uv not found; cannot create or maintain the virtual env.
    echo         Install uv first ^(e.g. winget install astral-sh.uv or pip install uv^), then run this script again.
    exit /b 1
)
echo [1/4] uv found: %UV%

rem ---- 2) check .venv ----
if exist "%VPY%" (
    echo [2/4] virtual env exists: %VENV%
) else (
    echo [2/4] virtual env not found, creating: %VENV%
    "%UV%" venv --python 3.12 "%VENV%"
    if errorlevel 1 (
        echo [ERROR] failed to create the virtual env; make sure Python 3.12 is available.
        exit /b 1
    )
    if not exist "%VPY%" (
        echo [ERROR] interpreter not found after creating the virtual env: %VPY%
        exit /b 1
    )
    echo Virtual env created.
)

rem ---- 3) check packages listed in requirements.txt (import check per package) ----
echo [3/4] checking packages...
set "PYCHK=import importlib.util as u, sys, re, pathlib; lines = [l.split('#')[0].strip() for l in pathlib.Path(sys.argv[1]).read_text(encoding='utf-8').splitlines()]; names = [re.split(r'[<>=!~;\[\] ]', l)[0].replace('-', '_').lower() for l in lines if l]; miss = [n for n in names if u.find_spec(n) is None]; print('missing: ' + ' '.join(miss) if miss else 'all deps ok'); sys.exit(1 if miss else 0)"
"%VPY%" -c "%PYCHK%" "%REQ%"
if not errorlevel 1 goto :deps_ok
echo Some packages are missing, installing: %REQ%
"%UV%" pip install --python "%VPY%" -r "%REQ%"
if errorlevel 1 (
    echo [ERROR] package install failed; check the network or requirements.txt.
    exit /b 1
)
"%VPY%" -c "%PYCHK%" "%REQ%"
if errorlevel 1 (
    echo [ERROR] packages still missing after install; check the virtual env manually: %VENV%
    exit /b 1
)
:deps_ok
rem sync locked deps from pyproject.toml (card build + voice scoring share one .venv)
"%UV%" sync --project "%ROOT%" --python "%VPY%" >nul
if errorlevel 1 (
    echo [WARN] uv sync failed; card build deps may be missing ^(retry later or run uv sync^).
)
echo [3/4] all packages are ready.

rem ---- 4) make sure the parent folder exists ----
if not exist "%APPDATA%\Anki2\addons21" (
    mkdir "%APPDATA%\Anki2\addons21" >nul 2>nul
)

rem ---- 4) idempotent: skip if the link already exists ----
if exist "%DST%" (
    echo [4/4] target already exists, skip creating: %DST%
    echo Restart Anki to apply.
    exit /b 0
)

rem ---- 4) create the Junction ----
mklink /J "%DST%" "%SRC%"
if errorlevel 1 (
    echo [ERROR] failed to create the Junction
    exit /b 1
)

echo [4/4] link created: %DST% -^> %SRC%
echo Restart Anki to apply.
exit /b 0
