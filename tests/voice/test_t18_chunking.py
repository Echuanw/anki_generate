"""T18 用例：60s 分片规划、切片与 LLM 合并（F10）。

被测模块：voice_service/chunking.py（纯逻辑，不依赖麦克风/网络）

契约：
  - 常量：CHUNK_SECONDS = 60.0，OVERLAP_SECONDS = 5.0
  - plan_windows(total_seconds, chunk_seconds=60.0, overlap_seconds=5.0) -> list[tuple[float, float]]
      * 首片从 0 开始，窗口长度不超过 chunk_seconds；相邻窗口起点步长为 chunk_seconds - overlap_seconds
        （即 60s 片、5s 重叠、步长 55s）；最后一窗结束于 total_seconds；
      * total_seconds == 0 返回 []；total_seconds <= chunk_seconds 返回 [(0.0, total_seconds)]；
      * total_seconds == 60 → [(0, 60)]；total_seconds == 60.5 → [(0, 60), (55, 60.5)]；
      * total_seconds == 300 → [(0,60),(55,115),(110,170),(165,225),(220,280),(275,300)]；
      * total_seconds < 0 或 chunk_seconds <= 0 或 overlap_seconds < 0 或 overlap_seconds >= chunk_seconds → ValueError。
  - split_wav(wav_bytes, chunk_seconds=60.0, overlap_seconds=5.0) -> list[bytes]
      * 解析 WAV（soundfile），按 plan_windows 的秒区间换算采样点，返回每片重新编码的 WAV 字节（PCM_16，
        保持原采样率与声道数）；
      * 整段时长 <= chunk_seconds 时返回 [wav_bytes]（原样返回，不重新编码）；
      * 输入无法解析为音频 → ValueError。
  - wav_bytes_from_frames(frames, samplerate) -> bytes
      * frames 为 float32 ndarray，形状 (n,) 或 (n, channels)；输出 WAV PCM_16 字节，采样率/声道数一致、帧数一致。
  - build_merge_messages(fragments, windows=None) -> list[dict]
      * 返回 [{"role": "system", "content": ...}, {"role": "user", "content": ...}]；
      * user 内容必须包含「重叠」说明（重叠秒数）、去重/不编造不遗漏/只输出纯文本的指令、
        按顺序包含每个片段文本（带【片段N】标识）；windows 非空时同时包含每片的时间范围（如 0-60 秒）；
      * fragments 为空 → ValueError。
  - fallback_merge(fragments) -> str
      * 确定性降级合并：按顺序拼接，相邻片段若存在「前片段后缀 == 后片段前缀」的最大重叠则去掉重复前缀；
        空串忽略；无重叠直接相连；结果首尾不含多余空白。
  - merge_transcripts(fragments, *, llm_call=None, config=None, windows=None) -> str
      * 过滤空白片段；无片段返回 ""；仅 1 个片段直接返回该片段（不调用 llm_call）；
      * 多片段调用 llm_call(messages)（llm_call 为 None 时调用 evaluator.call_llm(messages, config)），
        messages 由 build_merge_messages 生成；返回其输出 strip 后的文本；
      * llm_call 抛异常或返回空白 → 返回 fallback_merge(fragments)，不抛异常。
"""
from __future__ import annotations

import io

import numpy as np
import pytest
import soundfile as sf

from voice_service import chunking

SR = 16000


