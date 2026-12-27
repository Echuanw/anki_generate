"""T5 用例：录音采集（F4）。

被测模块：voice_service/recorder.py
契约：
  - RecorderError(RuntimeError)
  - record_wav(*, samplerate=16000, channels=1, device=None, max_seconds=60.0,
               silence_stop_seconds=30.0, silence_threshold=0.006, block_seconds=0.1,
               stream_factory=None, should_stop=None, on_tick=None) -> bytes
      返回 16bit PCM WAV 字节（soundfile 写入，samplerate/channels 与入参一致）。
      * stream_factory(samplerate=..., channels=..., device=...) -> 流对象；
        流对象需提供 .start()、.read(frames) 返回 (data, overflowed)，data 为 float32 ndarray（形状 (frames, channels)）；
        以及 .close()。stream_factory 为 None 时用 sounddevice.InputStream(samplerate=, channels=, dtype="float32", device=device)。
      * 无论正常结束还是异常，都要关闭流（close()）。
      * 读流前必须先调用 stream.start()：sounddevice 的 InputStream 创建后处于 stopped 状态，
        不 start 直接 read 会抛 PortAudioError「Stream is stopped [PaErrorCode -9983]」。
      * 循环：每次读 block_seconds 对应帧数；累计音频；计算该块 RMS（sqrt(mean(x^2))）：
           RMS < silence_threshold 记静音，否则清空静音计时；
           on_tick(elapsed_seconds) 若提供则在每块后调用（elapsed 为已录秒数，单调递增）；
           停止条件（任一满足即停）：静音累计 >= silence_stop_seconds（仅当 > 0 时启用）；已录 >= max_seconds；
           should_stop() 若提供且返回 True；流返回空块(frames==0)时亦停止。
      * 无论正常结束还是异常，都要关闭流（close()）。
      * max_seconds <= 0 → ValueError；silence_stop_seconds <= 0 表示禁用静音自动结束（不报错）。
      * stream_factory / 读流抛异常 → 抛 RecorderError，消息需包含「录音设备」字样并保留原始异常信息。
  - 测试全部用注入的假音频源，不依赖真实麦克风（仅 1 个用例验证非法设备索引的报错包装）。
"""
from __future__ import annotations

import io

import numpy as np
import pytest
import soundfile as sf

from voice_service import recorder
from voice_service.recorder import RecorderError, record_wav

SR = 16000
BLOCK = 0.1
FRAMES = int(SR * BLOCK)


def _tone(frames: int = FRAMES, amp: float = 0.5) -> np.ndarray:
    t = np.arange(frames, dtype=np.float32) / SR
    return (amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32).reshape(-1, 1)


def _silence(frames: int = FRAMES) -> np.ndarray:
    return np.zeros((frames, 1), dtype=np.float32)


class FakeStream:
    """模拟 sounddevice.InputStream：按块返回数据；未 start 就 read 按真实行为报错。"""

    def __init__(self, blocks, **kwargs):
        self.blocks = list(blocks)
        self.kwargs = kwargs
        self.started = False
        self.closed = False
        self.reads = 0

    def start(self):
        self.started = True

    def read(self, frames):
        if not self.started:
            raise RuntimeError("Stream is stopped [PaErrorCode -9983]")
        self.reads += 1
        if self.blocks:
            blk = self.blocks.pop(0)
        else:
            blk = _silence(frames)
        if blk.shape[0] != frames:
            raise AssertionError(f"测试假流块长度 {blk.shape[0]} 与请求帧数 {frames} 不一致")
        return blk, False

    def close(self):
        self.closed = True


def _factory(stream_holder, blocks):
    def factory(samplerate, channels, device):
        s = FakeStream(blocks)
        s.kwargs = {"samplerate": samplerate, "channels": channels, "device": device}
        stream_holder.append(s)
        return s

    return factory


def _read_wav(wav_bytes: bytes):
    data, sr = sf.read(io.BytesIO(wav_bytes), dtype="float32")
    info = sf.info(io.BytesIO(wav_bytes))
    return data, sr, info


