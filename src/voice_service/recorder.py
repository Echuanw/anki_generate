"""录音采集模块（F4 / T5）。

职责：
- 用 sounddevice 采集 16kHz 单声道音频，输出 16bit PCM WAV 字节；
- 停止策略：能量静音自动停（VAD 简化版）、手动停（should_stop 回调）、最长时长上限；
- 支持注入 stream_factory 假音频源，便于离线测试（不依赖真实麦克风）。

契约见 voice_service/tests/test_t5_recorder.py 与 docs/语音判题/02_语音识别模块.md 第 4 节。
"""
from __future__ import annotations

import io
from typing import Callable, List, Optional

import numpy as np
import soundfile as sf

__all__ = ["RecorderError", "record_wav"]


class RecorderError(RuntimeError):
    """录音设备打开 / 读取失败时抛出的异常。"""


def record_wav(
    *,
    samplerate: int = 16000,
    channels: int = 1,
    device: Optional[int] = None,
    max_seconds: float = 60.0,
    silence_stop_seconds: float = 2.0,
    silence_threshold: float = 0.006,
    block_seconds: float = 0.1,
    stream_factory: Optional[Callable[..., object]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    on_tick: Optional[Callable[[float], None]] = None,
    on_block: Optional[Callable[[np.ndarray], None]] = None,
) -> bytes:
    """录音并返回 WAV 字节（PCM_16）。

    参数：
        samplerate / channels / device：透传给流工厂或 sounddevice.InputStream。
        max_seconds：最长录音时长（秒），达到即停。
        silence_stop_seconds：静音累计达到该时长即自动停。
        silence_threshold：块 RMS 低于该值视为静音。
        block_seconds：每块读取时长（秒）。
        stream_factory：可选，签名 (samplerate=, channels=, device=) -> 流对象；
            流对象需提供 .start()、.read(frames) -> (data, overflowed) 与 .close()。
            为 None 时用 sounddevice.InputStream(dtype="float32")。
            （注意：sounddevice 的 InputStream.read() 不会自动启动流，未 start() 时
            PortAudio 会报 "Stream is stopped [PaErrorCode -9983]"，故读完前必须先 start()。）
        should_stop：可选，每块后调用，返回 True 则手动停止。
        on_tick：可选，每块后调用 on_tick(elapsed_seconds)，elapsed 单调递增。

    异常：
        ValueError：max_seconds <= 0 或 silence_stop_seconds <= 0 或 block_seconds <= 0。
        RecorderError：流工厂或读流抛异常（消息含「录音设备」并保留原始异常信息）。
    """
    if max_seconds <= 0:
        raise ValueError(f"max_seconds 必须为正数，收到 {max_seconds}")
    if silence_stop_seconds <= 0:
        raise ValueError(f"silence_stop_seconds 必须为正数，收到 {silence_stop_seconds}")
    if block_seconds <= 0:
        raise ValueError(f"block_seconds 必须为正数，收到 {block_seconds}")

    frames_per_block = int(round(samplerate * block_seconds))
    block_seconds_actual = frames_per_block / samplerate

    if stream_factory is None:
        import sounddevice  # 延迟 import，便于离线测试

        def stream_factory(samplerate, channels, device):  # noqa: F811
            return sounddevice.InputStream(
                samplerate=samplerate,
                channels=channels,
                dtype="float32",
                device=device,
            )

    stream = None
    chunks: List[np.ndarray] = []
    try:
        stream = stream_factory(samplerate=samplerate, channels=channels, device=device)
        # sounddevice 的 InputStream 创建后处于 stopped 状态，必须先 start() 才能 read()
        stream.start()
        silence_accum = 0.0
        elapsed = 0.0
        while True:
            data, _overflowed = stream.read(frames_per_block)
            data = np.asarray(data)
            if data.shape[0] == 0:
                break  # 空块：流结束
            chunks.append(data)
            elapsed += block_seconds_actual

            if on_block is not None:
                on_block(data)

            rms = float(np.sqrt(np.mean(np.square(data, dtype=np.float64))))
            if rms < silence_threshold:
                silence_accum += block_seconds_actual
            else:
                silence_accum = 0.0

            if on_tick is not None:
                on_tick(elapsed)

            if silence_accum >= silence_stop_seconds:
                break
            if elapsed >= max_seconds:
                break
            if should_stop is not None and should_stop():
                break
    except RecorderError:
        raise
    except Exception as exc:
        raise RecorderError(f"录音设备打开/读取失败: {exc}") from exc
    finally:
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass

    if not chunks:
        audio = np.zeros((0, channels), dtype=np.float32)
    else:
        audio = np.concatenate(chunks, axis=0).astype(np.float32)

    buf = io.BytesIO()
    with sf.SoundFile(
        buf,
        mode="w",
        format="WAV",
        samplerate=samplerate,
        channels=channels,
        subtype="PCM_16",
    ) as f:
        f.write(audio)
    return buf.getvalue()