# 任务 T18（重试版：严格限制阅读范围，避免大文件上下文）

## 目标（只改/建下列 6 个文件 + 新建 1 个模块）
1. `src/voice_service/config.py`：`DEFAULT_CONFIG` 中 `"max_record_seconds": 300`、`"llm_timeout": 120`（只改这两个值）。
2. `src/voice_service/config.example.json`：`"max_record_seconds": 300`、`"llm_timeout": 120`（其余不动，`evoice_password` 保持空串）。
3. `src/anki_addon/config.json`：`"request_timeout": 420`、`"max_record_seconds": 300`。
4. `src/anki_addon/controller.py`：
   - `DEFAULT_ADDON_CONFIG`（约第 39-45 行）：`"request_timeout": 420`、`"max_record_seconds": 300`；
   - `TaskManager.__init__`（约第 449 行）：`max_seconds: float = 60` 改为 `max_seconds: float = 300`。
   - 其它一行都不要动。
5. 新建 `src/voice_service/chunking.py`：按 `tests/voice/test_t18_chunking.py` 顶部契约实现 7 个公开符号：
   `CHUNK_SECONDS=60.0`、`OVERLAP_SECONDS=5.0`、`plan_windows`、`split_wav`、`wav_bytes_from_frames`、`build_merge_messages`、`fallback_merge`、`merge_transcripts`。

## 阅读清单（严格只读这些，读 1 次即可；禁止整读 controller.py、不要读其它文件）
- `tests/voice/test_t18_chunking.py`（全文）
- `src/voice_service/config.py`（全文）
- `src/voice_service/config.example.json`（全文）
- `src/anki_addon/config.json`（全文）
- `src/anki_addon/controller.py` 只用区间读两次：`start_line=35, end_line=50` 与 `start_line=440, end_line=458`（read_file 支持 start_line/end_line）。

## 实现要点（tests/voice/test_t18_chunking.py 是唯一契约）
- `chunking.py` 仅用标准库 + `numpy` + `soundfile`；`merge_transcripts` 在 `llm_call is None` 时 `from voice_service.evaluator import call_llm` 并调用 `call_llm(messages, config)`。
- `split_wav`：`soundfile.read` 从 `io.BytesIO(wav_bytes)`（`dtype="float32"`）；总时长 `<= chunk_seconds + 1e-6` 时 `return [wav_bytes]`；否则按 `plan_windows` 秒区间换算采样点切片，`soundfile.write(io.BytesIO(), chunk, samplerate, format="WAV", subtype="PCM_16")` 重编码（单声道一维、多声道二维，保持原采样率/声道）；无法解析抛 `ValueError`。
- `plan_windows` 参数非法（total<0、chunk<=0、overlap<0、overlap>=chunk）抛 `ValueError`；`total==0` 返回 `[]`。
- `build_merge_messages(fragments, windows=None)`：空片段抛 `ValueError`；返回 system+user 两条消息，user 含「重叠」「5 秒」、「不得编造」「遗漏」「纯文本」、按顺序的 `【片段1】`… 与片段文本；windows 非空时附「时间 0-60 秒」这类区间（测试断言子串 `"0-60"`、`"55-115"`、`"110-130"`）。
- `fallback_merge`：忽略空白片段，相邻片段找最大后缀=前缀重叠合并，无重叠直接相连，返回 strip 文本。
- `merge_transcripts`：过滤空白；空→`""`；单片→直接返回且不调 llm；多片→`llm_call(build_merge_messages(...))`，异常或空白返回 `fallback_merge`，成功返回 `str(out).strip()`。

## 验收（禁止改 tests/ 与 `src/voice_service/config.json`）
```
.venv-voice/Scripts/python.exe -m pytest tests/voice/test_t18_chunking.py tests/voice/test_t1_config.py tests/voice/test_t8_plugin.py tests/voice/test_t7_server.py tests/voice/test_t10_client.py tests/voice/test_t11_back.py -q
```
不要运行全量 `tests/voice`（T19 用例尚未实现，会失败）。通过后简短汇报修改文件与通过数。
