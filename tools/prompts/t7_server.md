【任务编号】T7（所属 Feature F5：本地判分 HTTP 服务）
【目标】实现常驻 127.0.0.1:18765 的 FastAPI 服务：健康检查、录音判分、纯文本判分三接口，可注入依赖做单测。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建以下文件）】
- voice_service/server.py

【必须先读】
- voice_service/tests/test_t7_server.py（验收用例，只读，禁止修改）
- docs/语音判题/语音判题-架构设计.md 第 6.4、8 节
- 已有模块（直接复用，不要修改）：
  * voice_service/config.py（DEFAULT_CONFIG / load_config / validate_config）
  * voice_service/answer_extract.py（AnswerExtractError / extract_card）
  * voice_service/evaluator.py（evaluate_card(front_html, back_html, transcript, *, config=None, llm_call=None)）
  * voice_service/recorder.py（record_wav(...)、RecorderError）
  * voice_service/evoice_client.py（create_client(config)、EvoiceError / EvoiceAuthError(code="AUTH_FAILED") / EvoiceUnavailableError(code="SERVICE_UNAVAILABLE")）

【实现要点】
1. create_app(config=None, *, recorder=None, evoice_client=None, llm_call=None) -> FastAPI：
   - config 为 None 时调用 config.load_config()；为 dict 时直接使用（self.cfg）。
   - recorder 默认：lambda max_seconds: record_wav(max_seconds=max_seconds, device=self.cfg.get("microphone_device"),
     silence_stop_seconds=self.cfg.get("silence_stop_seconds", 2.0))；注入时直接调用 recorder(max_seconds)。
   - evoice_client 默认：evoice_client.create_client(self.cfg)；注入对象用 .transcribe(wav_bytes)（若方法含 asr_id 参数可传空串，兼容即可）。
   - llm_call 透传给 evaluator.evaluate_card(..., config=self.cfg, llm_call=self.llm_call)。
   - 模块导入时不得调用 load_config（无 config.json 时 import 也要成功）。
2. 路由与返回（严格按测试文件的契约）：
   - GET /health → 200 {"status": "ok", "evoice": "ok"|"unavailable", "llm": "ok"|"unavailable"}：
       * 探活必须绕过环境代理：用 requests.Session() 并设 trust_env=False，timeout 用 min(3, ...)；
       * evoice：GET f"{evoice_url}/"，收到任何 HTTP 响应（哪怕 401/404）→ "ok"，连接异常/超时 → "unavailable"；
       * llm：GET f"{llm_base_url}/models"，有 llm_api_key 时带 Authorization: Bearer；HTTP 200 → "ok"，否则 "unavailable"；
       * 两项探活各自包 try/except，单边异常不能让 /health 变 500。
   - POST /evaluate：Pydantic 模型 {front_html: str, back_html: str, transcript: str}；
       成功 → 200 返回 evaluate_card 结果；AnswerExtractError → 400 {"error": 异常信息, "code": "ANSWER_COUNT_MISMATCH"}；
       其它未预期异常 → 500 {"error": str, "code": "INTERNAL_ERROR"}。
   - POST /record_and_evaluate：Pydantic 模型 {front_html: str, back_html: str, max_seconds: float | None = None}；
       顺序：max_s = max_seconds if max_seconds is not None else cfg["max_record_seconds"] → wav = recorder(max_s) → text = evoice.transcribe(wav) → evaluate_card；
       错误映射：EvoiceAuthError → 401 {"error": 非空, "code": "AUTH_FAILED"}；EvoiceUnavailableError → 503 {"error": 非空, "code": "SERVICE_UNAVAILABLE"}；
       EvoiceError（其它）→ 502 {"error": 非空, "code": "TRANSCRIBE_FAILED"}；RecorderError/录音任意异常 → 503 {"error": 非空, "code": "RECORD_FAILED"}；
       AnswerExtractError → 400 {"error": ..., "code": "ANSWER_COUNT_MISMATCH"}（注意：数量校验可在录音前先做一次 extract_card 校验，避免白录音；但不要重复改变判分结果）。
   - 注意错误响应统一是 JSON（用 JSONResponse/HTTPException(detail=...) 时确保顶层有 error 与 code 两个键；推荐直接 JSONResponse(status_code=..., content={"error":..., "code":...})）。
3. main() -> None：cfg = load_config()；uvicorn.run(app, host=cfg["listen_host"], port=cfg["listen_port"], log_level="info")；
   模块底部 `if __name__ == "__main__": main()`，支持 `python -m voice_service.server` 启动。
4. 环境已装 fastapi / uvicorn / requests / httpx（TestClient 依赖）。不要修改其它文件，不要装新依赖。

【测试用例集】voice_service/tests/test_t7_server.py（FastAPI TestClient + 注入假依赖）

【验收标准】
- 用 run_test 运行 voice_service/tests/test_t7_server.py，全部通过；
- 用 run_test 运行 voice_service/tests/（排除未实现的 T8+ 测试不存在的部分，即当前所有已有测试）全部通过。

【禁止事项】
- 不得修改任何测试文件与已完成模块；不得触碰 build.py、config.yaml、src/、templates/；
- 不得跳过自测；全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
