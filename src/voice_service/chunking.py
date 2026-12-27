"""Audio chunking utilities for long-form speech transcription.

This module provides:
- ``plan_windows``: compute overlapping time windows for chunking.
- ``split_wav``: split a WAV byte buffer into chunks according to windows.
- ``wav_bytes_from_frames``: re-encode numpy frames back to WAV bytes.
- ``build_merge_messages``: build LLM prompt messages for merging fragments.
- ``fallback_merge``: deterministic overlap-aware text concatenation.
- ``merge_transcripts``: merge transcript fragments (single fragment skips LLM).

Only standard library, ``numpy`` and ``soundfile`` are used.
"""

from __future__ import annotations

import io
from typing import Callable, List, Optional, Tuple

import numpy as np
import soundfile as sf

CHUNK_SECONDS: float = 60.0
OVERLAP_SECONDS: float = 5.0


def plan_windows(
    total_seconds: float,
    chunk_seconds: float = CHUNK_SECONDS,
    overlap_seconds: float = OVERLAP_SECONDS,
) -> List[Tuple[float, float]]:
    """Return a list of ``(start, end)`` second-intervals covering ``total_seconds``.

    Windows are ``chunk_seconds`` long with ``overlap_seconds`` overlap between
    consecutive windows.  Raises ``ValueError`` on invalid parameters
    (``total_seconds < 0``, ``chunk_seconds <= 0``, ``overlap_seconds < 0`` or
    ``overlap_seconds >= chunk_seconds``).  ``total_seconds == 0`` returns ``[]``.
    """
    if total_seconds < 0:
        raise ValueError(f"total_seconds must be >= 0, got {total_seconds}")
    if chunk_seconds <= 0:
        raise ValueError(f"chunk_seconds must be > 0, got {chunk_seconds}")
    if overlap_seconds < 0:
        raise ValueError(f"overlap_seconds must be >= 0, got {overlap_seconds}")
    if overlap_seconds >= chunk_seconds:
        raise ValueError(
            f"overlap_seconds ({overlap_seconds}) must be < chunk_seconds ({chunk_seconds})"
        )
    if total_seconds == 0:
        return []

    step = chunk_seconds - overlap_seconds
    windows: List[Tuple[float, float]] = []
    start = 0.0
    while start < total_seconds:
        end = min(start + chunk_seconds, total_seconds)
        windows.append((start, end))
        if end >= total_seconds:
            break
        start += step
    return windows


