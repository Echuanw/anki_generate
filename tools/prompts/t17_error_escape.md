# 任务 T17：修复 error 态 HTML 转义回退

## 背景
上一轮把 `anki_addon/back_ui.py` 的 `_error_inner_html` 改为直接用 `_error_text(error)` 拼接 HTML，丢掉了原来对动态文本的 `html.escape` 处理。现在 error 的 `message` 若含 HTML 标签会被原样注入盒子，存在注入风险。

## 要求（只改 `anki_addon/back_ui.py`）
- `_error_inner_html(error)` 拼接进 HTML 的文本必须做 HTML 转义（如 `escape(_error_text(error))`）；
- `render_back_state` 的 text 字段保持未转义的原始文案（已有断言依赖它包含中文原文）；
- 其余逻辑不要改动。

## 验收（测试已写好，禁止修改测试）
```
voice_service/.venv/Scripts/python.exe -m pytest voice_service/tests/test_t11_back.py voice_service/tests/test_t14_ui_thread.py -q --no-header -p no:cacheprovider
```
全部通过后再跑一次 `voice_service/tests` 全量确认无回归。

## 工具提醒
用 edit_file 局部修改；文件已读过就不要再反复 read_file。
