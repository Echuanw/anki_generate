# 重要执行约束（最高优先级）
1. 你只能通过 API 返回的 tool_calls 字段调用工具；**严禁**在普通回复正文中输出或编造任何“工具调用说明”“工具调用记录”“返回结果”之类的文本（上一轮你就是这样跑偏的）。
2. 第一轮请直接发起 tool_calls：先 read_file 任务说明中列出的 5 个文件/区间（test_t19_stream_pipeline.py、test_t5_recorder.py 指定区间、recorder.py、server.py、chunking.py），每个只读一次。
3. 读完立即用 edit_file 修改 recorder.py / server.py，然后 run_test 跑测试，不得反复搜索无关关键词。
4. 不要求你一次性读完所有东西；按步骤做，最多 25 轮内完成并汇报。

# 任务 T19：边录边分片转写 + 重叠尾片 + LLM 合并 + 丢弃语义（recorder + server）

## 背景
T18 已完成（`src/voice_service/chunking.py`、配置 300s/120s/420s 已提交，commit `0a69c0a`）。
本任务实现「边录边转写」：录音进行中累计音频，每满 60 秒立刻把 `[起点, 起点+60s]` 切片送 evoice（后台串行，不阻塞录音），相邻片 5 秒重叠、步长 55 秒；录音结束再补送尾片（从下一片起点到录音结尾）；`/record_submit` 等待所有分片完成 → 多片时用 `chunking.merge_transcripts` 让大模型合并去重 → 再用合并文本判分；`/record_discard`（待确认点否/录音中取消）丢弃已提前转写的结果，不合并、不判分。

## 阅读清单（每个文件只读 1 次，禁止整读 test_t7_server.py）
- `tests/voice/test_t19_stream_pipeline.py`（**唯一核心契约**，全文）
- `tests/voice/test_t5_recorder.py` 只读 `start_line=240, end_line=285`（on_block 两个新用例）
- `src/voice_service/recorder.py`（全文，135 行）
- `src/voice_service/server.py`（全文，376 行）
- `src/voice_service/chunking.py`（全文，234 行，直接用其公开函数，不要改其签名）

## 改动 1：`src/voice_service/recorder.py`
- `record_wav` 增加关键字参数 `on_block=None`（放在 `on_tick` 之后）。
- 每读到一个非空块并 `chunks.append(data)`、累计 `elapsed` 后（在静音/上限/should_stop 停止判断之前），若 `on_block is not None` 则调用 `on_block(data)`（data 为该次 read 的 float32 ndarray，形状 `(frames, channels)`；最后一块也要回调）。
- 旧行为与参数校验、异常包装保持原样。

## 改动 2：`src/voice_service/server.py`

### 2.1 录音调用兼容
- 默认 recorder：`_default_recorder(max_seconds, should_stop=None, on_block=None)`，把 `on_block=on_block` 透传 `record_wav`。
- 调用 recorder 时用 `inspect.signature(recorder)` 判断是否存在名为 `on_block` 的参数：有则 `recorder(max_s, should_stop=_should_stop, on_block=_on_block)`；没有则按旧签名 `recorder(max_s, should_stop=_should_stop)`（旧测试的注入假录音器没有 on_block 参数，必须兼容）。

### 2.2 状态与后台工作线程（都在 `create_app` 内）
- `queue.Queue` + 单个全局 daemon 工作线程（首次需要时惰性启动），串行执行任务 `(state, idx, wav_bytes)`：调 `evoice_client.transcribe(wav_bytes)`；成功把文本存到 `state`，异常把异常对象存到 `state`；无论成功/异常都递减 `state.pending` 并 notify 条件变量；若 `state.discarded` 为 True 则丢弃结果（不保存）。工作线程必须捕获所有异常，不能退出。
- 每个录音一个状态对象（建议小类 `_Recording`）：字段含 `lock=threading.Lock()`、`cond=threading.Condition(lock)`、`blocks: list`、`total_frames: int`、`next_idx: int`、`texts: dict[int,str]`、`errors: dict[int,Exception]`、`pending: int`、`discarded: bool`、`windows: list[(start,end)]`（已派发窗口秒区间，可选，用于合并提示）。方法：`slice_frames(start_frame, end_frame)`（按块切片拼接并保持 (frames,) 或 (frames,ch) 形状）、`wait_done()`（等 `pending==0`）、`first_error()`（按 idx 升序返回第一个异常）。
- 采样率约定：录音为 16000Hz；帧数 = `int(round(秒 * 16000))`；块可能是 1 维 `(frames,)` 或 2 维 `(frames, channels)`，按 `block.shape[0]` 计帧；切片用 `chunking.wav_bytes_from_frames(frames, 16000)` 生成 WAV 字节。
- 常量：`_CHUNK_SECONDS=60.0`、`_OVERLAP_SECONDS=5.0`、`_STEP_SECONDS=55.0`、`_RECORD_SR=16000`。

