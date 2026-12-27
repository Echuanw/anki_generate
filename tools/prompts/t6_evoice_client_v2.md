【任务编号】T6（所属 Feature F4：语音采集与转写）
【目标】封装 evoice（127.0.0.1:18000）客户端：口令登录换 Cookie、上传音频按 SSE 收识别文本，鉴权失败不重试。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建/编辑以下文件）】
- voice_service/evoice_client.py（新建或整体重写）
- voice_service/evaluator.py（只允许修改 call_llm 一处：见要点 6）

【必须先读】
- voice_service/tests/test_t6_evoice_client.py（验收用例，只读，禁止修改）
- docs/语音判题/语音判题-架构设计.md 第 8.1 节（鉴权约定）
- docs/语音判题/02_语音识别模块.md 第 3、5 节

【实现要点】
1. ★重要环境前提：本机环境变量里配置了 HTTP_PROXY / HTTPS_PROXY，requests 默认会把访问 127.0.0.1 的请求也发往代理，导致 404 或连接失败。
   因此所有访问本机回环地址的 requests 调用都必须绕过环境代理：
   - 在 EvoiceClient.__init__ 中自建 self._session = requests.Session()，并设置 self._session.trust_env = False（阻断环境代理与 .netrc）；
   - 严禁使用 requests.post / requests.get 顶层函数发请求，一律用 self._session.post(...)。
2. 异常体系：
   - class EvoiceError(Exception)：__init__(self, message: str = "", code: str = "TRANSCRIBE_FAILED")，实例属性 self.code = code；
   - class EvoiceAuthError(EvoiceError)：默认 code = "AUTH_FAILED"；
   - class EvoiceUnavailableError(EvoiceError)：默认 code = "SERVICE_UNAVAILABLE"。
3. class EvoiceClient(base_url: str, password: str, timeout: float = 30.0)：
   - 保存 self.base_url（去末尾斜杠）、self.password、self.timeout；self._logged_in = False。
   - login() -> None：POST f"{base_url}/api/login"，json={"password": self.password}，timeout=self.timeout。
     * 200 → _logged_in=True 返回；401/403 → 抛 EvoiceAuthError("evoice 口令失效，请修改本地配置", code="AUTH_FAILED")；
     * 网络异常（requests.RequestException 及 OSError）→ EvoiceUnavailableError("evoice 服务不可达", code="SERVICE_UNAVAILABLE")。
   - transcribe(wav_bytes: bytes, asr_id: str = "", filename: str = "audio.wav") -> str：
     * 若 not self._logged_in：调用 login() 一次（失败直接抛出，绝不循环重试、不得在同一调用里二次登录）；
     * POST f"{base_url}/api/transcribe"，files={"file": (filename, wav_bytes, "audio/wav")}，data={"asr_id": asr_id}，stream=True，timeout=self.timeout；
     * 状态码 401（及 403）→ 抛 EvoiceAuthError（code="AUTH_FAILED"），不得重新 login()；
     * 其它非 200 状态 → 抛 EvoiceError(f"evoice 转写失败: HTTP {status}", code="TRANSCRIBE_FAILED")；
     * 网络异常 → EvoiceUnavailableError(code="SERVICE_UNAVAILABLE")；
     * 解析 SSE：用 resp.iter_lines(decode_unicode=True)；只处理以 "data:" 开头的行（strip 后），去掉前缀再 json.loads：
         dict 含 "delta" → 取 delta.get("text","") 追加；
         dict 含 "error" → 抛 EvoiceError(f"evoice 转写失败: {msg}", code="TRANSCRIBE_FAILED")；
         dict 含 "done" 为真 → 结束循环；
       返回 "".join(parts).strip()。
4. create_client(config: dict) -> EvoiceClient：返回 EvoiceClient(config["evoice_url"], config["evoice_password"])。
5. 源码里不得出现任何明文口令字面量（password 参数无默认值，测试会断言 EvoiceClient(url) 抛 TypeError）。
6. voice_service/evaluator.py 的 call_llm：把第 51 行附近的 `requests.post(...)` 改为使用局部 Session 并设 trust_env=False，例如：
       sess = requests.Session(); sess.trust_env = False
       resp = sess.post(url, json=payload, headers=headers, timeout=cfg["llm_timeout"])
   其余 evaluator.py 内容一律不要改动；改完必须重跑 test_t4_evaluator.py 确认仍全通过。
7. 环境已装 requests（voice_service\.venv）。不要修改其它文件，不要装新依赖。
8. 注意调试纪律：不要反复用完全相同的命令试探；若自测出现异常，先完整读报错和源码定位原因，再改代码重跑。

【测试用例集】voice_service/tests/test_t6_evoice_client.py（内置本地 mock evoice HTTP 服务，走真实 socket，不依赖 18000 在线）；回归 test_t4_evaluator.py

【验收标准】
- 用 run_test 运行 voice_service/tests/test_t6_evoice_client.py 全部通过；
- 用 run_test 运行 voice_service/tests/test_t4_evaluator.py 仍全部通过。

【禁止事项】
- 不得修改任何测试文件或其它模块（evaluator.py 仅限 call_llm 代理绕过的改动）；不得触碰 build.py、config.yaml、src/、templates/；
- 不得跳过自测；全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
