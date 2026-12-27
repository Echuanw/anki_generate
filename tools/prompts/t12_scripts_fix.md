【任务编号】T12 返工（所属 Feature F8：安装与运维脚本）
【背景】上一版三个 .bat 用 LF 行尾写出，真实在 cmd.exe 执行时报「系统找不到指定的路径 / 不是内部或外部命令」。
        规划方已更新沙箱：write_file 写入 .bat/.cmd 会自动转为 CRLF 行尾 + UTF-8 无 BOM，你只需整体重写文件内容。
        测试用例已修订：新增 CRLF/无 BOM 断言，并允许在 `if not exist` 保护块内使用普通 `copy`（不再需要给 copy 加引号）。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能编辑以下文件）】
- scripts/install_addon.bat
- scripts/start_service.bat
- scripts/stop_service.bat

【必须先读】
- voice_service/tests/test_t12_scripts.py（验收用例，只读，禁止修改）
- 现有三个脚本（scripts/*.bat）

【返工要求】
1. 三个脚本内容按原任务要点保留功能，重点修复真实 cmd 可执行性：
   - 每行逻辑独立、用括号块时注意 cmd 语法：括号块内不得出现未转义的 `)` 结束块冲突（中文全角括号「（）」不算语法括号，可放心用；但英文半角括号 ( ) 不要出现在 echo 文本里而不转义）；
   - 恢复普通写法 `copy "voice_service\config.example.json" "voice_service\config.json" >nul`（在 if not exist 保护块内）；
   - 避免 `for /f` 捕获含引号的复杂命令导致解析问题：8080 探测可直接 `curl --noproxy "*" -s -o nul -m 3 -w "%%{http_code}" ... > "%TEMP%\anki_voice_code.txt" 2>nul` 再 `set /p CODE=<"%TEMP%\anki_voice_code.txt"` 读取，用完删除（更稳）；
   - 每个脚本末尾保证有换行。
2. 用 write_file 整体覆盖三个文件（会自动 CRLF）。写完后可以自己用 run_cmd 执行两条只读校验命令（不修改系统）：
   - `cmd /c "scripts\\install_addon.bat"`（幂等：若链接已存在应打印「已存在，跳过」并 exit 0；若不存在则创建，注意若已创建不要删除它）
   - 以及 `run_test voice_service/tests/test_t12_scripts.py` 必须全绿。
   不要执行 start_service.bat / stop_service.bat（由规划方真机验证）；不要删除已存在的 addons21\anki_voice 链接。

【验收标准】
- run_test voice_service/tests/test_t12_scripts.py 全部通过；
- cmd /c "scripts\\install_addon.bat" 输出正常中文提示、退出码 0、不报「不是内部或外部命令」。

【禁止事项】
- 不得修改测试文件或 scripts/ 以外任何代码；不得改动 Anki 数据目录里除确保链接存在以外的任何东西；
- 全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