def test_wav_format_16k_mono_pcm16():
    holder = []
    blocks = [_tone() for _ in range(3)] + [_silence() for _ in range(20)]
    wav = record_wav(
        stream_factory=_factory(holder, blocks),
        silence_stop_seconds=0.5,
        max_seconds=10.0,
        silence_threshold=0.006,
        block_seconds=BLOCK,
    )
    assert isinstance(wav, (bytes, bytearray)) and wav[:4] == b"RIFF"
    assert holder[0].started is True, "读流前必须先调用 stream.start()"
    data, sr, info = _read_wav(wav)
    assert sr == 16000
    assert info.channels == 1
    assert info.subtype == "PCM_16"
    assert data.ndim == 1
    assert info.frames > 0


def test_silence_triggers_auto_stop():
    holder = []
    # 0.5s 有声 + 之后全静音；静音阈值 0.5s → 应在约 1.0s 内自动停
    blocks = [_tone() for _ in range(5)] + [_silence() for _ in range(50)]
    wav = record_wav(
        stream_factory=_factory(holder, blocks),
        silence_stop_seconds=0.5,
        max_seconds=30.0,
        silence_threshold=0.006,
        block_seconds=BLOCK,
    )
    data, sr, info = _read_wav(wav)
    dur = info.frames / sr
    assert 0.8 <= dur <= 1.4, f"静音自动停止时长异常: {dur:.2f}s"
    assert holder[0].closed


def test_max_seconds_stops_recording():
    holder = []
    blocks = [_tone() for _ in range(100)]  # 一直有声
    wav = record_wav(
        stream_factory=_factory(holder, blocks),
        max_seconds=1.0,
        silence_stop_seconds=5.0,
        block_seconds=BLOCK,
    )
    data, sr, info = _read_wav(wav)
    dur = info.frames / sr
    assert 0.9 <= dur <= 1.15, f"达到最长时长应停止: {dur:.2f}s"
    assert holder[0].closed


def test_manual_stop_and_on_tick():
    holder = []
    ticks: list[float] = []
    wav = record_wav(
        stream_factory=_factory(holder, [_tone() for _ in range(100)]),
        max_seconds=30.0,
        silence_stop_seconds=5.0,
        block_seconds=BLOCK,
        on_tick=ticks.append,
        should_stop=lambda: len(ticks) >= 3,
    )
    data, sr, info = _read_wav(wav)
    dur = info.frames / sr
    assert 0.2 <= dur <= 0.5, f"手动停止应及早结束: {dur:.2f}s"
    assert len(ticks) >= 3
    assert all(b > a for a, b in zip(ticks, ticks[1:])), "on_tick 的 elapsed 应单调递增"
    assert holder[0].closed


def test_noise_below_threshold_counts_as_silence():
    holder = []
    quiet = (np.full((FRAMES, 1), 1e-4, dtype=np.float32))
    blocks = [_tone() for _ in range(3)] + [quiet for _ in range(30)]
    wav = record_wav(
        stream_factory=_factory(holder, blocks),
        silence_stop_seconds=0.4,
        max_seconds=20.0,
        silence_threshold=0.006,
        block_seconds=BLOCK,
    )
    data, sr, info = _read_wav(wav)
    dur = info.frames / sr
    assert dur <= 1.0, f"低能量噪声应按静音处理: {dur:.2f}s"


def test_stream_factory_error_wrapped_as_recorder_error():
    def bad_factory(samplerate, channels, device):
        raise OSError("Invalid input device")

    with pytest.raises(RecorderError) as ei:
        record_wav(stream_factory=bad_factory, device=-1, max_seconds=1.0)
    msg = str(ei.value)
    assert "录音设备" in msg
    assert "Invalid input device" in msg


def test_invalid_device_index_real_factory_raises_recorder_error():
    with pytest.raises(RecorderError):
        record_wav(device=-999, max_seconds=0.2, silence_stop_seconds=5.0)


