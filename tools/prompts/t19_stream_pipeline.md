# 任务 T19：边录边分片转写、重叠尾片、LLM 合并与丢弃语义（recorder + server）

## 背景
T18 已完成：`src/voice_service/chunking.py` 提供 `plan_windows / split_wav / wav_bytes_from_frames / build_merge_messages / fallback_merge / merge_transcripts`；配置已改为 300 秒 / llm_timeout 120 / 插件 request_timeout 420。
本任务实现「边录边转写」：录音超过 60 秒后立即把 60 秒片段送 evoice，录音结束时补送 5 秒重叠尾片，提交时用大模型合并去重再判分；待确认点「否」或录音中途取消则丢弃已提前转写的结果（不合并、不判分）。

## 必须先读的文件（只读，禁止修改 tests/）
- `tests/voice/test_t19_stream_pipeline.py`（本任务核心契约，全部场景以它为准）
- `tests/voice/test_t5_recorder.py` 末尾新增的 `test_on_block_*` 两个用例
- `tests/voice/test_t7_server.py`（旧契约必须继续全绿）
- `src/voice_service/server.py`、`src/voice_service/recorder.py`、`src/voice_service/chunking.py`（T18 已建）

## 改动 1：`src/voice_service/recorder.py`
- `record_wav` 增加关键字参数 `on_block: Optional[Callable[[np.ndarray], None]] = None`（放在 `on_tick` 之后即可）。
- 每读取一个非空块并追加到 `chunks` 后（在停止条件判断之前），若 `on_block is not None` 则调用 `on_block(data)`（`data` 即该次 `stream.read` 得到的 float32 数组，形状 `(frames, channels)`）。
- 旧行为（`on_block=None`）完全不变；`max_seconds/silence_stop_seconds/block_seconds` 校验与异常包装保持原样。

## 改动 2：`src/voice_service/server.py`（核心）

### 2.1 录音调用兼容
- `create_app` 的 `recorder` 注入签名保持 `recorder(max_seconds, should_stop=...)`；默认 recorder（`_default_recorder`）增加 `on_block=None` 形参并透传 `record_wav(..., on_block=on_block)`。
- 调用 recorder 时用 `inspect.signature` 判断其是否声明了 `on_block` 参数：有则传 `on_block=回调`，没有则按旧签名调用（调用后拿返回值 WAV）。

### 2.2 分片转写流水线（供 `/record_start` + `/record_submit` 与 `/record_and_evaluate` 共用）
建议在 `create_app` 内维护：
- 一个全局单后台工作线程（daemon，惰性启动，`queue.Queue` 串行消费）：每个任务为「某个录音状态 + 分片序号 + WAV 字节」，线程内调用 `evoice_client.transcribe(wav_bytes)`，把结果文本或异常记录到状态对象并唤醒等待者；单线程串行保证 evoice 调用顺序与分片顺序一致、不阻塞录音主线程。状态被丢弃（discarded）后，任务出队或在途完成时结果直接丢弃、不再保存。
- 每个进行中/待提交录音对应一个状态对象（用 `request_id` 关联）：保存累计的音频块列表与总帧数、`next_window_index`（下一完整窗口序号）、已派发的分片文本/异常表、`discarded` 标志、条件变量/锁、`wait_done()` 等待所有已派发分片结束。
- **流式回调**（录音器支持 `on_block` 时）：把每块 float32 数据追加到块列表并累加帧数；完整窗口 k（起点 `k*(60-5)=k*55` 秒、终点起点+60 秒，换算采样点：注意用录音实际采样率与声道，帧数按 `frames = int(round(秒*采样率))`；采样率从块形状无法直接得知，录音输出约定 16kHz 单声道，可按常量 16000，若块为 2 维按 `shape[0]` 取帧数）一旦 `总帧数 >= 窗口终点帧` 且尚未派发，就切出该窗口的帧（把块列表按帧区间切出→`np.concatenate` 后转二维/一维 float32）→ `chunking.wav_bytes_from_frames(slice_frames, 16000)` 成 WAV 字节 → 入队后台转写。
- **录音结束时**（在 `record_start` 的录音调用返回后、把状态放入暂存前；异常路径不进入）：
  - 先补派发所有满足「窗口终点 <= 总帧数」但尚未派发的完整窗口（因为 `on_block` 通常已及时派发，防御性补齐）；
  - 再判断尾片：下一个窗口起点帧 `start_next = next_window_index * 55 * 16000`，若「尚无任何已派发窗口且总时长 <= 60s」则尾片 = `[0, total]`；否则若 `总帧数 > 最后已派发窗口终点帧` 且 `start_next < 总帧数`，尾片 = `[start_next, 总帧数]`；否则不派发尾片（例如正好 60s/115s）。尾片同样切帧转 WAV 入队。
  - 结果：130s → 3 片（60/60/20），100s 手动停 → 2 片（60/45），30s → 1 片（30）。