def _tone_wav(seconds: float, sr: int = SR, channels: int = 1) -> bytes:
    n = int(round(seconds * sr))
    t = np.arange(n, dtype=np.float32) / sr
    x = (0.2 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    if channels > 1:
        x = np.stack([x] * channels, axis=1)
    buf = io.BytesIO()
    sf.write(buf, x, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _read(wav: bytes):
    data, sr = sf.read(io.BytesIO(wav), dtype="float32")
    return data, sr


# ------------------------------ plan_windows ------------------------------ #
def test_plan_windows_300s_six_chunks_with_5s_overlap():
    assert chunking.CHUNK_SECONDS == 60.0
    assert chunking.OVERLAP_SECONDS == 5.0
    w = chunking.plan_windows(300)
    assert [(round(a, 3), round(b, 3)) for a, b in w] == [
        (0, 60),
        (55, 115),
        (110, 170),
        (165, 225),
        (220, 280),
        (275, 300),
    ]


@pytest.mark.parametrize(
    "total,expected",
    [
        (0, []),
        (30, [(0, 30)]),
        (60, [(0, 60)]),
        (60.5, [(0, 60), (55, 60.5)]),
        (115, [(0, 60), (55, 115)]),
        (130, [(0, 60), (55, 115), (110, 130)]),
    ],
)
def test_plan_windows_edge_cases(total, expected):
    w = chunking.plan_windows(total)
    assert [(round(a, 3), round(b, 3)) for a, b in w] == expected


def test_plan_windows_invariants_and_long_tail():
    total = 391.24
    w = chunking.plan_windows(total)
    assert w[0][0] == 0.0
    assert abs(w[-1][1] - total) < 1e-6
    for i, (a, b) in enumerate(w):
        assert 0 <= a < b <= total + 1e-6
        assert b - a <= 60.0 + 1e-6
        if i > 0:
            assert abs((a - w[i - 1][0]) - 55.0) < 1e-6
            assert abs((w[i - 1][1] - a) - 5.0) < 1e-6
    assert len(w) == 8 and w[-1][0] == pytest.approx(385.0) and w[-1][1] == pytest.approx(total)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"total_seconds": -1},
        {"total_seconds": 30, "chunk_seconds": 0},
        {"total_seconds": 30, "chunk_seconds": -5},
        {"total_seconds": 30, "overlap_seconds": -1},
        {"total_seconds": 30, "overlap_seconds": 60},
        {"total_seconds": 30, "overlap_seconds": 70},
    ],
)
def test_plan_windows_rejects_bad_args(kwargs):
    with pytest.raises(ValueError):
        chunking.plan_windows(**kwargs)


# -------------------------------- split_wav -------------------------------- #
def test_split_wav_130s_chunks_and_content_alignment():
    wav = _tone_wav(130.0)
    chunks = chunking.split_wav(wav)
    assert len(chunks) == 3
    durs = []
    for c in chunks:
        d, sr = _read(c)
        assert sr == SR
        assert d.ndim == 1
        durs.append(len(d) / sr)
    assert [round(x, 3) for x in durs] == [60.0, 60.0, 20.0]

    src, _ = _read(wav)
    c0, _ = _read(chunks[0])
    c1, _ = _read(chunks[1])
    c2, _ = _read(chunks[2])
    # 各片内容与源音频对应区间一致
    assert np.allclose(c0, src[: int(60 * SR)], atol=2e-3)
    assert np.allclose(c1, src[int(55 * SR) : int(115 * SR)], atol=2e-3)
    assert np.allclose(c2, src[int(110 * SR) : int(130 * SR)], atol=2e-3)
    # 相邻片段 5 秒重叠内容一致
    assert np.allclose(c0[int(55 * SR) :], c1[: int(5 * SR)], atol=2e-3)


def test_split_wav_short_audio_returns_original_bytes():
    wav = _tone_wav(30.0)
    chunks = chunking.split_wav(wav)
    assert len(chunks) == 1
    assert chunks[0] == wav, "时长 <= 60s 时应原样返回原始 WAV 字节"


def test_split_wav_preserves_sr_and_channels():
    wav = _tone_wav(70.0, sr=44100, channels=2)
    chunks = chunking.split_wav(wav)
    assert len(chunks) == 2
    d0, sr0 = _read(chunks[0])
    d1, sr1 = _read(chunks[1])
    assert sr0 == sr1 == 44100
    assert d0.shape == (60 * 44100, 2)
    assert d1.shape == (15 * 44100, 2)


