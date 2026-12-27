【任务编号】T9（所属 Feature F6：插件骨架与正面录音）
【目标】实现正面录音按钮、快捷键 V 与正面状态机（待机/录音中/已提交/取消），保证正面零剧透。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建/编辑以下文件）】
- anki_addon/front_ui.py（新建）
- anki_addon/controller.py（增强，保留 T8 已有行为与函数名，不得破坏 test_t8_plugin.py）

【必须先读】
- voice_service/tests/test_t9_front.py（验收用例，只读，禁止修改）
- voice_service/tests/test_t8_plugin.py（T8 已验收用例，回归用，只读）
- docs/语音判题/04_卡片交互模块.md 第 2.1、3.1 节
- 现有 anki_addon/controller.py

【实现要点】
A. anki_addon/front_ui.py（纯 Python，不依赖 aqt）：
1. transition(state: str, event: str) -> str：
     idle + start → recording；recording + stop/silence_stop/max_duration → submitted；
     recording + cancel → idle；submitted + reset → idle；submitted + start → recording；
     其它组合抛 ValueError。
2. render_state(state: str, elapsed: float = 0.0) -> dict，键严格为 state/label/led/button/timer：
     - 计时 mm:ss = f"{int(elapsed)//60:02d}:{int(elapsed)%60:02d}"（elapsed<0 按 0 处理）；
     - idle: label "语音作答 (V)"，led "gray"，button "record"，timer "00:00"；
     - recording: label f"正在录音… {mm:ss} 点击停止"，led "red"，button "stop"，timer mm:ss；
     - submitted: label "作答已记录，翻面查看判分"，led "green"，button "disabled"，timer mm:ss；
     - 任何状态都不得出现 correct/partial/wrong/verdict/expected/标准答案/正确/错误 等剧透字样。
3. should_trigger_hotkey(reviewer_state: str) -> bool：仅 "question" 返回 True，其余 False。
4. build_front_markup() -> str：HTML 片段，含 <div id="av-front" data-state="idle">、<span id="av-front-led"></span>、<button id="av-front-btn" type="button">语音作答</button>、<span id="av-front-timer">00:00</span>（至少满足 id="av-front-btn"、文案「语音作答」、data-state="idle" 的断言）。
5. build_front_script(hotkey: str = "v") -> str：返回一段 JS（放在 <script> 内自执行 IIFE）：
     - 绑定 #av-front-btn 的 click：调用 pycmd("av:front_toggle")；在 #qa 容器存在时防止与 Anki 翻面快捷键冲突；
     - 绑定 document keydown：e.key.toLowerCase() === hotkey.toLowerCase() 且当前是问题态（document.getElementById("answer") 不存在）且焦点不在输入框时，触发与点击相同的 pycmd("av:front_toggle")，并 preventDefault；
     - 暴露/监听状态更新：函数 window.__avFrontSetState(state, elapsed) 用于控制器通过 web.eval 推送状态；内部根据 state 设置按钮文案（recording 显示「停止」，idle 显示「语音作答」）与指示色（gray/red/blue/green）、计时；
     - 文案常量包含「正在录音…」「点击停止」「作答已记录，翻面查看判分」；
     - 不得包含 expected、verdict 等字段名。
B. anki_addon/controller.py 增补：
1. 模块级 _front_state = "idle"；reset_front_state() -> None（复位为 idle）；get_front_state() -> str。
2. handle_js_message(handled, message, context)：
   - message 非 str 或不以 "av:" 开头 → 原样返回 handled；
   - "av:front_toggle"：当前 idle 或 submitted → transition(state,"start")；当前 recording → transition(state,"stop")；
     更新 _front_state，返回 (True, {"ok": True, "state": 新状态})；
   - 其它 "av:xxx" → (True, {"ok": False, "error": f"unknown action: {message}"})。
3. on_card_will_show(html, card, context)：
   - 仅当 context == "reviewQuestion" 且 html 为 str 时：返回 html + build_front_markup() + "<script>" + build_front_script(hotkey) + "</script>"（hotkey 取 load_addon_config().get("hotkey","V") 的小写形式）；
   - 其它情况原样返回 html。
4. on_show_question(card)：reset_front_state()；若 aqt/mw 可用（延迟 import，try/except 吞错）用 mw.reviewer.web.eval 推送 idle 状态（失败不影响测试环境）。
5. on_show_answer(card)：保留空实现或仅做安全空操作（反面逻辑属 T11）。
6. 仍然不得在 controller.py 顶层 import aqt；不得改动 T8 已有函数名与语义。

【测试用例集】voice_service/tests/test_t9_front.py + 回归 test_t8_plugin.py

【验收标准】
- 用 run_test 运行 voice_service/tests/test_t9_front.py 与 voice_service/tests/test_t8_plugin.py，全部通过。

【禁止事项】
- 不得修改任何测试文件与 voice_service/ 下代码；不得触碰 build.py、config.yaml、src/、templates/；
- 不得跳过自测；全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
