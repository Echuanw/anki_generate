【任务编号】T5（所属 Feature F4：语音采集与转写）
【目标】实现录音采集模块：16kHz 单声道 WAV，支持静音自动停、手动停、最长时长，且可注入假音频源离线测试。

工作目录：D:\Dev_Workspace\anki_generate（项目根）

【涉及文件（只能创建以下文件）】
- voice_service/recorder.py

【必须先读】
- voice_service/tests/test_t5_recorder.py（验收用例，只读，禁止修改）
- docs/语音判题/02_语音识别模块.md 第 4 节

【实现要点】
1. 导出：RecorderError(RuntimeError)、record_wav(*, samplerate=16000, channels=1, device=None,
   max_seconds=60.0, silence_stop_seconds=2.0, silence_threshold=0.006, block_seconds=0.1,
   stream_factory=None, should_stop=None, on_tick=None) -> bytes。
2. 流工厂：stream_factory 不为 None 时调用 stream_factory(samplerate=samplerate, channels=channels, device=device)；
   为 None 时用 sounddevice.InputStream(samplerate=samplerate, channels=channels, dtype="float32", device=device)（延迟 import sounddevice）。
   流对象按 sounddevice 约定：.read(frames) 返回 (data, overflowed)，data 为 float32 ndarray 形状 (frames, channels)；.close() 关闭。
3. 参数校验：max_seconds <= 0 或 silence_stop_seconds <= 0 → 抛 ValueError；block_seconds <= 0 → ValueError。
4. 采集循环：
   - 每块帧数 = int(round(samplerate * block_seconds))；
   - 读块、追加到已录列表；计算该块 RMS = sqrt(mean(block^2))（用 numpy）；
   - RMS < silence_threshold → 静音累计 += 该块时长，否则静音累计清零；
   - 每块后若 on_tick 提供 → on_tick(elapsed_seconds)（elapsed = 已录块总时长，单调递增）；
   - 停止条件（任一满足）：静音累计 >= silence_stop_seconds；elapsed >= max_seconds；should_stop() 返回 True；读到空块（len==0）。
   - 无论正常或异常，finally 中关闭流。
5. 任一异常（stream_factory 抛错、read 抛错）→ 捕获并抛 RecorderError，消息必须包含「录音设备」字样并带上原始异常信息（如 f"录音设备打开/读取失败: {exc}"）。
6. 输出 WAV：用 soundfile.SoundFile(io.BytesIO(), mode="w", samplerate=samplerate, channels=channels, subtype="PCM_16") 写入拼接后的 float32 数据（形状 (n, channels)），关闭后返回 BytesIO.getvalue()。
7. 环境已装 numpy、soundfile、sounddevice（voice_service\.venv，Python 3.12）。不要装新依赖，不要修改其它文件。

【测试用例集】voice_service/tests/test_t5_recorder.py（假流注入；含 1 个非法设备索引的真实 sounddevice 包装用例）

【验收标准】
- 在项目根用 run_test 运行 voice_service/tests/test_t5_recorder.py，全部通过（0 failed）。

【禁止事项】
- 不得修改任何测试文件或其它模块；不得触碰 build.py、config.yaml、src/、templates/；
- 不得跳过自测；全部通过后按「文件清单 + 测试结果 + 假设与疑虑」格式汇报。
