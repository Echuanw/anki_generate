【任务编号】T12 三次返工（所属 Feature F8：安装与运维脚本）
【背景】验收用例新增 2 条断言后当前有 2 个失败，均为脚本内容缺陷：
  F1. scripts/install_addon.bat 中源目录写错为 `%ROOT%\voice_service\anki_addon`，实际应为 `%ROOT%\anki_addon`（项目根的 anki_addon）。
  F2. scripts/start_service.bat 在 `if not exist config.json` 分支里 copy 示例配置并提示后，没有 `exit /b 1` 退出，会带着空口令继续启动服务；应在提示后加 `exit /b 1`。
同时注意 scripts/install_addon.bat 的 idempotent 分支与其它逻辑保持不变。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能编辑以下文件）】
- scripts/install_addon.bat
- scripts/start_service.bat

【步骤】
1. run_test 运行 voice_service/tests/test_t12_scripts.py，先看清 2 个失败的断言信息（只读测试，禁止修改测试）。
2. 用 write_file 整体重写这两个 .bat 文件修复上述两点（保留其余内容与中文文案；不要加 chcp 65001；写 .bat 时沙箱会自动 GBK+CRLF 编码）。
3. 再次 run_test 确认全部通过（应为 8 passed）。

【注意】
- 不要执行 .bat 本体；不要改 stop_service.bat（无关）。
- 汇报：修改点 + 测试通过数。

【禁止事项】
- 不得修改测试文件与 scripts/ 以外任何文件；不得跳过自测。
