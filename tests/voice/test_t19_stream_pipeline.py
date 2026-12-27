"""T19 用例：边录边分片转写 + 5s 重叠合并 + 丢弃语义（F10）。

被测模块：voice_service/recorder.py（on_block 流式回调）、voice_service/server.py

契约（在 T7 旧契约基础上的增量）：
  - recorder.record_wav 新增关键字参数 on_block: Optional[Callable[[np.ndarray], None]] = None：
      每读取并累计一个音频块后调用 on_block(block)（float32，形状 (frames, channels)，按时间顺序，
      最后一个块也要回调）；on_block 为 None 时行为与旧版完全一致。
  - server.create_app 的录音调用兼容旧签名 recorder(max_seconds, should_stop=None)：
      * 若注入的 recorder 函数签名包含 on_block 参数（用 inspect.signature 判断），调用时传入 on_block；
        默认 recorder 同样支持 on_block 并透传给 record_wav；
      * 不支持 on_block 的旧 recorder（含只返回 WAV 字节的注入假录音器）：录音结束后对其返回的 WAV 调用
        chunking.split_wav 离线切片；WAV 无法解析（旧测试里的假 RIFF 字节）时按单片段原样发送。
  - 边录边转写（record_start）：
      * 录音进行中按 chunking.plan_windows 的完整窗口（60s 片、5s 重叠、步长 55s）在累计音频达到窗口终点时
        立刻切片并交给后台转写任务（单后台工作线程串行调用 evoice_client.transcribe，不阻塞录音）；
        切片为 WAV PCM_16 字节（保持采样率/声道数）；
      * 录音结束时（点停/静音/上限/手动 /record_stop）：若已有完整窗口，按相同步长切出「尾片」并发送
        （尾片从下一窗口起点到录音结尾，例如 130s → [0,60],[55,115],[110,130]；60s 整 → 仅 [0,60]；
        100s（手动停）→ [0,60],[55,100]）；若没有任何窗口且总长 <= 60s，仅发 [0, total]；
      * 录音期间仍不调用判分大模型；record_start 响应体不变 {"ok": True, "discarded": False}。
  - /record_submit：
      * 取出该 request_id 的暂存结果，等待其所有在途分片转写完成，按窗口顺序取文本；
        仅 1 片时 transcript 即该片文本（不调用合并大模型），多片时先调用 chunking.merge_transcripts
        （llm_call 用注入的 llm_call；未注入时用 evaluator 默认 call_llm(config=cfg)）得到合并文本，
        再以合并文本作为 transcript 调用 evaluator.evaluate_card 判分；
      * 分片转写失败的错误映射与旧契约一致：EvoiceAuthError→401 AUTH_FAILED、
        EvoiceUnavailableError→503 SERVICE_UNAVAILABLE、EvoiceError→502 TRANSCRIBE_FAILED，
        且不得继续调用合并/判分大模型；无暂存/已提交/已丢弃 → 409 NO_RECORDING；
      * 合并大模型失败（抛异常/返回空）时 merge_transcripts 内部降级为确定性拼接（见 T18），
        判分仍用降级结果正常进行（不判 degraded，除非判分本身失败）。
  - /record_discard：
      * 录音结束后的待确认阶段点「否」：丢弃已提前转写好的所有分片结果与暂存状态，不调用合并/判分大模型，
        响应 {"ok": True, "discarded": True}；之后 /record_submit 返回 409 NO_RECORDING；
      * 录音进行中点取消/翻面：置停止事件、丢弃状态；此后不再派发新分片，在途分片结果直接忽略；
        record_start 返回 {"ok": True, "discarded": True}；不调用合并/判分大模型。
  - /record_and_evaluate（旧兼容接口）：录音结束后同样走「切片→逐片转写→合并→判分」流程。
"""
from __future__ import annotations

import io
import json
import threading
import time

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from voice_service import config as cfgmod
from voice_service import server
from voice_service.evoice_client import EvoiceAuthError, EvoiceError, EvoiceUnavailableError
from voice_service.recorder import RecorderError

