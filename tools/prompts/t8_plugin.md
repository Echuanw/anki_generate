【任务编号】T8（所属 Feature F6：插件骨架与正面录音）
【目标】搭建 Anki 插件骨架：入口 __init__.py、默认配置 config.json、控制器 controller.py（配置加载、字段读取、hook 注册、pycmd 消息路由）。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建以下文件）】
- anki_addon/__init__.py
- anki_addon/config.json
- anki_addon/controller.py

【必须先读】
- voice_service/tests/test_t8_plugin.py（验收用例，只读，禁止修改）
- docs/语音判题/04_卡片交互模块.md（第 1、4、5 节）
- docs/语音判题/06_开发测试执行计划.md 第 6 节 T8

【重要背景】
- Anki 插件目录（项目内 anki_addon/）经 Junction 链接为 Anki 的 addons21/anki_voice 加载；包名在 Anki 里是 anki_voice，在测试里由 sys.path 导入为 anki_addon。
- 本机 Anki 版本较新，gui_hooks 以下列 hook 为准（列表式，用 .append 注册）：
    gui_hooks.card_will_show：过滤 hook，回调签名 (html: str, card, context: str) -> str（返回修改后的 HTML）；
    gui_hooks.webview_did_receive_js_message：过滤 hook，签名 (handled: tuple[bool, object], message: str, context) -> tuple[bool, object]；
    gui_hooks.reviewer_did_show_question / reviewer_did_show_answer：回调签名 (card) -> None。
- 测试环境没有安装 aqt，因此 controller.py 顶层绝不能 import aqt（需要 aqt 的逻辑一律延迟 import 或在 __init__.py 内 try/except）。

【实现要点】
1. anki_addon/config.json（UTF-8）：默认配置 JSON，至少含：
   {"service_url": "http://127.0.0.1:18765", "hotkey": "V", "request_timeout": 120,
    "auto_click_rating": false, "max_record_seconds": 60, "save_history": false}
   （auto_click_rating 与 save_history 必须为 false，对应「仅提示不代点」「结果不留存」决策）。
2. anki_addon/controller.py：
   - DEFAULT_ADDON_CONFIG = 与 config.json 一致的 dict。
   - load_addon_config(path=None) -> dict：path 为 None 时读本包目录下 config.json（Path(__file__).resolve().parent / "config.json"）；文件缺失或解析失败返回 DEFAULT_ADDON_CONFIG 的副本（不崩溃）；否则与 DEFAULT_ADDON_CONFIG 合并返回。
   - extract_card_context(card) -> dict：note = card.note()；返回
       {"guid": note.guid, "ord": int(getattr(card, "ord", 0)), "title": note["考点标题"], "front_html": note["正面内容"], "back_html": note["反面内容"]}。
   - register_hooks(gui_hooks_obj) -> list[str]：对以下 4 个 hook 依次尝试处理（hooks 对象缺某属性则跳过，不报错）：
       card_will_show → 注册 on_card_will_show
       webview_did_receive_js_message → 注册 handle_js_message
       reviewer_did_show_question → 注册 on_show_question
       reviewer_did_show_answer → 注册 on_show_answer
     幂等：若该函数已在列表中（`fn in lst`）则不重复 append。返回实际处理过的 hook 名称列表。
   - 以下回调先提供最小可用实现（后续任务 T9/T11 会增强）：
       on_card_will_show(html, card, context) -> str：本任务直接原样返回 html；
       on_show_question(card) -> None：空实现（pass）；
       on_show_answer(card) -> None：空实现（pass）；
       handle_js_message(handled, message, context)：message 为 str 且以 "av:" 开头 → 返回 (True, {"ok": False, "error": f"unknown action: {message}"})；否则原样返回 handled。
3. anki_addon/__init__.py：
   - 顶层不能因缺少 aqt 抛出异常（测试会 `import anki_addon`）。
   - 用 try/except 检测 aqt 是否可用；可用时在模块初始化末尾调用 `from aqt import gui_hooks` 并 controller.register_hooks(gui_hooks)（包内相对导入 `from . import controller`），整体包 try/except 并打印日志吞掉异常，保证 Anki 启动不被插件拖垮；不可用（测试环境）时安全跳过。
4. 不要修改 voice_service/ 或其它任何文件，不要装新依赖。

【测试用例集】voice_service/tests/test_t8_plugin.py（脱离 Anki 的纯逻辑单测）

【验收标准】
- 用 run_test 运行 voice_service/tests/test_t8_plugin.py，全部通过；
- 用 run_test 运行 voice_service/tests/test_t9_front.py 应因 front_ui 未实现而失败（属正常，T9 负责），无需处理；
- 汇报中列出 4 个 hook 在真实 Anki 下的注册方式（供后续任务和人工核对）。

【禁止事项】
- 不得修改任何测试文件；不得触碰 build.py、config.yaml、src/、templates/、voice_service/；
- 不得跳过自测；全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
