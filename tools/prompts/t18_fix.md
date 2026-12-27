# 任务 T18-fix：修复 `src/voice_service/chunking.py` 三处未通过用例

请先 `read_file(src/voice_service/chunking.py)`（只读这一个文件，不要读 tests/、不要读其它文件），然后用 `edit_file` 做下面两处最小修改：

## 1) `build_merge_messages` 的 user 消息缺少合并规则（测试断言在 user 内容里）
在 `user_content` 中（`overlap_info` 文本或之后）补上明确规则，使 user 文本同时包含以下原文子串：
- `不得编造`
- `遗漏`
- `纯文本`
建议直接在 overlap_info 后面追加例如：
`请按顺序合并为一段完整通顺的纯文本：去掉重叠造成的重复内容；不得编造、改写或遗漏非重叠内容；只输出纯文本，不要标题、编号或解释。`
（system 内容保留不动即可。）

## 2) `merge_transcripts` 缺少异常/空白输出降级
当前实现直接返回 llm 调用结果，未捕获异常、未在空输出时降级。改为：
- `non_empty` 过滤空白后：0 个 → `""`；1 个 → `non_empty[0]`（不调用 llm）；
- 多个：先 `messages = build_merge_messages(non_empty, windows=windows)`；
  ```
  try:
      if llm_call is None:
          from voice_service.evaluator import call_llm
          out = call_llm(messages, config)
      else:
          out = llm_call(messages)
  except Exception:
      return fallback_merge(non_empty)
  if not isinstance(out, str) or not out.strip():
      return fallback_merge(non_empty)
  return out.strip()
  ```

## 验收（禁止改 tests/）
```
.venv-voice/Scripts/python.exe -m pytest tests/voice/test_t18_chunking.py -q
```
必须 24 passed（全绿）。通过后简短汇报改了什么。
