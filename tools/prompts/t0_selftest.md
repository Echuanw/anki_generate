【任务编号】T0 自测（仅验证执行宿主工具闭环，不写业务代码）
【目标】验证文件读写、命令执行、删除的完整闭环。
请严格按以下顺序完成，每步调用对应工具：
1. 用 write_file 创建 scripts/_host_selftest.txt，内容为：hello-host-ok
2. 用 read_file 读回 scripts/_host_selftest.txt，确认内容一致。
3. 用 run_cmd 执行 `dir scripts`
4. 用 delete_file 删除 scripts/_host_selftest.txt
5. 最后用一句话汇报：闭环是否全部成功。
