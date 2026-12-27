【任务编号】T2（所属 Feature F2：答案提取）
【目标】实现从卡片 HTML 提取标准答案清单、并给正面挖空编号的模块。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建/编辑以下文件）】
- voice_service/answer_extract.py

【必须先读】
- voice_service/tests/test_t2_extract.py（验收用例，只读，禁止修改）
- docs/语音判题/语音判题-架构设计.md 第 3、6.1 节

【实现要点】
1. 模块顶导出：extract_answers(back_html) -> list[str]、annotate_blanks(front_html) -> str、
   extract_card(front_html, back_html) -> dict、AnswerExtractError(ValueError)。
2. extract_answers：
   - 用标准库 html.parser 解析（不要额外安装 BeautifulSoup；若用 HTMLParser 子类，注意处理 HTML 实体反转义 convert_charrefs=True）；
   - 匹配 class 属性按空白切分后包含 "ans" 的 span 标签（如 class="ans hl" 也算，class="answer" 不算）；
   - 每个 span.ans 取其全部文本（含嵌套标签内文本，如 风险<b>管理</b> → 风险管理），首尾 strip，中间空白保留；
   - 按出现顺序返回；空文本 span.ans 保留为 ""；无 span.ans 返回 []。
3. annotate_blanks：
   - 把每个 <span class="blank"></span>（class 按空白切分含 "blank"，允许属性顺序变化、允许有空白）按出现顺序替换为文本 [空1]、[空2]…；
   - 其余 HTML（标签、属性、文本）原样保留，不要重新序列化整个文档（避免改变其它标签）；
   - 仅替换指定 span 为占位文本，占位文本直接放在原位置（去掉该 span 起止标签）。
4. extract_card：
   - 先 annotate_front = annotate_blanks(front_html)，answers = extract_answers(back_html)；
   - answer 数量与空位数量比较：
     * 相等 → 返回 {"front": annotate_front, "answers": answers, "count": len(answers)}；
     * 不相等 → 抛 AnswerExtractError，错误信息必须同时包含两个数量（例如「正面空位 2 个，反面答案 1 个」）；
     * 特例：正面 0 个空位且反面 0 个答案 → 返回 count 0。
5. 只使用 Python 标准库（html.parser、re 等），不要修改其它文件。
6. 运行测试用解释器：voice_service\.venv\Scripts\python.exe（Python 3.12）。

【测试用例集】voice_service/tests/test_t2_extract.py

【验收标准】
- 在项目根用 run_test 运行 voice_service/tests/test_t2_extract.py，全部通过（0 failed）。
- 未修改 voice_service/tests/ 下任何文件。

【禁止事项】
- 不得修改测试文件、不得修改 voice_service/tests/conftest.py；
- 不得触碰 build.py、config.yaml、src/、templates/、voice_service/config.py 等无关文件；
- 不得跳过自测，全部用例通过后按「文件清单 + 测试结果（通过数/失败数）+ 假设与疑虑」格式汇报。
