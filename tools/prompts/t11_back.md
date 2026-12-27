【任务编号】T11（所属 Feature F7：服务调用与反面判分盒子）
【目标】实现反面判分盒子（单一容器、加载态原地替换为逐空判分、降级与异常态），并把正面按钮接到后台判分任务与反面注入。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建/编辑以下文件）】
- anki_addon/back_ui.py（新建）
- anki_addon/controller.py（增补，保留 T8/T9/T10 已有行为）

【必须先读】
- voice_service/tests/test_t11_back.py（验收用例，只读，禁止修改）
- docs/语音判题/04_卡片交互模块.md 第 2.2、3.2、4 节
- docs/语音判题/03_大模型打分模块.md 第 5 节（判分 JSON 结构）
- 现有 anki_addon/controller.py、anki_addon/client.py、anki_addon/front_ui.py

【实现要点】
A. anki_addon/back_ui.py（纯 Python，顶层不依赖 aqt；HTML 一律用 html.escape 转义动态文本）：
1. LOADING_STATES = ("checking", "starting_model", "transcribing", "scoring")
2. format_timer(elapsed) -> "mm:ss"（向下取整，负数按 0）
3. verdict_class(verdict)：correct→"av-correct"，partial→"av-partial"，wrong→"av-wrong"，其它→"av-unknown"
   verdict_label(verdict)：correct→"正确"，partial→"部分正确"，wrong→"错误"，其它→"未知"
4. render_back_state(state, elapsed=0.0, result=None, error="") -> dict{state,text,spinner,led,html}：
   严格按测试文件的文案与 spinner/led 约定实现（检查结果… / 启动转写模型中… / 转写中… / 打分中… /
   判分完成 / LLM 不可用，已降级 / 转写失败，请检查口令或服务）；非法 state 抛 ValueError。
5. render_box_html(state, elapsed=0.0, result=None, error="") -> str：
   - 根元素唯一：`<div id="av-back-box" class="av-box" data-state="{state}">…</div>`，整个返回值中 'id="av-back-box"' 只出现一次；
   - 加载态内部：`<div class="av-spinner">…</div>`（可含 CSS 旋转字符）+ 阶段文案 + 计时；
   - result/degraded 内部：识别文本区 class="av-transcript"；逐空项 class 含 "av-item" 与 verdict_class 对应类，包含「第N空」、标准答案、「正确/部分正确/错误」标签、reason；class="av-summary" 显示 summary；
     含「建议评分」与按钮名（again→重来，good→良好，easy→容易）；degraded 时追加元素显示「LLM 不可用，已降级」；
   - error 态内部显示「转写失败，请检查口令或服务」（error 参数非空时附在后面）；
   - 结果态不得出现 av-spinner。
6. resolve_display(entry) -> (state, result)：按测试契约映射 TaskStore 条目。
B. anki_addon/controller.py 增补：
1. 模块级单例与依赖注入：
   - _task_manager = None；set_task_manager(tm)（传 None 复位，测试用）；get_task_manager()：
     若 _task_manager 为 None：读 load_addon_config()，构造 VoiceServiceClient(cfg["service_url"], timeout=cfg["request_timeout"])，
     再 TaskManager(client, on_update=..., on_auth_failed=..., run_async=True, max_seconds=cfg["max_record_seconds"]) 并缓存返回。
     on_update / on_auth_failed 的真实行为：若 aqt 可用（延迟 import、try/except 吞错）通过 mw.reviewer.web.eval 往反面推送更新；
     on_auth_failed 用 mw.app? 弹提示（可用 aqt.utils.tooltip 或 showInfo 的延迟导入，失败静默）；测试环境不可用时不报错。
2. start_card_evaluation(card, task_manager=None) -> bool：
   - ctx = extract_card_context(card)；tm = task_manager or get_task_manager()；
   - return tm.submit(ctx["guid"], ctx["ord"], ctx["front_html"], ctx["back_html"], max_seconds=load_addon_config()["max_record_seconds"])。
3. handle_js_message 中 "av:front_toggle"：
   - 状态机推进（逻辑同 T9）后，若结果状态为 "recording"（即本次是从 idle/submitted 开始），
     且 context 不是 None 且 getattr(context, "card", None) 不为 None：
     调用 start_card_evaluation(context.card)（整体 try/except 吞错，避免影响 UI）；若 submit 返回 False（缓存命中）不视为错误。
   - 其它 av:* 与 非 av: 消息行为不变。
4. on_show_answer(card)：
   - 若 aqt 可用（延迟 import、try/except 吞错）：ctx = extract_card_context(card)；entry = get_task_manager().store.get(ctx["guid"], ctx["ord"])；
     state, result = back_ui.resolve_display(entry)；html = back_ui.render_box_html(state, 0.0, result)；用 mw.reviewer.web.eval 把盒子注入/更新到反面（单一容器 #av-back-box：不存在则 append 到 #qa 容器，存在则替换其 outerHTML/innerHTML——绝不允许出现第二个盒子）。
   - 非 Anki 环境（没有 aqt/mw）静默返回。
5. 仍需满足 T8/T9/T10 全部回归用例；controller.py 顶层禁止 import aqt。

【测试用例集】voice_service/tests/test_t11_back.py + 回归 test_t8_plugin.py / test_t9_front.py / test_t10_client.py

【验收标准】
- 用 run_test 运行以上 4 个测试文件全部通过。

【禁止事项】
- 不得修改任何测试文件与 voice_service/ 下代码；不得触碰 build.py、config.yaml、src/、templates/；
- 不得跳过自测；全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
