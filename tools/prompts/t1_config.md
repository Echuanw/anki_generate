【任务编号】T1（所属 Feature F1：服务骨架与本地配置）
【目标】建立 voice_service 包的基础配置模块，并补齐 requirements.txt 与 config.example.json。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建/编辑以下文件）】
- voice_service/__init__.py
- voice_service/config.py
- voice_service/config.example.json
- voice_service/requirements.txt

【必须先读】
- voice_service/tests/test_t1_config.py（验收用例，只读，禁止修改）
- docs/语音判题/06_开发测试执行计划.md 第 5 节 T1

【实现要点】
1. voice_service/config.py：
   - 定义 DEFAULT_CONFIG（dict），字段：
     evoice_url="http://127.0.0.1:18000"、evoice_password=""、listen_host="127.0.0.1"、
     listen_port=18765、microphone_device=None、max_record_seconds=60、silence_stop_seconds=2.0、
     llm_base_url="http://127.0.0.1:8080/v1"、llm_model="qwen4-35b-a3b-abliterated-iq3_xxs"、
     llm_timeout=60、llm_api_key=""。
   - load_config(path=None) -> dict：
     * path 为 None 时默认读取 voice_service/config.json（用 Path(__file__).resolve().parent / "config.json"，不要依赖当前工作目录）；
     * path 可为 str 或 Path；
     * 文件不存在时抛 FileNotFoundError，错误信息必须包含如何修复：提示复制 config.example.json 为 config.json 并填写口令（消息里要出现字样 config.example.json）；
     * JSON 解析失败抛 ValueError 并给出清晰提示；
     * 读取到的 dict 与 DEFAULT_CONFIG 合并（文件字段覆盖默认值），随后调用 validate_config 校验，返回合并后的 dict。
   - validate_config(cfg) -> dict：
     * listen_host 只允许 "127.0.0.1" / "localhost" / "::1"，否则 ValueError；
     * listen_port 必须是 int（注意 bool 不算 int）且 1..65535，否则 ValueError；
     * evoice_url 与 llm_base_url 必须是 str 且以 http:// 或 https:// 开头，否则 ValueError；
     * max_record_seconds 必须 > 0（数值），否则 ValueError；
     * 校验通过返回 cfg 本身。
   - 口令绝不硬编码：DEFAULT_CONFIG 的 evoice_password 为空字符串 ""；源码里不得出现给 evoice_password 赋非空字面量的写法。
   - 只用标准库（json、pathlib、os 等）。
2. voice_service/config.example.json：UTF-8 JSON，包含 DEFAULT_CONFIG 的全部字段，字段名与默认值完全一致（evoice_password 为 ""）。
3. voice_service/requirements.txt：列出 fastapi、uvicorn、requests、sounddevice、soundfile、pytest（每行一个包名即可）。不要执行 pip install，环境已由规划方装好。
4. voice_service/__init__.py：可为空文件或仅一行包说明注释。
5. Python 环境：解释器 voice_service\.venv\Scripts\python.exe（Python 3.12），不要新建或重建 venv，不要删除 .venv。

【测试用例集】voice_service/tests/test_t1_config.py（共 7 类用例，含参数化）

【验收标准】
- 在项目根用 run_test 运行 voice_service/tests/test_t1_config.py，全部通过（0 failed）。
- 未修改 voice_service/tests/ 下任何文件。

【禁止事项】
- 不得修改测试文件、不得修改 voice_service/tests/conftest.py；
- 不得写入 voice_service/config.json（真实配置由用户本地维护）；
- 不得触碰 build.py、config.yaml、src/、templates/；
- 不得跳过自测，全部用例通过后按「文件清单 + 测试结果（通过数/失败数）+ 假设与疑虑」格式汇报。
