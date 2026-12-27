@echo off
chcp 65001 >nul 2>&1
rem ===================================================================
rem  Daily one-click build for exam point cards (multi-source)
rem  Usage: double-click, or run_daily.bat --dry-run / --force / --full
rem         run_daily.bat --chapter [name] / --source [subject]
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
cd /d "%~dp0"
set "PYTHONIOENCODING=utf-8"
set "REPORT=%~dp0output\report_all.txt"
set "PKGLIST=%~dp0output\generated_packages.txt"

echo ============================================================
echo   考点卡片 - 日常生成（多卡片源）
echo   项目目录: %CD%
echo ============================================================
echo.

where uv >nul 2>&1
if errorlevel 1 (
  echo [错误] 未找到 uv，请安装 uv 并确认已加入 PATH。
  echo        参考: https://docs.astral.sh/uv/
  set "RC=1"
  goto finish
)

rem  Remove the previous package list first, so stale results never linger.
if exist "%PKGLIST%" del /q "%PKGLIST%" >nul 2>&1

echo [1/2] 正在执行: uv run python build.py %*
echo.
uv run python build.py %*
set "RC=%ERRORLEVEL%"
echo.
echo [2/2] 运行结束，退出码: %RC%

if "%RC%"=="0" (
  echo        结果: 完成。未更新的章节已跳过，详见报告。
) else if "%RC%"=="2" (
  echo        结果: 至少一个文档处理失败，请看报告的「错误明细」。
  echo              失败文档未生成 apkg、未写快照，其他文档不受影响。
) else (
  echo        结果: 运行未成功，请检查上方输出；将要打开的可能是上一次的报告。
  echo              常见原因: config/config-anki-generate.yaml 的 sources 配置冲突、源目录不存在、--source 未命中。
)

if not exist "%REPORT%" (
  echo.
  echo [提示] 未找到汇总报告 output\report_all.txt（全部文档失败时不会生成），跳过打开。
  goto finish
)

rem  Delete lists for extra subjects live in output\[subject] subdirs; search recursively.
dir /s /b "output\delete_list_*.txt" >nul 2>&1
if not errorlevel 1 (
  echo.
  echo [注意] 存在删除清单；手动导入 apkg 后请按报告中的搜索式核对并删除旧卡:
  for /f "delims=" %%F in ('dir /s /b "output\delete_list_*.txt" 2^>nul') do echo            %%~nxF
)

if defined ANKI_AUTO (
  echo.
  echo [自动模式] 已跳过「打开报告」并立即退出。
  exit /b %RC%
)

echo.
echo 正在打开报告: output\report_all.txt
start "" "%REPORT%"

echo.
echo [提示] 本次生成的 apkg 见 output\ 目录（或报告中的清单），请按需手动逐个导入 Anki。
echo        分批手动导入可避免多章同时更新时 Anki 弹出多个导入对话框导致报错。

:finish
echo.
echo 快照已在生成后直接提交；导入 apkg 后请按删除清单核对删旧卡，再同步 AnkiWeb。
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