def test_split_wav_invalid_bytes_raises_value_error():
    with pytest.raises(ValueError):
        chunking.split_wav(b"not-a-wav-bytes")


# --------------------------- wav_bytes_from_frames -------------------------- #
def test_wav_bytes_from_frames_roundtrip_mono_and_stereo():
    n = SR  # 1 秒
    mono = (0.1 * np.sin(np.linspace(0, 20, n))).astype(np.float32)
    b = chunking.wav_bytes_from_frames(mono, SR)
    d, sr = _read(b)
    assert sr == SR and d.ndim == 1 and len(d) == n
    info = sf.info(io.BytesIO(b))
    assert info.subtype == "PCM_16"

    stereo = np.stack([mono, mono], axis=1)
    b2 = chunking.wav_bytes_from_frames(stereo, 44100)
    d2, sr2 = _read(b2)
    assert sr2 == 44100 and d2.shape == (n, 2)


# --------------------------- merge prompt & fallback ------------------------ #
def test_build_merge_messages_contains_order_overlap_and_rules():
    frags = ["第一片段文字", "第二片段文字", "第三片段文字"]
    msgs = chunking.build_merge_messages(frags, windows=[(0, 60), (55, 115), (110, 130)])
    assert len(msgs) == 2
    assert msgs[0]["role"] == "system" and msgs[0]["content"].strip()
    assert msgs[1]["role"] == "user"
    body = msgs[1]["content"]
    assert "重叠" in body and "5" in body
    assert "不得编造" in body and "遗漏" in body
    assert "纯文本" in body
    positions = [body.index(f) for f in frags]
    assert positions == sorted(positions), "片段必须按顺序出现在提示词中"
    for i in range(1, 4):
        assert f"【片段{i}】" in body
    assert "0-60" in body and "55-115" in body and "110-130" in body


def test_build_merge_messages_rejects_empty_fragments():
    with pytest.raises(ValueError):
        chunking.build_merge_messages([])


def test_fallback_merge_dedups_overlap_and_ignores_empty():
    assert chunking.fallback_merge(["甲乙丙丁戊", "丁戊己庚"]) == "甲乙丙丁戊己庚"
    assert chunking.fallback_merge(["甲乙", "丙丁"]) == "甲乙丙丁"
    assert chunking.fallback_merge(["", "  ", "第一段。"]) == "第一段。"
    assert chunking.fallback_merge([]) == ""


# ------------------------------ merge_transcripts --------------------------- #
def test_merge_transcripts_single_fragment_skips_llm():
    called = []

    def boom(messages):
        called.append(messages)
        raise AssertionError("单片不应调用大模型")

    assert chunking.merge_transcripts(["  单片段文本  "], llm_call=boom) == "单片段文本"
    assert called == []
    assert chunking.merge_transcripts(["", "   "], llm_call=boom) == ""


def test_merge_transcripts_multi_calls_llm_with_prompt():
    seen = {}

    def fake_llm(messages):
        seen["messages"] = messages
        return "  合并后的完整文本  "

    out = chunking.merge_transcripts(
        ["甲片段", "乙片段"], llm_call=fake_llm, windows=[(0, 60), (55, 115)]
    )
    assert out == "合并后的完整文本"
    assert "messages" in seen
    assert seen["messages"] == chunking.build_merge_messages(
        ["甲片段", "乙片段"], windows=[(0, 60), (55, 115)]
    )


def test_merge_transcripts_llm_failure_degrades_to_fallback():
    def boom(messages):
        raise RuntimeError("llm 超时")

    out = chunking.merge_transcripts(["甲乙丙丁戊", "丁戊己庚"], llm_call=boom)
    assert out == "甲乙丙丁戊己庚"


def test_merge_transcripts_llm_blank_output_degrades_to_fallback():
    out = chunking.merge_transcripts(["甲乙丙丁戊", "丁戊己庚"], llm_call=lambda m: "   \n ")
    assert out == "甲乙丙丁戊己庚"
