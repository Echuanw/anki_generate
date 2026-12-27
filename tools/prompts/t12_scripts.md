【任务编号】T12（所属 Feature F8：安装与运维脚本）
【目标】提供一键安装插件（Junction）、服务启停三个 Windows 批处理脚本。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建以下文件）】
- scripts/install_addon.bat
- scripts/start_service.bat
- scripts/stop_service.bat

【必须先读】
- voice_service/tests/test_t12_scripts.py（验收用例，只读，禁止修改）
- docs/语音判题/语音判题-架构设计.md 第 11.1 节（Junction 命令）
- docs/语音判题/06_开发测试执行计划.md 第 7 节

【实现要点（全部为 Windows 批处理，保存为 UTF-8 无 BOM）】
通用：
- 首行 `@echo off`，第二行 `chcp 65001 >nul`（输出含中文必须，防乱码）；
- 用 `%~dp0` 定位脚本目录，用 `for %%I in ("%~dp0..") do set "ROOT=%%~fI"` 之类取得规范化项目根，不要依赖当前工作目录；
- 提示信息用简洁中文；按需 `pause` 或 `exit /b N` 返回错误码。
1. scripts/install_addon.bat：
   - 源目录 = 项目根\anki_addon；目标 = %APPDATA%\Anki2\addons21\anki_voice；
   - 若目标已存在（if exist "%DST%"），打印「已存在，跳过（幂等）」并正常退出，不重复 mklink、不报错；
   - 若 addons21 目录不存在则 mkdir 创建；
   - 执行 `mklink /J "%DST%" "%SRC%"`（必须是 /J，不能用 /D）；
   - 成功打印链接目标，并提示「重启 Anki 后生效」。
2. scripts/start_service.bat：
   - 切到项目根（cd /d "%ROOT%"）；
   - 先检查 voice_service\config.json：若不存在，`copy "voice_service\config.example.json" "voice_service\config.json" >nul`，提示用户填写 evoice_password 后重新运行，并 exit /b 1；
     ★只能在 if not exist 分支里复制，绝不允许无条件 copy 覆盖已有 config.json；
   - 探测依赖（用 curl，必须带 --noproxy "*" 绕过系统代理，超时短）：
       evoice：`curl --noproxy "*" -s -o nul -m 3 http://127.0.0.1:18000/`，失败只打印警告「evoice(18000) 未响应，转写将不可用」；
       本地模型：`curl --noproxy "*" -s -o nul -m 3 http://127.0.0.1:8080/v1/models`（无 key 返回 401 也算在线；用 `-w "%%{http_code}"` 判断非 000 即在线），失败打印警告「本地模型(8080) 未响应，判分将降级」；
   - 启动服务：`start "anki_voice_service" /min "voice_service\.venv\Scripts\python.exe" -m voice_service.server`；
   - 轮询健康检查（最多约 10 次、每次 1 秒）：`curl --noproxy "*" -s -m 2 http://127.0.0.1:18765/health`，成功打印「服务已启动: http://127.0.0.1:18765」并 exit /b 0；超时则打印失败原因与日志提示，exit /b 1；
   - 注意批处理里延时用 `timeout /t 1 /nobreak >nul` 或 `ping -n 2 127.0.0.1 >nul`（不要用 sleep）。
3. scripts/stop_service.bat：
   - 仅查找本地 18765 端口处于 LISTENING 的进程 PID 并终止：
     推荐：`powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 18765 -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force }"`；
   - 若未找到进程打印「服务未在运行」并 exit /b 0；终止后再次检查确认已停止并打印结果；
   - 不得使用按进程名全杀（如 taskkill /IM python.exe）之类会误杀其它 Python 进程的做法。
4. 注意：测试只做静态契约校验；本机真实执行验证由规划方负责。脚本要能在 cmd.exe 下真实运行（批处理语法务必正确：括号块内无需转义的 `>` 重定向、`%%` 变量转义、引号配对）。

【测试用例集】voice_service/tests/test_t12_scripts.py

【验收标准】
- 用 run_test 运行 voice_service/tests/test_t12_scripts.py 全部通过。

【禁止事项】
- 不得修改任何测试文件、voice_service/、anki_addon/；不得在此任务中真实执行安装脚本或改动 Anki 数据目录；
- 不得跳过自测；全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
