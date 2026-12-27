# 任务 T16：反面判分盒子的失败文案按错误来源区分

## 背景
当前反面判分盒子在判分失败时统一显示「转写失败，请检查口令或服务」，用户无法判断是"本地判分服务没有启动"还是"evoice 口令失效"。要求按错误码区分三种文案：

| 错误码 | 主文案 |
|---|---|
| `SERVICE_UNAVAILABLE` | `判分服务未启动，请先运行 scripts\start_service.bat` |
| `AUTH_FAILED` | `evoice 口令失效，请检查本地口令配置` |
| 其它 / 未知 / 空 | `转写失败，请检查口令或服务`（message 非空时附在括号里） |

## 涉及文件（都在可写白名单内）
- `anki_addon/back_ui.py`
- `anki_addon/controller.py`

## 验收标准（测试已由规划方写好，禁止修改测试）
请实现后运行并确保全部通过：
```
voice_service/.venv/Scripts/python.exe -m pytest voice_service/tests/test_t11_back.py voice_service/tests/test_t14_ui_thread.py -q --no-header -p no:cacheprovider
```
最后再跑全量：`voice_service/tests` 全部通过。

## 实现要求（对应测试契约）
1. **`back_ui.resolve_display(entry)`**：
   - `None` → `("no_record", None)`，`pending` → `("starting_model", None)`，`ready` → 原逻辑保持不变；
   - `failed`（或其它未知 status）→ 返回 `("error", {"code": str(entry.get("code") or "ERROR"), "message": str(entry.get("message") or "")})`，把失败原因保留给渲染层。
2. **`back_ui` 的错误文案逻辑**（`render_back_state` 的 error 分支 与 `render_box_html` 的 error 态内部 HTML 共用）：
   - `error` 为 `dict` 时：`code == "SERVICE_UNAVAILABLE"` 用上表专属文案；`code == "AUTH_FAILED"` 用上表专属文案；其余用通用文案，若 `message` 非空则附 `（message）`；
   - `error` 为普通字符串时保持旧行为：通用文案 + 非空时附 `（字符串）`；
   - `error` 为空 → 通用文案；
   - 注入 HTML 的动态 `message` 必须 `html.escape` 转义；box 仍为单一容器 `#av-back-box`（`data-state="error"`），无 spinner，`led="red"`。
3. **`controller.py`** 中 `on_show_answer` 与 `_on_task_update` 两处在 `resolve_display` 之后渲染盒子的代码：
   - 当 `state == "error"` 时把保留的 dict 作为 `error` 参数传给 `render_box_html`：`back_ui.render_box_html(state, 0.0, None, result)`；
   - 其它状态保持原调用 `back_ui.render_box_html(state, 0.0, result)`。

## 工具使用提醒
- 修改已有文件请用 **edit_file**（`old_text` 取 read_file 看到的原文片段，必须唯一匹配），**禁止用 write_file 覆盖已有文件**；
- 每个文件读 1 次即可，不要反复重读；edit_file 报"未找到/不唯一"时按报错提示调整 `old_text` 重试。
