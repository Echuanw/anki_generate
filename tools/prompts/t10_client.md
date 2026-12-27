【任务编号】T10（所属 Feature F7：服务调用与反面判分盒子）
【目标】插件侧封装对本地判分服务（127.0.0.1:18765）的 HTTP 调用，并实现后台异步判分任务管理与结果缓存。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建/编辑以下文件）】
- anki_addon/client.py（新建）
- anki_addon/controller.py（增补 TaskStore / TaskManager，保留 T8/T9 已有全部函数与行为）

【必须先读】
- voice_service/tests/test_t10_client.py（验收用例，只读，禁止修改）
- docs/语音判题/04_卡片交互模块.md 第 3、4 节（翻面缓存与状态）
- docs/语音判题/语音判题-架构设计.md 第 8 节（服务接口）
- 现有 anki_addon/controller.py

【实现要点】
A. anki_addon/client.py（顶层不得 import aqt）：
1. class ServiceError(Exception)：__init__(self, message: str = "", code: str = "ERROR")，保存 .message 与 .code。
2. class VoiceServiceClient(base_url: str, timeout: float = 120.0)：
   - 自建 requests.Session 并设 trust_env = False（★绕过系统代理，直连 127.0.0.1；不要用 requests.post 顶层函数）；
   - base_url 去末尾斜杠；
   - health() -> dict：GET {base_url}/health；
   - evaluate(front_html, back_html, transcript) -> dict：POST {base_url}/evaluate，json 入库，成功返回 200 的 JSON dict；
   - record_and_evaluate(front_html, back_html, max_seconds=None) -> dict：POST {base_url}/record_and_evaluate；
   - 非 200 处理：尽量解析响应 JSON，取其 "code" 与 "error"；无 code 时按状态码映射 401→AUTH_FAILED、503→SERVICE_UNAVAILABLE、502→TRANSCRIBE_FAILED、其它→ERROR；抛 ServiceError(message, code)；
   - 捕获 requests.RequestException（含连接失败、超时）→ 抛 ServiceError("判分服务不可用: ...", code="SERVICE_UNAVAILABLE")；不得让裸 requests 异常外泄。
B. anki_addon/controller.py 增补：
1. class TaskStore：
   - 键为 (guid, ord)（内部可用 f"{guid}:{ord}" 字符串），条目结构严格如下：
       pending → {"status": "pending"}
       ready   → {"status": "ready", "result": dict}
       failed  → {"status": "failed", "code": str, "message": str}
   - get(guid, ord_) -> dict | None（返回副本或原 dict 均可，但不得因外部修改破坏内部）；
   - set_pending(guid, ord_)；set_ready(guid, ord_, result)；set_failed(guid, ord_, code, message)；
   - is_active(guid, ord_) -> bool：pending 或 ready 返回 True，failed 或不存在返回 False；
   - clear() -> None。
2. class TaskManager(client, store=None, on_update=None, on_auth_failed=None, run_async=True, max_seconds=60)：
   - 默认自建 TaskStore（self.store）；
   - submit(guid, ord_, front_html, back_html, max_seconds=None) -> bool：
       * 若 self.store.is_active(guid, ord_) → 返回 False（缓存命中，不重复请求）；
       * set_pending；并执行判分（run_async=True 用 threading.Thread(daemon=True) 后台跑，False 同步跑）；返回 True；
   - 执行体 _run：ms = max_seconds if max_seconds is not None else self.max_seconds；
       try: result = client.record_and_evaluate(front_html, back_html, ms)
            store.set_ready(...); 若 on_update 则 on_update(guid, ord_, "ready", result)；
       except ServiceError as e:
            store.set_failed(guid, ord_, e.code, e.message)；
            若 e.code == "AUTH_FAILED" 且 on_auth_failed 存在 → on_auth_failed(e) 恰好一次，不重试；
            若 on_update 则 on_update(guid, ord_, "failed", store.get(guid, ord_))；
       except Exception as e: 同上按 code="ERROR" 记失败，不抛出。
3. 保持 T8/T9 既有函数（load_addon_config / extract_card_context / register_hooks / handle_js_message / on_card_will_show / reset_front_state / get_front_state）行为不变；handle_js_message 中 "av:front_toggle" 逻辑不动。

【测试用例集】voice_service/tests/test_t10_client.py（本地 mock HTTP 服务 + 假客户端；不依赖 18765 在线）

【验收标准】
- 用 run_test 运行 voice_service/tests/test_t10_client.py 全部通过；
- 回归 voice_service/tests/test_t8_plugin.py、test_t9_front.py 全部通过；
- 注意：test_t11_back.py 属下一任务，当前允许失败。

【禁止事项】
- 不得修改任何测试文件、voice_service/ 下代码；不得触碰 build.py、config.yaml、src/、templates/；
- 不得在源码硬编码口令；不得跳过自测；全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