SR = 16000
FRONT_2 = '<p>包括<span class="blank"></span>与<span class="blank"></span></p>'
BACK_2 = '<p>包括<span class="ans">整体规划</span>与<span class="ans">整体控制</span></p>'


def _dead_cfg() -> dict:
    cfg = dict(cfgmod.DEFAULT_CONFIG)
    cfg["evoice_url"] = "http://127.0.0.1:1"
    cfg["llm_base_url"] = "http://127.0.0.1:1/v1"
    cfg["llm_timeout"] = 2
    return cfg


def _llm_json(verdicts):
    results = [
        {"blank": i + 1, "verdict": v, "reason": "测试理由"} for i, v in enumerate(verdicts)
    ]
    return json.dumps(
        {"results": results, "summary": "总体结论", "suggested_button": "good"},
        ensure_ascii=False,
    )


def _block(seconds: float = 10.0) -> np.ndarray:
    n = int(round(seconds * SR))
    t = np.arange(n, dtype=np.float32) / SR
    return (0.2 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def _wav_from_blocks(blocks) -> bytes:
    x = np.concatenate([np.asarray(b, dtype=np.float32).reshape(-1) for b in blocks])
    buf = io.BytesIO()
    sf.write(buf, x, SR, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _wait_until(cond, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


class FakeChunkEvoice:
    """按调用顺序记录每个分片的时长并返回「片段N」；可对指定序号抛指定异常。"""

    def __init__(self, excs: dict | None = None):
        self.lock = threading.Lock()
        self.items: list[dict] = []
        self.excs = excs or {}

    def transcribe(self, wav_bytes, asr_id=""):
        with self.lock:
            idx = len(self.items)
            data, sr = sf.read(io.BytesIO(wav_bytes), dtype="float32")
            dur = len(data) / sr
            self.items.append({"idx": idx, "dur": round(dur, 3), "sr": sr, "wav": wav_bytes})
        if idx in self.excs:
            raise self.excs[idx]
        return f"片段{idx + 1}"

    @property
    def durations(self):
        with self.lock:
            return [it["dur"] for it in self.items]


class FakeLLM:
    """合并提示（含「重叠」）返回合并全文；判分提示返回 2 空全对 JSON。"""

    def __init__(self, merged: str = "合并全文XYZ", merge_exc=None):
        self.lock = threading.Lock()
        self.calls: list[list[dict]] = []
        self.merged = merged
        self.merge_exc = merge_exc

    def __call__(self, messages):
        with self.lock:
            self.calls.append(messages)
        body = (messages[-1] or {}).get("content", "")
        if "重叠" in body:
            if self.merge_exc is not None:
                raise self.merge_exc
            return self.merged
        return _llm_json(("correct", "correct"))

    @property
    def merge_calls(self):
        with self.lock:
            return [c for c in self.calls if "重叠" in (c[-1] or {}).get("content", "")]

    @property
    def score_calls(self):
        with self.lock:
            return [c for c in self.calls if "重叠" not in (c[-1] or {}).get("content", "")]


def _make_streaming_recorder(
    n_blocks: int,
    *,
    gate: threading.Event | None = None,
    gate_after: int | None = None,
    started: threading.Event | None = None,
    finished: threading.Event | None = None,
):
    blocks = [_block() for _ in range(n_blocks)]

    def rec(max_seconds, should_stop=None, on_block=None):
        if started is not None:
            started.set()
        try:
            for i, b in enumerate(blocks):
                if should_stop is not None and should_stop():
                    break
                if on_block is not None:
                    on_block(b)
                if gate is not None and gate_after is not None and i + 1 == gate_after:
                    gate.wait(5.0)
        finally:
            if finished is not None:
                finished.set()
        return _wav_from_blocks(blocks)

    return rec


def _make_app(recorder, ev, llm):
    return server.create_app(_dead_cfg(), recorder=recorder, evoice_client=ev, llm_call=llm)


# ---------------- 边录边转写：首片在录音结束前已送出 ---------------- #
def test_streaming_first_chunk_transcribed_before_recording_ends():
    gate = threading.Event()
    started = threading.Event()
    finished = threading.Event()
    rec = _make_streaming_recorder(
        13, gate=gate, gate_after=6, started=started, finished=finished
    )  # 13 x 10s = 130s；第 6 块（60s）后阻塞等待
    ev = FakeChunkEvoice()
    llm = FakeLLM()
    app = _make_app(rec, ev, llm)
    c_start = TestClient(app)
    c_ctrl = TestClient(app)
    out = {}

    def do_start():
        r = c_start.post("/record_start", json={"request_id": "rid-s1", "max_seconds": 300})
        out["status"] = r.status_code
        out["body"] = r.json()

    t = threading.Thread(target=do_start)
    t.start()
    assert started.wait(3.0), "录音应已开始"
    assert _wait_until(lambda: len(ev.items) >= 1, 3.0), "满 60s 的首片应在录音进行中就送出转写"
    assert finished.is_set() is False, "录音此时尚未结束，证明边录边转写"
    assert ev.durations[0] == 60.0
    assert llm.calls == [], "录音期间不得调用任何大模型"

    gate.set()
    t.join(5.0)
    assert out["status"] == 200 and out["body"] == {"ok": True, "discarded": False}

    s = c_ctrl.post(
        "/record_submit",
        json={"request_id": "rid-s1", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 200
    body = s.json()
    assert body["transcript"] == "合并全文XYZ"
    assert [r["verdict"] for r in body["results"]] == ["correct", "correct"]

    assert ev.durations == [60.0, 60.0, 20.0], "130s 应切为 [0,60],[55,115],[110,130]"
    assert len(llm.merge_calls) == 1 and len(llm.score_calls) == 1
    prompt = llm.merge_calls[0][-1]["content"]
    assert "重叠" in prompt
    pos = [prompt.index(x) for x in ("片段1", "片段2", "片段3")]
    assert pos == sorted(pos), "合并提示中的片段顺序应与时间顺序一致"
    assert "合并全文XYZ" in llm.score_calls[0][-1]["content"]


# ---------------- 短录音（<=60s）单片：不调用合并大模型 ---------------- #
def test_streaming_short_recording_single_chunk_no_merge_llm():
    rec = _make_streaming_recorder(3)  # 30s
    ev = FakeChunkEvoice()
    llm = FakeLLM()
    client = TestClient(_make_app(rec, ev, llm))
    assert client.post("/record_start", json={"request_id": "rid-s2"}).status_code == 200
    s = client.post(
        "/record_submit",
        json={"request_id": "rid-s2", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 200
    assert s.json()["transcript"] == "片段1"
    assert ev.durations == [30.0]
    assert llm.merge_calls == [], "单片不应调用合并大模型"
    assert len(llm.score_calls) == 1


# ---------------- 待确认点「否」：忽略已提前转写的分片 ---------------- #
def test_streaming_discard_at_confirm_ignores_precomputed_chunks():
    rec = _make_streaming_recorder(13)  # 130s，录音期间已完成 3 片转写
    ev = FakeChunkEvoice()
    llm = FakeLLM()
    app = _make_app(rec, ev, llm)
    c_ctrl = TestClient(app)
    assert c_ctrl.post("/record_start", json={"request_id": "rid-s3"}).status_code == 200
    assert _wait_until(lambda: len(ev.items) == 3, 3.0), "130s 录音应在结束时已有 3 片转写"

    d = c_ctrl.post("/record_discard", json={"request_id": "rid-s3"})
    assert d.status_code == 200 and d.json() == {"ok": True, "discarded": True}
    assert llm.calls == [], "点否后不得调用合并/判分大模型（已转写分片直接忽略）"

    s = c_ctrl.post(
        "/record_submit",
        json={"request_id": "rid-s3", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 409 and s.json()["code"] == "NO_RECORDING"
    assert len(ev.items) == 3, "丢弃后不应再派发新分片"


# ---------------- 录音中途取消：停止派发、忽略在途结果 ---------------- #
def test_streaming_discard_while_recording_stops_and_drops():
    gate = threading.Event()
    started = threading.Event()
    finished = threading.Event()
    rec = _make_streaming_recorder(
        13, gate=gate, gate_after=6, started=started, finished=finished
    )
    ev = FakeChunkEvoice()
    llm = FakeLLM()
    app = _make_app(rec, ev, llm)
    c_start = TestClient(app)
    c_ctrl = TestClient(app)
    out = {}

    def do_start():
        r = c_start.post("/record_start", json={"request_id": "rid-s4", "max_seconds": 300})
        out["status"] = r.status_code
        out["body"] = r.json()

    t = threading.Thread(target=do_start)
    t.start()
    assert started.wait(3.0)
    assert _wait_until(lambda: len(ev.items) >= 1, 3.0), "60s 处应已派发首片"
    assert finished.is_set() is False

    d = c_ctrl.post("/record_discard", json={"request_id": "rid-s4"})
    assert d.status_code == 200 and d.json() == {"ok": True, "discarded": True}
    gate.set()
    t.join(5.0)
    assert finished.wait(3.0), "取消应让进行中的录音立即停止"
    assert out["status"] == 200 and out["body"] == {"ok": True, "discarded": True}
    time.sleep(0.2)
    assert len(ev.items) == 1, "取消后不得再派发尾片/后续分片"
    assert llm.calls == [], "取消后不得调用合并/判分大模型"

    s = c_ctrl.post(
        "/record_submit",
        json={"request_id": "rid-s4", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 409 and s.json()["code"] == "NO_RECORDING"


# ---------------- 手动停止：补重叠尾片 + 合并 ---------------- #
def test_streaming_manual_stop_sends_overlap_tail_and_merges():
    gate = threading.Event()
    started = threading.Event()
    finished = threading.Event()
    rec = _make_streaming_recorder(
        30, gate=gate, gate_after=10, started=started, finished=finished
    )  # 最多 300s，停在第 10 块（100s）处
    ev = FakeChunkEvoice()
    llm = FakeLLM(merged="停止后合并文本")
    app = _make_app(rec, ev, llm)
    c_start = TestClient(app)
    c_ctrl = TestClient(app)
    out = {}

    def do_start():
        r = c_start.post("/record_start", json={"request_id": "rid-s5", "max_seconds": 300})
        out["status"] = r.status_code
        out["body"] = r.json()

    t = threading.Thread(target=do_start)
    t.start()
    assert started.wait(3.0)
    assert _wait_until(lambda: len(ev.items) >= 1, 3.0)
    assert finished.is_set() is False

    rs = c_ctrl.post("/record_stop", json={"request_id": "rid-s5"})
    assert rs.status_code == 200 and rs.json() == {"ok": True, "stopped": True}
    gate.set()
    t.join(5.0)
    assert out["status"] == 200 and out["body"] == {"ok": True, "discarded": False}

    s = c_ctrl.post(
        "/record_submit",
        json={"request_id": "rid-s5", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 200
    assert s.json()["transcript"] == "停止后合并文本"
    assert ev.durations == [60.0, 45.0], "100s 手动停应切为 [0,60] 与尾片 [55,100]"
    assert len(llm.merge_calls) == 1 and len(llm.score_calls) == 1


# ---------------- 合并大模型失败：降级确定性合并后仍判分 ---------------- #
def test_streaming_merge_llm_failure_degrades_and_still_scores():
    rec = _make_streaming_recorder(13)  # 130s -> 片段1/2/3
    ev = FakeChunkEvoice()
    llm = FakeLLM(merge_exc=RuntimeError("merge timeout"))
    client = TestClient(_make_app(rec, ev, llm))
    assert client.post("/record_start", json={"request_id": "rid-s6"}).status_code == 200
    s = client.post(
        "/record_submit",
        json={"request_id": "rid-s6", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 200
    body = s.json()
    assert body["transcript"] == "片段1片段2片段3", "合并失败应降级为确定性顺序拼接"
    assert body["degraded"] is False, "降级合并后判分正常，不应被标成判分降级"
    assert len(llm.merge_calls) == 1 and len(llm.score_calls) == 1


# ---------------- 旧签名 recorder（无 on_block）：离线切片+合并 ---------------- #
def test_legacy_recorder_splits_130s_wav_offline_and_merges():
    wav130 = _wav_from_blocks([_block(10.0) for _ in range(13)])

    def legacy_rec(max_seconds, should_stop=None):
        return wav130

    ev = FakeChunkEvoice()
    llm = FakeLLM(merged="离线合并文本")
    client = TestClient(_make_app(legacy_rec, ev, llm))
    r = client.post("/record_start", json={"request_id": "rid-s7"})
    assert r.status_code == 200 and r.json() == {"ok": True, "discarded": False}
    s = client.post(
        "/record_submit",
        json={"request_id": "rid-s7", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 200
    assert s.json()["transcript"] == "离线合并文本"
    assert ev.durations == [60.0, 60.0, 20.0]
    assert len(llm.merge_calls) == 1 and len(llm.score_calls) == 1


def test_record_and_evaluate_130s_uses_chunks_and_merge():
    wav130 = _wav_from_blocks([_block(10.0) for _ in range(13)])
    ev = FakeChunkEvoice()
    llm = FakeLLM(merged="兼容接口合并文本")
    client = TestClient(
        _make_app(lambda ms, should_stop=None: wav130, ev, llm)
    )
    resp = client.post(
        "/record_and_evaluate", json={"front_html": FRONT_2, "back_html": BACK_2}
    )
    assert resp.status_code == 200
    assert resp.json()["transcript"] == "兼容接口合并文本"
    assert ev.durations == [60.0, 60.0, 20.0]
    assert len(llm.merge_calls) == 1 and len(llm.score_calls) == 1


# ---------------- 分片转写错误映射 ---------------- #
@pytest.mark.parametrize(
    "exc,status,code",
    [
        (EvoiceAuthError("口令失效", code="AUTH_FAILED"), 401, "AUTH_FAILED"),
        (EvoiceUnavailableError("不可达", code="SERVICE_UNAVAILABLE"), 503, "SERVICE_UNAVAILABLE"),
        (EvoiceError("sse error", code="TRANSCRIBE_FAILED"), 502, "TRANSCRIBE_FAILED"),
    ],
)
def test_streaming_chunk_error_maps_and_skips_llm(exc, status, code):
    rec = _make_streaming_recorder(6)  # 60s 单片
    ev = FakeChunkEvoice(excs={0: exc})
    llm = FakeLLM()
    client = TestClient(_make_app(rec, ev, llm))
    assert client.post("/record_start", json={"request_id": "rid-err"}).status_code == 200
    s = client.post(
        "/record_submit",
        json={"request_id": "rid-err", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == status and s.json()["code"] == code
    assert s.json()["error"]
    assert llm.calls == [], "转写失败后不得调用合并/判分大模型"


# ---------------- 录音中途失败：清理状态 ---------------- #
def test_streaming_recorder_failure_mid_recording_returns_503_and_cleans():
    blk = _block()

    def rec(max_seconds, should_stop=None, on_block=None):
        for _ in range(6):
            on_block(blk)
        raise RecorderError("录音设备中断")

    ev = FakeChunkEvoice()
    llm = FakeLLM()
    client = TestClient(_make_app(rec, ev, llm))
    r = client.post("/record_start", json={"request_id": "rid-bad-stream"})
    assert r.status_code == 503
    assert r.json()["code"] == "RECORD_FAILED"
    s = client.post(
        "/record_submit",
        json={"request_id": "rid-bad-stream", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 409 and s.json()["code"] == "NO_RECORDING"
    assert llm.calls == []
