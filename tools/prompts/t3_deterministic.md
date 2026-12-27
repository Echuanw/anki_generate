【任务编号】T3（所属 Feature F3：双层判分引擎）
【目标】实现确定性判分层（归一化 + 包含匹配 + 相似度），作为离线兜底。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建以下文件）】
- voice_service/deterministic.py

【必须先读】
- voice_service/tests/test_t3_deterministic.py（验收用例，只读，禁止修改）
- docs/语音判题/语音判题-架构设计.md 第 6.3 节

【实现要点】
1. normalize(text) -> str：unicodedata.normalize("NFKC", text)、lower()、去掉所有空白与 Unicode 标点（unicodedata.category 以 "P" 开头）。示例："风险 管理！"→"风险管理"；"ＳＱＬ 注入"→"sql注入"；"  A、B；C。 "→"abc"。
2. similarity(a, b) -> float：两者 normalize 后用 difflib.SequenceMatcher(None, x, y).ratio()，范围 0~1、对称。
3. judge_blank(expected, transcript) -> dict，键严格为 {"verdict","similarity","exact_hit"}：
   - e=normalize(expected)，t=normalize(transcript)；若 e 为空 → verdict="wrong", similarity=0.0, exact_hit=False；
   - 若 e 非空且 e in t → verdict="correct", similarity=1.0, exact_hit=True；
   - 否则 sim = similarity(expected, transcript)：
       sim >= 0.85 → "correct", exact_hit=False
       0.60 <= sim < 0.85 → "partial", exact_hit=False
       sim < 0.60 → "wrong", exact_hit=False
4. evaluate_blanks(answers, transcript) -> list[dict]：逐空调用 judge_blank，返回项在 judge_blank 结果基础上增加 "blank"（从 1 开始）与 "expected"（原始 answers 文本），顺序与 answers 一致；answers 为空返回 []。
5. 只用标准库。不要修改答案提取模块、配置模块或任何测试文件。

【测试用例集】voice_service/tests/test_t3_deterministic.py

【验收标准】
- 在项目根用 run_test 运行 voice_service/tests/test_t3_deterministic.py，全部通过（0 failed）。

【禁止事项】
- 不得修改任何测试文件；不得触碰 build.py、config.yaml、src/、templates/；
- 不得跳过自测；全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
