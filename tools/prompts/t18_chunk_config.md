# 任务 T18：5 分钟录音配置扩容 + 分片/合并纯逻辑模块 chunking.py

## 背景
用户要求把语音作答录音上限从 60 秒扩到 5 分钟（300 秒）。实测 evoice 的 `/api/transcribe` 对 WAV 超过 60 秒直接 400，因此需要在本地判分服务侧做「60 秒一片、5 秒重叠、步长 55 秒」的切片 + 逐片转写 + 大模型合并去重。本任务只做两件事：
1. 配置/默认值扩容（300 秒 / 大模型超时 120 秒 / 插件请求超时 420 秒）；
2. 新增纯逻辑模块 `src/voice_service/chunking.py`（规划窗口、WAV 切片、LLM 合并提示词与合并/降级函数）。

注意：`src/voice_service/config.json` 是本地真实配置，**禁止写入/修改**（规划方已改好）。

## 必须先读的测试与文档（只读，禁止修改测试）
- `tests/voice/test_t18_chunking.py`（本任务核心契约，全部函数签名与语义以此为准）
- `tests/voice/test_t1_config.py`、`tests/voice/test_t8_plugin.py`（配置默认值断言）
- `docs/语音判题/01_语音判题-可行性研究.md` 中 P-01 相关背景（可选）

## 改动清单

### 1) 配置与默认值
- `src/voice_service/config.py`：`DEFAULT_CONFIG` 里 `"max_record_seconds": 300`、`"llm_timeout": 120`。
- `src/voice_service/config.example.json`：对应改为 `"max_record_seconds": 300`、`"llm_timeout": 120`（文件其余字段不要动，`evoice_password` 必须保持空串）。
- `src/anki_addon/config.json`：`"request_timeout": 420`、`"max_record_seconds": 300`。
- `src/anki_addon/controller.py`：
  - `DEFAULT_ADDON_CONFIG` 里 `"request_timeout": 420`、`"max_record_seconds": 300`；
  - `TaskManager.__init__` 的 `max_seconds` 默认参数由 `60` 改为 `300`；其它逻辑不动。

### 2) 新建 `src/voice_service/chunking.py`
严格按 `tests/voice/test_t18_chunking.py` 顶部契约实现，导出：
- `CHUNK_SECONDS = 60.0`、`OVERLAP_SECONDS = 5.0`
- `plan_windows(total_seconds, chunk_seconds=60.0, overlap_seconds=5.0) -> list[tuple[float, float]]`
- `split_wav(wav_bytes, chunk_seconds=60.0, overlap_seconds=5.0) -> list[bytes]`
- `wav_bytes_from_frames(frames, samplerate) -> bytes`
- `build_merge_messages(fragments, windows=None) -> list[dict]`
- `fallback_merge(fragments) -> str`
- `merge_transcripts(fragments, *, llm_call=None, config=None, windows=None) -> str`

实现要点：
- 只用标准库 + `numpy` + `soundfile`（已在 requirements.txt 中）；不要引入新依赖。
- `split_wav`：用 `soundfile` 从 `io.BytesIO(wav_bytes)` 读（`dtype="float32"`）；整段时长 `<= chunk_seconds`（允许极小浮点误差，如 `<= chunk_seconds + 1e-6`）直接 `return [wav_bytes]`（同一字节内容）；否则按 `plan_windows` 的秒区间换算采样点切片，用 `soundfile.write(io.BytesIO(), chunk, samplerate, format="WAV", subtype="PCM_16")` 写回（保持原采样率与声道数，单声道写一维、多声道写二维）；解析失败（soundfile 抛异常或空数据）抛 `ValueError`。注意空音频（0 帧）也按解析失败或 ValueError 处理均可，但不得抛非 ValueError 异常。
- `wav_bytes_from_frames`：`frames` 为 float32 ndarray，形状 `(n,)` 或 `(n, channels)`；输出 WAV PCM_16 字节（采样率 = samplerate，声道数按形状）。
- `plan_windows`：先校验（`total_seconds < 0`、`chunk_seconds <= 0`、`overlap_seconds < 0`、`overlap_seconds >= chunk_seconds` 抛 `ValueError`）；`total_seconds == 0` 返回 `[]`；从 `start=0.0` 起 `end = min(start + chunk_seconds, total_seconds)` 追加，`end >= total_seconds - 1e-9` 时结束，否则 `start += chunk_seconds - overlap_seconds`。
- `build_merge_messages`：空片段列表抛 `ValueError`；返回两条消息（system + user），user 内容必须含「重叠」「5」（重叠秒数说明，可用常量 `OVERLAP_SECONDS` 拼出「5 秒重叠」）、「不得编造」「遗漏」「纯文本」、按顺序的 `【片段N】` 与片段文本；`windows` 非空时附每片时间范围（格式如 `时间 0-60 秒`，用整数或去尾零的简洁写法，能被测试断言 `"0-60"`、`"55-115"` 命中即可）。
- `fallback_merge`：过滤空白片段；相邻片段找最大重叠（`acc` 的后缀 == 下一片段的前缀，最大长度 k 满足 `1 <= k <= min(len(acc), len(next))`），有则只追加去掉前缀的部分，无则直接相连；返回 strip 后文本。
- `merge_transcripts`：过滤空白片段；空 → `""`；单片段 → 返回该片段（不调用 llm）；多片段 → 调用 `llm_call(messages)`（`llm_call` 为 `None` 时 `from voice_service.evaluator import call_llm` 并调用 `call_llm(messages, config)`）；`llm_call` 抛任何异常或返回非字符串/空白 → 返回 `fallback_merge(fragments)`；成功返回 `str(result).strip()`。

## 验收命令（只跑与本任务相关的测试；其余旧测试必须在下面列表中全部通过）
```
.venv-voice/Scripts/python.exe -m pytest tests/voice/test_t18_chunking.py tests/voice/test_t1_config.py tests/voice/test_t8_plugin.py tests/voice/test_t7_server.py tests/voice/test_t10_client.py tests/voice/test_t11_back.py -q
```
注意：`tests/voice/test_t19_stream_pipeline.py` 与 `test_t5_recorder.py` 里的 on_block 用例属于下一任务 T19，本任务期间会失败，**不要**运行全量 `tests/voice`，也不要修改它们或为此改动 recorder/server。

## 完成标准
上述命令全部通过（禁止修改 tests/ 与 `src/voice_service/config.json`）。完成后汇报修改/新建的文件与测试通过数。
