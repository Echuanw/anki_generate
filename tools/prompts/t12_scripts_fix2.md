【任务编号】T12 二次返工（所属 Feature F8：安装与运维脚本）
【背景】真机执行暴露 cmd.exe 兼容问题：UTF-8 + `chcp 65001` 的 .bat 在 cmd 下出现「'ho' 不是内部或外部命令」与行错位。
        已验证：GBK(cp936) 编码 + CRLF 的 .bat 在本机中文 cmd 下可正确解析与输出中文。
        沙箱已调整：write_file 写 .bat/.cmd 时会自动转为 **GBK 编码 + CRLF 行尾**，你只需正常写文本内容（UTF-8 源码即可，工具自动转码）。
        测试契约同步更新为：.bat 必须为 GBK+CRLF、不得含 chcp 65001。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能编辑以下文件）】
- scripts/install_addon.bat
- scripts/start_service.bat
- scripts/stop_service.bat

【必须先读】
- voice_service/tests/test_t12_scripts.py（验收用例，只读，禁止修改）
- 现有三个脚本内容（功能逻辑基本正确，主要改编码相关）
- tools/tools.py 中 write_file 对 .bat 的处理（可了解自动转 GBK/CRLF 行为）

【返工要求】
1. 用 write_file 整体重写三个脚本：
   - 删除 `chcp 65001 >nul` 这一行（GBK 批处理不要切 65001）；首行 @echo off；
   - 其余功能逻辑保持上一版（copy 保护、--noproxy "*" 探测、start 启动、轮询 /health、按端口 Stop-Process 等）；
   - 只使用 GBK 可编码字符（中文标点「（）、，。：」与常用符号均可；不要用 emoji 等）；
   - 写完可用 run_cmd 执行 `voice_service\.venv\Scripts\python.exe -c "import sys; raw=open('scripts/install_addon.bat','rb').read(); print(raw[:40]); print(raw.decode('gbk')[:120])"` 自查编码，不要执行 .bat 本体（真机执行由规划方做）。
2. 移除测试辅助文件 scripts/_gbk_test.bat（若存在，用 delete_file 删除）。

【验收标准】
- run_test voice_service/tests/test_t12_scripts.py 全部通过。

【禁止事项】
- 不得修改测试文件与 scripts/ 以外任何代码；不得执行 .bat 或改动 Anki 数据目录；
- 全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