### 2.3 流式派发（录音器支持 on_block）
- `on_block(block)` 回调里（持锁保护）追加 audio 并按块帧数累加 `total_frames`；循环检查下一个完整窗口 `idx=next_idx`：窗口帧区间 `[int(round(idx*55*16000)), int(round(idx*55*16000 + 60*16000))]`；只要 `total_frames >= end_frame`：切帧转 WAV、`state.pending += 1`、下一序号 +1、把任务入队；否则停止循环。
- 录音返回后做 `finalize(state)`：
  1. 补齐所有 `end_frame <= total_frames` 但尚未派发的完整窗口（防御性）；
  2. 尾片：若 `state.pending == 0 且 next_idx == 0`（还没派发过任何完整窗口，即总时长 <= 60s）：尾片 `[0, total_frames]`；否则若 `total_frames > 最后派发窗口的 end_frame` 且 `下一窗口起点帧 < total_frames`：尾片 `[下一窗口起点帧, total_frames]`；否则不派发。尾片同样入队并 `pending += 1`；窗口秒区间记入 `state.windows`。
  - 例：130s → [0,60],[55,115],[110,130]；100s 手动停 → [0,60],[55,100]；30s → [0,30]；正好 60s → 仅 [0,60]。
  - 若 `state.discarded` 已为 True：不派发任何分片/尾片。

### 2.4 旧签名录音器（无 on_block）
- 录音返回 WAV 后：尝试 `parts = chunking.split_wav(wav)`；若抛 `ValueError`（假 WAV 字节）则 `parts = [wav]` 原样单片。
- 按顺序把 `parts` 入队（`pending += 1` 每片）；单片 `[wav]` 时必须**原样字节**传给 `evoice_client.transcribe(wav)`（旧测试断言 `ev.calls == [WAV]`）。

### 2.5 `/record_start`
- 保留现有 early_stops/discarded_ids/stop_events/pending 逻辑与错误码；创建状态对象并登记 `active_states[rid] = state`；`on_block` 传入；录音异常 → 清理状态返回 503 RECORD_FAILED（同旧文案）。
- 录音正常结束 → `finalize(state)`（若未 discarded）→ 若被 discarded（`rid in discarded_ids` 或 `state.discarded`）：清理、返回 `{"ok": True, "discarded": True}`；否则把状态存入 `pending_states[rid] = state`（替代原来的 `pending_wavs`；超过 8 个时按插入顺序淘汰最旧的）并返回 `{"ok": True, "discarded": False}`。
- `/record_stop` 保持原逻辑（只认 `stop_events`）；`/record_discard` 额外要：把 `active_states[rid]` 的状态标记 `discarded=True`（清空 texts/errors）并 `cond.notify_all()`；`pending_states.pop(rid)` 也视为 removed。

### 2.6 `/record_submit`
- 先 `extract_card` 校验（失败 400，同样不消费状态）。
- `with record_lock: st = pending_states.pop(rid, None)`；None → 409 NO_RECORDING。
- `st.wait_done()`；若 `st.first_error()` 非空 → 按旧映射返回：`EvoiceAuthError`→401 AUTH_FAILED、`EvoiceUnavailableError`→503 SERVICE_UNAVAILABLE、`EvoiceError`→502 TRANSCRIBE_FAILED（error 非空），不调用 llm。
- 否则按 idx 顺序取 `fragments = [st.texts[i] for i in range(len(st.texts))]`（用 0..n-1 连续序号）；`transcript = chunking.merge_transcripts(fragments, llm_call=llm_call, config=cfg, windows=st.windows or None)`；
- `evaluate_card(req.front_html, req.back_html, transcript, config=cfg, llm_call=llm_call)`，返回 200 JSON；`AnswerExtractError`→400、其它异常→500（与旧 `_transcribe_and_score` 一致）。

### 2.7 `/record_and_evaluate`
- 走同样的「录音 →（流式或离线切片）→ 排队等待 → 合并 → 判分」流程（不需要丢弃语义）；无状态残留。`request_id` 的早期停止/手动 stop 逻辑照旧。
- 可把旧 `_transcribe_and_score` 改为基于状态对象实现，减少重复。

## 测试与验收（禁止修改 tests/ 与 `src/voice_service/config.json`）
先跑本任务相关：
```
.venv-voice/Scripts/python.exe -m pytest tests/voice/test_t19_stream_pipeline.py tests/voice/test_t5_recorder.py tests/voice/test_t7_server.py -q
```
全部通过后跑全量：
```
.venv-voice/Scripts/python.exe -m pytest tests/voice -q
```
（应 ~183+ 全绿；若失败只修 `recorder.py`/`server.py`，不要动 tests/。）
完成后简短汇报改动文件与两条测试通过数。注意：严禁 `run_cmd` 用 findstr/type 读源码，必须用 `read_file` + `edit_file`。
