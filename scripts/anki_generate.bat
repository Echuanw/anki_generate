@echo off
chcp 65001 >nul 2>&1
rem ===================================================================
rem  Daily one-click build for exam point cards (multi-source)
rem  Usage: double-click, or scripts\anki_generate.bat --dry-run / --force / --full
rem         scripts\anki_generate.bat --chapter [name] / --source [subject]
rem  Args are forwarded to build.py; after the run it opens report_all.txt only.
rem  apkg files are NOT opened automatically: import them manually in Anki,
rem  one batch at a time, to avoid multiple import dialogs / errors when
rem  several chapters update together. The build stops right after packaging.
rem  Card sources are configured in config/config-anki-generate.yaml under sources (one node per subject).
rem  Scheduled tasks: ANKI_AUTO=1 skips opening the report and exits immediately.
rem  The window closes automatically 2 seconds after the run ends.
rem  Snapshot is committed directly into snapshot.json after generation;
rem  there is no pending / bak file and no --confirm step.
rem ===================================================================
setlocal
rem ---- locate project root (parent folder of this script) ----
for %%I in ("%~dp0..") do set "ROOT=%%~fI"
cd /d "%ROOT%"
set "PYTHONIOENCODING=utf-8"
set "REPORT=%ROOT%\output\report_all.txt"
set "PKGLIST=%ROOT%\output\generated_packages.txt"

echo ============================================================
echo   Exam point cards - daily build (multi-source)
echo   Project dir: %CD%
echo ============================================================
echo.

where uv >nul 2>&1
if errorlevel 1 (
  echo [ERROR] uv not found; install uv and make sure it is on PATH.
  echo         See: https://docs.astral.sh/uv/
  set "RC=1"
  goto finish
)

rem  Remove the previous package list first, so stale results never linger.
if exist "%PKGLIST%" del /q "%PKGLIST%" >nul 2>&1

echo [1/2] Running: uv run python build.py %*
echo.
uv run python build.py %*
set "RC=%ERRORLEVEL%"
echo.
echo [2/2] Done, exit code: %RC%

if "%RC%"=="0" (
  echo        Result: OK. Unchanged chapters were skipped; see the report.
) else if "%RC%"=="2" (
  echo        Result: at least one document failed; see the error details in the report.
  echo                Failed documents have no apkg and no snapshot update; others are unaffected.
) else (
  echo        Result: run failed; check the output above; the report opened may be from the previous run.
  echo                Common causes: conflicting sources in config/config-anki-generate.yaml, missing source dir, --source not matched.
)

if not exist "%REPORT%" (
  echo.
  echo [INFO] summary report output\report_all.txt not found ^(not created when all documents fail^); skip opening.
  goto finish
)

rem  Delete lists for extra subjects live in output\[subject] subdirs; search recursively.
dir /s /b "output\delete_list_*.txt" >nul 2>&1
if not errorlevel 1 (
  echo.
  echo [NOTE] delete lists found; after importing apkg manually, remove old cards per the report:
  for /f "delims=" %%F in ('dir /s /b "output\delete_list_*.txt" 2^>nul') do echo            %%~nxF
)

if defined ANKI_AUTO (
  echo.
  echo [AUTO] skipped opening the report and exiting now.
  exit /b %RC%
)

echo.
echo Opening report: output\report_all.txt
start "" "%REPORT%"

echo.
echo [INFO] apkg files are in output\ ^(or listed in the report^); import them into Anki manually.
echo        Importing in batches avoids multiple import dialogs / errors when several chapters update at once.

:finish
echo.
echo Snapshot was committed right after generation; after importing apkg, remove old cards per the delete lists, then sync AnkiWeb.
call :maybe_pause
rem  A double-clicked .bat runs under CMD /C; only EXIT (without /B) closes that window.
rem  Inside an existing terminal use EXIT /B to avoid closing the user's own terminal.
set "CC=%cmdcmdline:"=%"
if not "%CC%"=="%CC: /c =%" exit %RC%
exit /b %RC%

:maybe_pause
if defined ANKI_AUTO exit /b 0
echo.
echo Auto-closing in 2 seconds...
rem  Pure delay: TIMEOUT needs a usable stdin and can hang in some consoles (quick-edit).
rem  PING only touches loopback, never reads stdin and writes nothing; behaviour is stable.
ping -n 3 127.0.0.1 >nul 2>&1
exit /b 0
