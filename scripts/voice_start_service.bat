@echo off
chcp 65001 >nul 2>&1
rem ============================================================
rem  voice_start_service.bat - start the scoring service (127.0.0.1:18765)
rem  1) If config\config-voice.json is missing, copy it from the example and stop
rem     (service code lives in src\voice_service)
rem  2) Probe evoice and the LLM: try the local default URL first, then the URL
rem     from config\config-voice.json; warn only if both fail
rem  3) Start voice_service.server in the background (PYTHONPATH=src) and poll /health
rem ============================================================

setlocal
set "PYTHONIOENCODING=utf-8"

for %%I in ("%~dp0..") do set "ROOT=%%~fI"
cd /d "%ROOT%"

rem ---- 1) create config from example if missing, then ask user to fill in the password ----
if not exist "config\config-voice.json" (
    if not exist "config\config-voice.example.json" (
        echo [ERROR] missing config\config-voice.example.json; cannot create the config.
        exit /b 1
    )
    copy "config\config-voice.example.json" "config\config-voice.json" >nul
    echo Created config\config-voice.json from the example.
    echo Open that file, fill in the evoice password, then run this script again.
    exit /b 1
)

rem ---- read URLs and key from config (relative paths have no spaces, avoids quoting issues) ----
set "EVOICE_URL="
set "LLM_URL="
set "LLM_KEY="
for /f "usebackq delims=" %%u in (`.venv\Scripts\python.exe -c "import json;c=json.load(open('config/config-voice.json',encoding='utf-8'));print(c.get('evoice_url','').rstrip('/'))"`) do set "EVOICE_URL=%%u"
for /f "usebackq delims=" %%u in (`.venv\Scripts\python.exe -c "import json;c=json.load(open('config/config-voice.json',encoding='utf-8'));print(c.get('llm_base_url','').rstrip('/'))"`) do set "LLM_URL=%%u"
for /f "usebackq delims=" %%u in (`.venv\Scripts\python.exe -c "import json;c=json.load(open('config/config-voice.json',encoding='utf-8'));print(c.get('llm_api_key',''))"`) do set "LLM_KEY=%%u"

rem ---- 2) probe evoice: local 18000 first, then the configured URL (bypass system proxy) ----
curl --noproxy "*" -f -s -m 2 http://127.0.0.1:18000/ >nul 2>&1
if not errorlevel 1 (
    echo evoice local 18000 is online.
    goto :evoice_checked
)
echo evoice local 18000 not responding, probing configured URL: %EVOICE_URL%
if not defined EVOICE_URL goto :evoice_fail
curl --noproxy "*" -f -s -m 10 "%EVOICE_URL%/" >nul 2>&1
if not errorlevel 1 (
    echo evoice configured URL %EVOICE_URL% is online.
    goto :evoice_checked
)
:evoice_fail
echo [WARN] evoice not responding at local 18000 or %EVOICE_URL%; transcription will not work.
:evoice_checked

rem ---- 2b) probe LLM: local 8080 first, then the configured URL (bypass system proxy) ----
curl --noproxy "*" -f -s -m 2 http://127.0.0.1:8080/ >nul 2>&1
if not errorlevel 1 (
    echo local LLM 8080 is online.
    goto :llm_checked
)
echo local LLM 8080 not responding, probing configured URL: %LLM_URL%
if not defined LLM_URL goto :llm_fail
curl --noproxy "*" -f -s -m 10 -H "Authorization: Bearer %LLM_KEY%" "%LLM_URL%/models" >nul 2>&1
if not errorlevel 1 (
    echo LLM configured URL %LLM_URL% is online.
    goto :llm_checked
)
:llm_fail
echo [WARN] LLM not responding at local 8080 or %LLM_URL%; semantic scoring will be skipped.
:llm_checked

rem ---- 3) start voice_service.server in the background and poll /health ----
set "PYTHONPATH=%ROOT%\src"
start "voice_service" /min "%ROOT%\.venv\Scripts\python.exe" -m voice_service.server

rem poll /health up to 10 times, 1 second apart (/health probes remote deps, so timeout is 8s)
for /L %%i in (1,1,10) do (
    curl --noproxy "*" -s -m 8 http://127.0.0.1:18765/health >nul 2>&1
    if not errorlevel 1 (
        echo Service ready: http://127.0.0.1:18765
        exit /b 0
    )
    ping -n 2 127.0.0.1 >nul
)

echo [ERROR] service not ready after 10 polls: no response from http://127.0.0.1:18765/health.
exit /b 1
