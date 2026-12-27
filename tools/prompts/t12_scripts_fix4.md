【任务编号】T12 四次返工（所属 Feature F8：安装与运维脚本）
【问题】真机执行 install_addon.bat 时，`echo 已创建链接: %DST% -> %SRC%` 里的 `->` 被 cmd 当作输出重定向，
        导致打印「拒绝访问。」且该行文案丢失。测试已新增断言：echo 行里不得出现未转义的 `->`（需写成 `-^>`）。
【要求】
1. 运行 run_test voice_service/tests/test_t12_scripts.py 查看失败断言。
2. edit/重写 scripts/install_addon.bat：把该 echo 行改为 `echo 已创建链接: %DST% -^> %SRC%`（或换成中文箭头「指向」等不含 > 的文案）。
   同时检查其余两个 .bat 的 echo 行是否也含未转义的 `>`/`<`，如有同样修正。
3. 再次 run_test 确认全部通过（应为 8 passed）。
工作目录：D:\Dev_Workspace\anki_generate；只能编辑 scripts/*.bat；不得修改测试文件；不得执行 .bat。
汇报：修改点 + 测试通过数。
