【任务编号】T21（所属 Feature F21：网络调用重试机制）
【目标】为 voice_service → evoice 与 voice_service → 本地 LLM 两条网络链路增加「超时/网络不可达」重试（指数退避 + 对称抖动），仅对超时与网络不可达重试，鉴权/业务错误不重试。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建/编辑以下文件）】
- src/voice_service/retry.py（新建：公共重试工具）
- src/voice_service/evoice_client.py（编辑：transcribe 接入重试）
- src/voice_service/evaluator.py（编辑：call_llm 接入重试）

【必须先读】
- tests/voice/test_t21_retry.py（验收用例，只读，禁止修改）——这是契约的唯一权威来源，逐条对齐
- src/voice_service/evoice_client.py
- src/voice_service/evaluator.py

【实现要点】
1. 新建 src/voice_service/retry.py，提供：
   - 常量：DEFAULT_MAX_RETRIES=2、DEFAULT_BASE_DELAY=5.0、DEFAULT_BACKOFF_FACTOR=2.0、DEFAULT_JITTER_RATIO=0.2；
   - 模块级默认钩子 `_default_sleep`（=time.sleep）与 `_default_uniform`（=random.uniform），便于测试 monkeypatch；
   - compute_delay(retry_index, *, base_delay=DEFAULT_BASE_DELAY, backoff_factor=DEFAULT_BACKOFF_FACTOR,
       jitter_ratio=DEFAULT_JITTER_RATIO, uniform=None) -> float：
       retry_index 从 1 开始；base = base_delay * (backoff_factor ** (retry_index - 1))；
       u = (uniform or _default_uniform)(-jitter_ratio, jitter_ratio)；返回 base * (1 + u)。
       即 retry_index=1 → 5s*(1±0.2)=[4,6]；retry_index=2 → 10s*(1±0.2)=[8,12]；retry_index=3 → 20s。
   - call_with_retry(fn, *, retry_exceptions, max_retries=DEFAULT_MAX_RETRIES,
       base_delay=DEFAULT_BASE_DELAY, backoff_factor=DEFAULT_BACKOFF_FACTOR,
       jitter_ratio=DEFAULT_JITTER_RATIO, sleep=None, uniform=None)：
       最多执行 max_retries+1 次 fn()；仅捕获 retry_exceptions 中的异常并重试，
       第 k 次重试（k=1..max_retries）前调用 (sleep or _default_sleep)(compute_delay(k, ...))；
       非 retry_exceptions 立即原样向上抛（不 sleep）；重试耗尽抛出最后一次异常；
       返回首次成功的 fn() 结果。

2. src/voice_service/evoice_client.py：
   - EvoiceClient.transcribe 的「POST /api/transcribe + SSE 解析」部分包成一次 callable，
     用 call_with_retry 包裹，retry_exceptions=(EvoiceUnavailableError,)，其余参数走默认；
   - ★关键：login 仍在重试循环外、仅「未登录时调用一次」，绝不因重试而重复 login
     （防触发 evoice 连错 3 次锁 IP；test_evoice_transcribe_retries_unavailable_then_succeeds
     断言 login_calls == 1）；
   - ★关键：SSE 流中途读超时（resp.iter_lines 期间抛 requests.RequestException / OSError）
     也必须转成 EvoiceUnavailableError 以纳入重试（当前代码 iter_lines 未捕获异常，需补 try/except：
     except (requests.RequestException, OSError) as exc: raise EvoiceUnavailableError("evoice 服务不可达") from exc）；
   - 401/403 → EvoiceAuthError（不重试）；SSE {"error": ...} / 非 200 → EvoiceError 基类（非 Unavailable，不重试）；
   - 不改变 EvoiceClient 构造函数签名、create_client、trust_env=False 等既有行为。

3. src/voice_service/evaluator.py：
   - call_llm 的「sess.post + raise_for_status + resp.json」包成一次 callable，
     用 call_with_retry 包裹，retry_exceptions=(requests.exceptions.Timeout, requests.exceptions.ConnectionError)；
   - ★注意：HTTPError（5xx/4xx，来自 raise_for_status）不在 retry_exceptions 中，因此 5xx 不重试
     （test_call_llm_5xx_not_retried 断言 calls == 1）；
   - 保留局部 Session + trust_env=False、timeout=cfg["llm_timeout"] 等既有行为；
   - 其余 evaluator.py 内容（evaluate_card / 降级 / 融合等）一律不要改动。

4. 环境已装 requests（项目根 .venv），仅用标准库 random/time 实现 retry.py，不要装新依赖。
5. 调试纪律：不要反复用相同命令试探；自测失败先完整读报错与源码定位再改。

【测试用例集】tests/voice/test_t21_retry.py（内置本地 mock evoice / LLM，走真实 socket，不依赖外部服务在线）
【回归】tests/voice 全量

【验收标准】
- 用 .venv/Scripts/python.exe -m pytest tests/voice/test_t21_retry.py -q 全部通过；
- 用 .venv/Scripts/python.exe -m pytest tests/voice -q 全量回归通过（原 286 用例 + 新增用例）。

【禁止事项】
- 不得修改 tests/voice 下任何测试文件；不得触碰 build.py、config/、src/anki_generate/、templates/、src/anki_addon/；
- 不得跳过自测；全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