def test_stream_read_error_wrapped_and_stream_closed():
    """回归：read 抛「Stream is stopped」类错误时必须包装为 RecorderError 并关闭流。"""

    class BadStream(FakeStream):
        def read(self, frames):
            raise RuntimeError("Stream is stopped [PaErrorCode -9983]")

    holder = []

    def factory(samplerate, channels, device):
        s = BadStream([])
        holder.append(s)
        return s

    with pytest.raises(RecorderError) as ei:
        record_wav(stream_factory=factory, max_seconds=1.0)
    msg = str(ei.value)
    assert "录音设备" in msg and "Stream is stopped" in msg
    assert holder[0].started is True
    assert holder[0].closed is True


def test_stream_start_error_wrapped_and_stream_closed():
    class BadStartStream(FakeStream):
        def start(self):
            raise RuntimeError("Error starting stream")

    holder = []

    def factory(samplerate, channels, device):
        s = BadStartStream([])
        holder.append(s)
        return s

    with pytest.raises(RecorderError) as ei:
        record_wav(stream_factory=factory, max_seconds=1.0)
    assert "录音设备" in str(ei.value)
    assert holder[0].closed is True


def test_silence_stop_default_30s_triggers_auto_stop():
    """默认阈值为 30 秒：连续静音满 30 秒才自动结束（不传 silence_stop_seconds）。"""
    holder = []
    blocks = [_tone() for _ in range(5)] + [_silence() for _ in range(400)]
    wav = record_wav(
        stream_factory=_factory(holder, blocks),
        max_seconds=120.0,
        silence_threshold=0.006,
        block_seconds=BLOCK,
    )
    _, sr, info = _read_wav(wav)
    dur = info.frames / sr
    assert 30.3 <= dur <= 31.2, f"默认 30 秒静音自动停时长异常: {dur:.2f}s"
    assert holder[0].closed


def test_silence_stop_zero_disables_auto_stop():
    """silence_stop_seconds<=0 仍可作为显式禁用：长静音不会提前停录。"""
    holder = []
    blocks = [_tone() for _ in range(3)] + [_silence() for _ in range(200)]
    wav = record_wav(
        stream_factory=_factory(holder, blocks),
        max_seconds=2.0,
        silence_stop_seconds=0,
        silence_threshold=0.006,
        block_seconds=BLOCK,
    )
    data, sr, info = _read_wav(wav)
    dur = info.frames / sr
    assert 1.9 <= dur <= 2.15, f"静音禁用时应录满 max_seconds 才停: {dur:.2f}s"
    assert holder[0].closed


def test_invalid_parameters_raise_value_error():
    holder = []
    with pytest.raises(ValueError):
        record_wav(stream_factory=_factory(holder, []), max_seconds=0)
    with pytest.raises(ValueError):
        record_wav(stream_factory=_factory(holder, []), block_seconds=0)


# ------------------------- T19：on_block 流式回调 ------------------------- #
def test_on_block_receives_each_block_in_order_before_stop():
    holder = []
    tones = [_tone() for _ in range(3)]
    blocks = tones + [_silence() for _ in range(20)]
    seen = []

    def on_block(b):
        seen.append(np.array(b, copy=True))

    wav = record_wav(
        stream_factory=_factory(holder, blocks),
        silence_stop_seconds=0.5,
        max_seconds=10.0,
        silence_threshold=0.006,
        block_seconds=BLOCK,
        on_block=on_block,
    )
    assert len(seen) == holder[0].reads, "每个 read 块都应回调一次 on_block（含最后一块）"
    assert len(seen) >= 3
    for got, exp in zip(seen[:3], tones):
        assert got.shape == exp.shape and got.dtype == np.float32
        assert np.allclose(got, exp)
    data, sr, info = _read_wav(wav)
    assert info.frames == sum(x.shape[0] for x in seen)
    assert np.allclose(np.concatenate([x.reshape(-1) for x in seen]), data, atol=1e-4)


def test_on_block_optional_default_unchanged():
    holder = []
    blocks = [_tone() for _ in range(3)] + [_silence() for _ in range(20)]
    wav = record_wav(
        stream_factory=_factory(holder, blocks),
        silence_stop_seconds=0.5,
        max_seconds=10.0,
        silence_threshold=0.006,
        block_seconds=BLOCK,
    )
    assert wav[:4] == b"RIFF" and holder[0].closed is True
