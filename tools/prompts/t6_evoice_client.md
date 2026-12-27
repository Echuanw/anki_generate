【任务编号】T6（所属 Feature F4：语音采集与转写）
【目标】封装 evoice（127.0.0.1:18000）客户端：口令登录换 Cookie、上传音频按 SSE 收识别文本，鉴权失败不重试。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建以下文件）】
- voice_service/evoice_client.py

【必须先读】
- voice_service/tests/test_t6_evoice_client.py（验收用例，只读，禁止修改）
- docs/语音判题/语音判题-架构设计.md 第 8.1 节（鉴权约定）
- docs/语音判题/02_语音识别模块.md 第 3、5 节

【实现要点】
1. 异常体系：
   - class EvoiceError(Exception)：__init__(self, message: str = "", code: str = "TRANSCRIBE_FAILED")，实例属性 self.code = code；
   - class EvoiceAuthError(EvoiceError)：默认 code = "AUTH_FAILED"；
   - class EvoiceUnavailableError(EvoiceError)：默认 code = "SERVICE_UNAVAILABLE"。
2. class EvoiceClient(base_url: str, password: str, timeout: float = 30.0)：
   - 内部用 requests.Session() 持有 Cookie；self._logged_in 标记；base_url 存为不含末尾斜杠的形式。
   - login() -> None：POST f"{base_url}/api/login"，json={"password": self.password}，timeout=self.timeout。
     * 200 → 置 _logged_in=True 返回；401/403 → 抛 EvoiceAuthError("evoice 口令失效，请修改本地配置", code="AUTH_FAILED")；
     * requests.ConnectionError/Timeout 等网络异常 → 抛 EvoiceUnavailableError("evoice 服务不可达", code="SERVICE_UNAVAILABLE")。
   - transcribe(wav_bytes: bytes, asr_id: str = "", filename: str = "audio.wav") -> str：
     * 若 not self._logged_in：调用 login() 一次（失败直接抛出，绝不循环重试、不得在同一调用里二次登录）；
     * POST f"{base_url}/api/transcribe"，files={"file": (filename, wav_bytes, "audio/wav")}，data={"asr_id": asr_id}，
       stream=True，timeout=self.timeout；
     * 状态码 401 → 抛 EvoiceAuthError（code="AUTH_FAILED"），不得重新 login()；403 同样按鉴权失败处理；
     * 网络异常 → EvoiceUnavailableError(code="SERVICE_UNAVAILABLE")；
     * 解析 SSE：逐行读，只处理以 "data:" 开头的行，去掉前缀后 json.loads：
         dict 含 "delta" → 取 delta.get("text","") 追加；
         dict 含 "error" → 抛 EvoiceError(f"evoice 转写失败: {msg}", code="TRANSCRIBE_FAILED")；
         dict 含 "done" 为真 → 结束循环；
       返回 "".join(parts).strip()。
3. create_client(config: dict) -> EvoiceClient：返回 EvoiceClient(config["evoice_url"], config["evoice_password"])。
4. 源码里不得出现任何明文口令字面量（password 无默认值，测试会断言 EvoiceClient(url) 抛 TypeError）。
5. 环境已装 requests（voice_service\.venv）。不要修改其它文件，不要装新依赖。

【测试用例集】voice_service/tests/test_t6_evoice_client.py（内置本地 mock evoice 的 HTTP 服务，走真实 socket，不依赖 18000 在线）

【验收标准】
- 在项目根用 run_test 运行 voice_service/tests/test_t6_evoice_client.py，全部通过（0 failed）。

【禁止事项】
- 不得修改任何测试文件或其它模块；不得触碰 build.py、config.yaml、src/、templates/；
- 不得跳过自测；全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