def wav_bytes_from_frames(
    frames: np.ndarray,
    samplerate: int,
) -> bytes:
    """Re-encode numpy audio frames back to WAV bytes (PCM_16).

    ``frames`` may be 1-D (mono) or 2-D (multi-channel).  The original
    ``samplerate`` is preserved.
    """
    buf = io.BytesIO()
    sf.write(buf, frames, samplerate, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def split_wav(
    wav_bytes: bytes,
    chunk_seconds: float = CHUNK_SECONDS,
    overlap_seconds: float = OVERLAP_SECONDS,
) -> List[bytes]:
    """Split a WAV byte buffer into overlapping chunks.

    Reads the WAV via ``soundfile.read`` from ``io.BytesIO(wav_bytes)`` with
    ``dtype="float32"``.  If the total duration is ``<= chunk_seconds + 1e-6``
    the original bytes are returned unchanged.  Otherwise the audio is sliced
    according to ``plan_windows`` and each chunk is re-encoded via
    ``soundfile.write(io.BytesIO(), chunk, samplerate, format="WAV",
    subtype="PCM_16")``.  Mono audio yields 1-D arrays, multi-channel yields
    2-D arrays; the original samplerate and channel count are preserved.

    Raises ``ValueError`` when the WAV cannot be parsed.
    """
    try:
        data, samplerate = sf.read(io.BytesIO(wav_bytes), dtype="float32")
    except Exception as exc:
        raise ValueError(f"Cannot parse WAV bytes: {exc}") from exc

    if data.ndim == 0:
        raise ValueError("Cannot parse WAV bytes: empty audio")

    n_channels = data.shape[1] if data.ndim > 1 else 1
    total_seconds = len(data) / samplerate

    if total_seconds <= chunk_seconds + 1e-6:
        return [wav_bytes]

    windows = plan_windows(total_seconds, chunk_seconds, overlap_seconds)
    chunks: List[bytes] = []
    for start, end in windows:
        start_sample = int(start * samplerate)
        end_sample = int(end * samplerate)
        if data.ndim > 1:
            chunk = data[start_sample:end_sample, :]
        else:
            chunk = data[start_sample:end_sample]
        chunks.append(wav_bytes_from_frames(chunk, samplerate))
    return chunks


def build_merge_messages(
    fragments: List[str],
    windows: Optional[List[Tuple[float, float]]] = None,
) -> List[dict]:
    """Build LLM prompt messages for merging transcript fragments.

    Returns a two-element list: a ``system`` message and a ``user`` message.
    The user message contains the fragments in order, each labelled
    ``【片段{i}】``, together with overlap information and merge rules.

    Raises ``ValueError`` when ``fragments`` is empty.
    """
    if not fragments:
        raise ValueError("fragments must not be empty")

    system_content = (
        "你是一个语音转录合并助手。"
        "你将收到多段重叠的语音转录片段，它们之间存在重叠部分。"
        "请将这些片段合并为一段连贯的完整文本。"
        "注意：不得编造内容，不得遗漏信息，只输出纯文本。"
    )

    body_parts: List[str] = []
    for i, frag in enumerate(fragments, start=1):
        body_parts.append(f"【片段{i}】\n{frag}")

    if windows is not None:
        window_desc = ", ".join(f"{s:.0f}-{e:.0f}" for s, e in windows)
        overlap_info = (
            f"各片段对应的时间范围（秒）：{window_desc}。"
            f"相邻片段之间有 {OVERLAP_SECONDS:.0f} 秒的重叠区域，"
            "重叠部分的内容应当一致，请去重合并。"
        )
    else:
        overlap_info = (
            f"相邻片段之间有 {OVERLAP_SECONDS:.0f} 秒的重叠区域，"
            "重叠部分的内容应当一致，请去重合并。"
        )

    user_content = "\n\n".join(body_parts) + "\n\n" + overlap_info + "\n\n" + (
        "请按顺序合并为一段完整通顺的纯文本："
        "去掉重叠造成的重复内容；"
        "不得编造、改写或遗漏非重叠内容；"
        "只输出纯文本，不要标题、编号或解释。"
    )

    return [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_content},
    ]


def fallback_merge(fragments: List[str]) -> str:
    """Deterministic overlap-aware concatenation of text fragments.

    Consecutive fragments are merged by removing the overlap between the end
    of one fragment and the start of the next.  Empty / whitespace-only
    fragments are ignored.  Returns ``""`` for an empty list.
    """
    if not fragments:
        return ""

    result = ""
    for frag in fragments:
        frag = frag.strip()
        if not frag:
            continue
        if not result:
            result = frag
            continue
        # Find the longest suffix of result that is a prefix of frag.
        max_overlap = min(len(result), len(frag))
        overlap_len = 0
        for length in range(max_overlap, 0, -1):
            if result[-length:] == frag[:length]:
                overlap_len = length
                break
        result = result + frag[overlap_len:]
    return result


def merge_transcripts(
    fragments: List[str],
    llm_call: Optional[Callable[[List[dict]], str]] = None,
    config: Optional[dict] = None,
    windows: Optional[List[Tuple[float, float]]] = None,
) -> str:
    """Merge transcript fragments into a single coherent text.

    - A single non-empty fragment is returned stripped, without calling the LLM.
    - Multiple fragments are merged via ``build_merge_messages`` and the LLM.
    - When ``llm_call`` is ``None``, ``call_llm`` is imported from
      ``voice_service.evaluator`` and called as ``call_llm(messages, config)``.
    """
    non_empty = [f.strip() for f in fragments if f.strip()]

    if len(non_empty) <= 1:
        return non_empty[0] if non_empty else ""

    messages = build_merge_messages(non_empty, windows=windows)

    try:
        if llm_call is None:
            from voice_service.evaluator import call_llm
            out = call_llm(messages, config)
        else:
            out = llm_call(messages)
    except Exception:
        return fallback_merge(non_empty)

    if not isinstance(out, str) or not out.strip():
        return fallback_merge(non_empty)

    return out.strip()
