【任务编号】T4（所属 Feature F3：双层判分引擎）
【目标】实现语义判分层（调用本地 qwen4）并与确定性层融合、异常降级。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建/修改以下文件）】
- voice_service/prompts.py
- voice_service/evaluator.py

【前置依赖（已实现，直接用，不要修改）】
- voice_service/answer_extract.py：extract_card(front_html, back_html) -> {"front","answers","count"}；AnswerExtractError
- voice_service/deterministic.py：evaluate_blanks(answers, transcript) -> [{"blank","expected","verdict","similarity","exact_hit"}]
- voice_service/config.py：DEFAULT_CONFIG / load_config / validate_config

【必须先读】
- voice_service/tests/test_t4_evaluator.py（验收用例，只读，禁止修改）
- docs/语音判题/03_大模型打分模块.md（第 4、5 节）
- docs/语音判题/语音判题-架构设计.md 第 6.4 节输出结构

【实现要点】
1. voice_service/prompts.py：
   - SYSTEM_PROMPT（中文字符串）：角色为判卷老师；说明任务=对照「带空位编号的正面题干 + 标准答案清单」判断口述文本是否语义等价覆盖每个空；
     判分口径必须写入：语义等价即算对（"语义等价"字样）、宽容口语与同音字（"同音字"字样）、概念性错误必须判错（"错误"/"判错"）、
     口述可能不按空位顺序（"顺序"字样）；
     要求只输出 JSON 对象，字段：results[{"blank":整数,"verdict":"correct"|"partial"|"wrong","reason":"简短中文理由"}]、
     summary（总体结论）、suggested_button（"again"|"good"|"easy"）。提示词中需出现 "JSON" 及 correct/partial/wrong 三个词。
   - build_user_prompt(annotated_front, answers, transcript) -> str：把三部分明确标出（正面题干含 [空1]..[空n]、标准答案清单、识别文本），并再次提醒不保证按序、只输出 JSON。
2. voice_service/evaluator.py：
   - call_llm(messages, config=None) -> str：POST {llm_base_url}/chat/completions（requests 库，OpenAI 兼容），
     model=config["llm_model"]，messages 原样传，temperature=0，timeout=config["llm_timeout"]；llm_api_key 非空时带 Authorization: Bearer；返回 choices[0].message.content。
     config 为 None 时用 config.DEFAULT_CONFIG。
   - evaluate_card(front_html, back_html, transcript, *, config=None, llm_call=None) -> dict：
     * 先 extract_card 取 answers 与带 [空n] 的题干（数量不一致让 AnswerExtractError 直接抛出）；
     * 用 prompts.SYSTEM_PROMPT + build_user_prompt 组成 messages=[{"role":"system",...},{"role":"user",...}]；
     * 若传入 llm_call 则调用 llm_call(messages)；否则调用本模块全局名 call_llm(messages, config)（必须通过模块级名字调用，便于测试 monkeypatch）；
     * 解析返回文本：先尝试剥离 ```json / ``` 代码围栏与前后无关文字，再 json.loads；
     * 校验：results 为 list、每项 verdict ∈ {"correct","partial","wrong"}、blank 为 int 且 1..n 每个恰好出现一次；summary 非空 str；suggested_button ∈ {"again","good","easy"}（非法时按规则兜底，不要因 suggested_button 非法而整体判降级）；
       上述 results/blank/verdict 校验失败 → 走降级；
     * 任意异常（llm_call 抛异常、connections/timeout、解析失败、校验失败）→ 降级：
       degraded=True，results 由 deterministic.evaluate_blanks(answers, transcript) 生成，每项 reason 为非空中文说明（如「确定性层：精确命中」/「确定性层：未匹配」），
       summary 非空且含「答对 X/Y 空」形式，suggested_button 用兜底规则（全 correct→easy；无 wrong→good；否则 again）；
     * 融合：非降级时，对每空若确定性层 exact_hit=True 而模型 verdict != "correct" → 该空 verdict 改为 "correct" 且 reason 注明「精确命中，融合校正」（非空即可）；
     * 返回 dict 顶层键严格为：transcript、results、summary、suggested_button、degraded；
       results 每项键严格为：blank(int)、expected(标准答案原文)、verdict、reason(非空)，且按 blank 升序；transcript 原样回填入参。
3. 仅使用标准库 + requests（环境已装）。不要修改其它文件。

【测试用例集】voice_service/tests/test_t4_evaluator.py（17 个用例，全部用注入的假 llm_call / monkeypatch，不需要真实 8080 在线）

【验收标准】
- 在项目根用 run_test 运行 voice_service/tests/test_t4_evaluator.py，全部通过（0 failed）。

【禁止事项】
- 不得修改任何测试文件与已完成的 answer_extract.py / deterministic.py / config.py；
- 不得在源码里写死亡循环等待或真实网络探测（测试不联网）；
- 不得跳过自测；全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