- **旧签名录音器（无 on_block）**：录音返回 WAV 后，先尝试 `chunking.split_wav(wav)` 得到分片列表（按 60/5 默认参数）；`split_wav` 抛 `ValueError`（例如旧测试中的假 RIFF 字节）时视为单片段 `[wav]` 原样发送。然后按顺序把所有分片入队并记录到状态。注意 `test_t7_server.py` 旧用例断言 `ev.calls == [WAV]`（单片段原样字节）必须继续成立。
- 注意后台队列任务完成顺序与分片序号：即使串行也必须按分片序号数组保存结果，提交时按 0..n-1 顺序取文本。
- 错误：某分片转写抛异常则记录该异常（不重试）；提交时若任何分片有异常，按旧映射返回：`EvoiceAuthError`→401 `AUTH_FAILED`、`EvoiceUnavailableError`→503 `SERVICE_UNAVAILABLE`、`EvoiceError`→502 `TRANSCRIBE_FAILED`（error 非空），且不调用合并/判分大模型。

### 2.3 `/record_submit`
- 先做原有 `extract_card` 校验（失败 400 ANSWER_COUNT_MISMATCH，不消费暂存）。
- 取出暂存状态（无 → 409 409 文案沿用）；等待该状态所有已派发分片转写完成（`wait_done()`）。
- 按顺序收集片段文本 `fragments`（空串也保留？转写返回已 strip；过滤由 merge_transcripts 负责）。
- 合并：`transcript = chunking.merge_transcripts(fragments, llm_call=llm_call, config=cfg)`；单片段时该函数不会调用大模型（旧测试 `len(llm_calls) == 1` 必须保持）。
- 用 `transcript` 作为 `evaluate_card(front_html, back_html, transcript, config=cfg, llm_call=llm_call)` 的 transcript 判分并返回其 JSON（200）；其余异常映射与旧 `_transcribe_and_score` 一致（AnswerExtractError→400 ANSWER_COUNT_MISMATCH、其它→500 INTERNAL_ERROR）。

### 2.4 `/record_discard`
- 现有行为保持：置停止事件（若在录音）、移除暂存、登记 discarded 并返回 `{"ok": True, "discarded": bool(removed or ev is not None)}`。
- 增加：把对应状态标记 `discarded=True` 并唤醒等待者，清空其分片结果；此后该状态不再派发任何新分片、在途分片结果丢弃；不调用合并/判分大模型。`discarded_ids` / `early_stops` 机制保持，确保「丢弃先到、record_start 后到」仍直接返回 `{"ok": True, "discarded": True}` 且不开麦。
- 录音中途 discard：recorder 通过 should_stop 停止；结束后的收尾逻辑若发现状态已 discarded，不再派发尾片、不暂存，`record_start` 返回 `{"ok": True, "discarded": True}`。

### 2.5 `/record_and_evaluate`（旧兼容接口）
- 录音后走同一套「分片→逐片转写→合并→判分」流程（不含丢弃语义，保持原行为）；request_id/early_stops/record_stop 机制照旧。
- `_transcribe_and_score(wav, ...)` 可改造为「离线切片 + 排队等待 + 合并 + 判分」或直接复用状态对象，但必须让旧 `test_t7_server.py` 全部通过（含 130s 场景由新测试覆盖）。

## 约束与提醒
- 不要修改 `tests/` 下任何文件、不要修改 `src/voice_service/config.json`。
- 不要改 `chunking.py` 的公开函数签名；如需修 bug 可最小改动它。
- 并发/线程安全：多请求同时录音场景按 `request_id` 隔离状态；后台工作线程异常不得杀死线程（捕获后记录到分片异常并唤醒）。
- 旧测试里的 `_dead_cfg()` 使用 `DEFAULT_CONFIG`（max_record_seconds=300），`rec_calls == [300]` 断言依赖 T18 配置改动。

## 验收命令（禁止修改测试）
```
.venv-voice/Scripts/python.exe -m pytest tests/voice/test_t19_stream_pipeline.py tests/voice/test_t5_recorder.py tests/voice/test_t7_server.py -q
```
全部通过后，再运行全量确认无回归：
```
.venv-voice/Scripts/python.exe -m pytest tests/voice -q
```
若全量有失败，只修复属于 `src/voice_service/server.py` / `recorder.py` / `chunking.py` 实现范围的问题。

## 完成标准
两条命令全部通过（tests/ 与 config.json 未被修改）。汇报修改文件、两条命令的通过数。
