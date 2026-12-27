"""本地判分 HTTP 服务（F5 / T7 + T19 边录边转写）。

常驻 127.0.0.1:18765 的 FastAPI 服务（契约见
docs/语音判题/语音判题-架构设计.md 第 6.4、8 节）：

  GET  /health              -> {"status", "evoice", "llm"} 依赖探活
  POST /evaluate            -> 纯文本判分（跳过录音与转写）
  POST /record_and_evaluate -> 一步完成：录音 → 分片转写/合并 → 判分（旧的兼容接口）
  POST /record_start        -> 三步式第 1 步：录音（边录边分片转写，后台串行），返回 {ok, discarded}
  POST /record_stop         -> 通知进行中的录音立即停止（按 request_id 匹配）
  POST /record_submit       -> 三步式第 2 步：确认提交，等待分片转写 → 合并 → 判分
  POST /record_discard      -> 三步式第 3 步（否）：丢弃已提前转写的分片 / 取消进行中的录音

依赖注入（便于单测）：
  create_app(config=None, *, recorder=None, evoice_client=None, llm_call=None)
    - config 为 None 时调用 config.load_config()；为 dict 时直接使用；
    - recorder: callable(max_seconds, should_stop=None[, on_block=None]) -> WAV bytes；
      支持 on_block 时（签名含该参数）录音期间边录边分片送转写；否则录音结束后
      离线按 chunking.split_wav 切片（暂存到 submit 时才发送，点否不转写）；
    - evoice_client: 需有 .transcribe(wav_bytes) -> str；默认 evoice_client.create_client(cfg)；
    - llm_call: 透传给 evaluator.evaluate_card / chunking.merge_transcripts 的 llm_call。

模块导入时不加载配置文件（缺 config-voice.json 也能 import）；
`python -m voice_service.server` 启动时读取本地配置并监听 listen_host:listen_port。
"""
from __future__ import annotations

import inspect
import queue
import threading

import numpy as np
import requests
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from voice_service import chunking
from voice_service import config as cfgmod
from voice_service import evoice_client as evoice_mod
from voice_service.answer_extract import AnswerExtractError, extract_card
from voice_service.evoice_client import (
    EvoiceAuthError,
    EvoiceError,
    EvoiceUnavailableError,
)
from voice_service.evaluator import evaluate_card
from voice_service.recorder import RecorderError, record_wav

__all__ = ["create_app", "main"]

_HEALTH_TIMEOUT = 3.0  # 探活超时上限（秒），实际取 min(3, llm_timeout)
_RECORD_SR = 16000  # 录音采样率约定（录音器固定 16kHz 单声道）
_CHUNK_SECONDS = 60.0
_OVERLAP_SECONDS = 5.0
_STEP_SECONDS = 55.0


# ------------------------------- 请求模型 ---------------------------------- #
class EvaluateRequest(BaseModel):
    front_html: str
    back_html: str
    transcript: str


class RecordAndEvaluateRequest(BaseModel):
    front_html: str
    back_html: str
    max_seconds: float | None = None
    request_id: str | None = None


class StopRecordingRequest(BaseModel):
    request_id: str


class RecordStartRequest(BaseModel):
    request_id: str
    max_seconds: float | None = None


class RecordSubmitRequest(BaseModel):
    request_id: str
    front_html: str
    back_html: str


# ------------------------------- 错误响应 ---------------------------------- #
def _error(status_code: int, message: str, code: str) -> JSONResponse:
    """统一 JSON 错误响应：顶层必含 error 与 code 两个键。"""
    return JSONResponse(status_code=status_code, content={"error": message, "code": code})


# --------------------------- 单次录音的分片状态 ----------------------------- #
class _Recording:
    """一次录音的分片缓冲 / 在途转写状态（线程安全，锁条件变量复用）。"""

    def __init__(self) -> None:
        self.cond = threading.Condition(threading.Lock())
        self.blocks: list[np.ndarray] = []
        self.total_frames = 0
        self.next_idx = 0
        self.texts: dict[int, str] = {}
        self.errors: dict[int, Exception] = {}
        self.pending = 0
        self.discarded = False
        self.windows: list[tuple[float, float]] = []
        # 旧签名录音器（无 on_block）：暂存整段 WAV，submit 时才切片转写
        self.offline_wav: bytes | None = None
        # 当前提交阶段（starting_model / transcribing / scoring），由 record_submit 更新
        self.stage: str = "starting_model"
        # 关联的 request_id，供后台转写线程上报阶段
        self.request_id: str = ""

    def slice_frames(self, start_frame: int, end_frame: int):
        """拼接 blocks 并取 [start_frame, end_frame) 帧；调用方需持 cond 锁。"""
        parts: list[np.ndarray] = []
        pos = 0
        for b in self.blocks:
            n = int(b.shape[0])
            b_start, b_end = pos, pos + n
            pos = b_end
            if b_end <= start_frame:
                continue
            if b_start >= end_frame:
                break
            s = max(0, start_frame - b_start)
            e = min(n, end_frame - b_start)
            if e > s:
                parts.append(b[s:e])
        if not parts:
            return None
        return np.concatenate(parts, axis=0)

    def wait_done(self) -> None:
        with self.cond:
            while self.pending > 0:
                self.cond.wait()

    def first_error(self):
        with self.cond:
            for i in sorted(self.errors):
                return self.errors[i]
            return None

    def mark_discarded(self) -> None:
        with self.cond:
            self.discarded = True
            self.texts.clear()
            self.errors.clear()
            self.cond.notify_all()


# ------------------------------- 依赖探活 ---------------------------------- #
def _probe_evoice(session: requests.Session, cfg: dict) -> str:
    """GET {evoice_url}/：收到任何 HTTP 响应（哪怕 401/404）算 ok，连接失败算 unavailable。"""
    try:
        session.get(cfg["evoice_url"].rstrip("/") + "/", timeout=_HEALTH_TIMEOUT)
        return "ok"
    except (requests.RequestException, OSError):
        return "unavailable"


def _probe_llm(session: requests.Session, cfg: dict, timeout: float) -> str:
    """GET {llm_base_url}/models：HTTP 200 算 ok，否则（含连接失败）unavailable。"""
    headers = {}
    api_key = cfg.get("llm_api_key") or ""
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        resp = session.get(
            cfg["llm_base_url"].rstrip("/") + "/models",
            headers=headers,
            timeout=timeout,
        )
        return "ok" if resp.status_code == 200 else "unavailable"
    except (requests.RequestException, OSError):
        return "unavailable"


# ------------------------------- 应用工厂 ---------------------------------- #
def create_app(
    config: dict | None = None,
    *,
    recorder=None,
    evoice_client=None,
    llm_call=None,
) -> FastAPI:
    """构造 FastAPI 应用；config/recorder/evoice_client/llm_call 均可注入以便单测。"""
    cfg = config if config is not None else cfgmod.load_config()

    # 默认录音器：支持 on_block 流式回调（边录边转写）
    if recorder is None:
        def _default_recorder(max_seconds: float, should_stop=None, on_block=None) -> bytes:
            return record_wav(
                max_seconds=max_seconds,
                device=cfg.get("microphone_device"),
                silence_stop_seconds=cfg.get("silence_stop_seconds", 30.0),
                should_stop=should_stop,
                on_block=on_block,
            )

        recorder = _default_recorder

    # 默认 evoice 客户端：口令取自配置，不硬编码
    if evoice_client is None:
        evoice_client = evoice_mod.create_client(cfg)

    app = FastAPI(title="voice_service", version="1.0")

    # 进行中录音的停止信号表：request_id -> Event；early_stops 记录先于录音到达的停止请求
    record_lock = threading.Lock()
    stop_events: dict[str, threading.Event] = {}
    early_stops: set[str] = set()
    # 三步式流程：record_start 的录音状态（分片提前转写结果），confirm 提交才合并判分，否直接丢弃
    pending_states: dict[str, _Recording] = {}
    active_states: dict[str, _Recording] = {}
    # 分片进度：progress_states 在录音/判分进行中指向 _Recording（实时读 texts/windows），
    # 判分结束后把最终 (已完成分片, 总分片) 存入 progress_counts 轻量快照并释放音频，
    # 使插件在结果到达前的最后一次轮询仍可看到完整 (x/x)。均受 record_lock 保护。
    progress_states: dict[str, _Recording] = {}
    progress_counts: dict[str, tuple[int, int]] = {}
    max_progress_counts = 128
    discarded_ids: set[str] = set()
    max_pending_states = 8

    # 提交阶段表：request_id -> starting_model / transcribing / scoring。
    # 阶段单调向前（只升不降）：首个 SSE delta 或 loaded 就绪推进到 transcribing，
    # 全部分片转写完成后、进入合并/判分大模型前推进到 scoring。
    stage_lock = threading.Lock()
    stages: dict[str, str] = {}
    _STAGE_ORDER = {"starting_model": 0, "transcribing": 1, "scoring": 2}

    def _set_stage(rid: str, stage: str, *, reset: bool = False) -> None:
        """按单调顺序更新阶段；reset=True 用于新一轮提交从头开始。"""
        if not rid:
            return
        with stage_lock:
            if reset:
                stages[rid] = stage
                return
            cur = stages.get(rid, "starting_model")
            if _STAGE_ORDER.get(stage, 0) >= _STAGE_ORDER.get(cur, 0):
                stages[rid] = stage

    def _get_stage(rid: str) -> str:
        with stage_lock:
            return stages.get(rid, "starting_model")

    def _asr_loaded() -> bool:
        """查询 evoice /api/asr-models 的 loaded，判断默认 ASR 模型是否已就绪。

        注入的 evoice_client 无 model_loaded 能力或查询失败 → 保守返回 False，
        此时由首个 SSE delta 校正切换到 transcribing。
        """
        probe = getattr(evoice_client, "model_loaded", None)
        if not callable(probe):
            return False
        try:
            return bool(probe())
        except Exception:  # noqa: BLE001  探测失败不应中断主流程
            return False

    # 后台转写：单个串行 daemon 工作线程，不阻塞录音与请求线程
    job_q: queue.Queue = queue.Queue()
    worker_started = [False]

    def _transcribe_call(wav_bytes: bytes, rid: str) -> str:
        """发送单个分片给 evoice：前置探测 loaded 决定阶段，首个 SSE delta 校正为 transcribing。

        - 发送前查 /api/asr-models 的 loaded：已就绪 → transcribing，否则保持 starting_model
          （阶段单调向前，不会被后续探测回退）；
        - 仅当注入的 evoice_client.transcribe 支持 on_first_delta 关键字时传入回调，
          兼容仅有 transcribe(wav_bytes) 签名的测试替身。
        """
        if _asr_loaded():
            _set_stage(rid, "transcribing")
        else:
            _set_stage(rid, "starting_model")
        fn = evoice_client.transcribe
        try:
            supports_cb = "on_first_delta" in inspect.signature(fn).parameters
        except (TypeError, ValueError):
            supports_cb = False
        if supports_cb:
            return fn(wav_bytes, on_first_delta=lambda: _set_stage(rid, "transcribing"))
        return fn(wav_bytes)

    def _worker_loop() -> None:
        while True:
            item = job_q.get()
            if item is None:
                continue
            state, idx, wav_bytes = item
            try:
                with state.cond:
                    skip = state.discarded
                if not skip:
                    try:
                        text = _transcribe_call(wav_bytes, state.request_id)
                    except Exception as exc:  # noqa: BLE001
                        with state.cond:
                            if not state.discarded:
                                state.errors[idx] = exc
                    else:
                        with state.cond:
                            if not state.discarded:
                                state.texts[idx] = text
            except Exception:  # noqa: BLE001 - 工作线程绝不能退出
                pass
            finally:
                with state.cond:
                    state.pending = max(0, state.pending - 1)
                    state.cond.notify_all()

    def _ensure_worker() -> None:
        if worker_started[0]:
            return
        worker_started[0] = True
        threading.Thread(
            target=_worker_loop, name="voice-transcribe-worker", daemon=True
        ).start()

    def _enqueue(state: _Recording, idx: int, wav_bytes: bytes) -> None:
        with state.cond:
            if state.discarded:
                return
            state.pending += 1
        job_q.put((state, idx, wav_bytes))
        _ensure_worker()

    def _dispatch(state: _Recording, idx: int, start_frame: int, end_frame: int) -> None:
        """切出 [start_frame, end_frame) 帧 → WAV 字节 → 投递后台转写。"""
        with state.cond:
            if state.discarded:
                return
            frames = state.slice_frames(start_frame, end_frame)
        if frames is None or frames.shape[0] == 0:
            return
        wav_bytes = chunking.wav_bytes_from_frames(frames, _RECORD_SR)
        with state.cond:
            if state.discarded:
                return
            state.windows.append((start_frame / _RECORD_SR, end_frame / _RECORD_SR))
        _enqueue(state, idx, wav_bytes)

    def _make_on_block(state: _Recording):
        """录音块回调：累计音频，满一个完整窗口（60s，步长 55s）立即派发转写。"""

        def _on_block(block) -> None:
            arr = np.asarray(block)
            with state.cond:
                state.blocks.append(arr)
                state.total_frames += int(arr.shape[0])
            while True:
                with state.cond:
                    if state.discarded:
                        return
                    idx = state.next_idx
                    start_frame = int(round(idx * _STEP_SECONDS * _RECORD_SR))
                    end_frame = int(
                        round((idx * _STEP_SECONDS + _CHUNK_SECONDS) * _RECORD_SR)
                    )
                    if state.total_frames < end_frame:
                        return
                    state.next_idx = idx + 1
                _dispatch(state, idx, start_frame, end_frame)

        return _on_block

    def _finalize(state: _Recording) -> None:
        """录音结束：补齐完整窗口，并按 5s 重叠切出尾片派发。"""
        # 防御性补齐所有已满足终点的完整窗口
        while True:
            with state.cond:
                if state.discarded:
                    return
                total = state.total_frames
                idx = state.next_idx
                start_frame = int(round(idx * _STEP_SECONDS * _RECORD_SR))
                end_frame = int(
                    round((idx * _STEP_SECONDS + _CHUNK_SECONDS) * _RECORD_SR)
                )
                if total < end_frame:
                    break
                state.next_idx = idx + 1
            _dispatch(state, idx, start_frame, end_frame)

        with state.cond:
            if state.discarded:
                return
            total = state.total_frames
            idx = state.next_idx
        if total <= 0:
            return
        if idx == 0:
            # 总时长 <= 60s（或尚未派发过完整窗口）：单片 [0, total]
            _dispatch(state, 0, 0, total)
            return
        prev_end = int(
            round(((idx - 1) * _STEP_SECONDS + _CHUNK_SECONDS) * _RECORD_SR)
        )
        tail_start = int(round(idx * _STEP_SECONDS * _RECORD_SR))
        if total > prev_end and tail_start < total:
            _dispatch(state, idx, tail_start, total)

    def _enqueue_offline(state: _Recording, wav: bytes) -> None:
        """旧签名录音器返回整段 WAV：离线按重叠窗口切片后逐片入队。"""
        try:
            parts = chunking.split_wav(wav)
        except ValueError:
            parts = [wav]
        for i, part in enumerate(parts):
            _enqueue(state, i, part)

    def _recorder_accepts_on_block(rec) -> bool:
        try:
            return "on_block" in inspect.signature(rec).parameters
        except (TypeError, ValueError):
            return False

    def _transcribe_error_response(err: Exception) -> JSONResponse:
        if isinstance(err, EvoiceAuthError):
            return _error(401, str(err) or "evoice 鉴权失败", "AUTH_FAILED")
        if isinstance(err, EvoiceUnavailableError):
            return _error(503, str(err) or "evoice 服务不可达", "SERVICE_UNAVAILABLE")
        return _error(502, str(err) or "evoice 转写失败", "TRANSCRIBE_FAILED")

    def _finish_evaluation(
        state: _Recording, front_html: str, back_html: str
    ) -> JSONResponse:
        """等待该录音所有分片转写完成 → 多片时合并 → 判分。"""
        rid = state.request_id
        try:
            with state.cond:
                offline = state.offline_wav
                state.offline_wav = None
            if offline is not None:
                _enqueue_offline(state, offline)

            state.wait_done()
            err = state.first_error()
            if err is not None:
                return _transcribe_error_response(err)

            # 全部分片转写就绪 → 即将调用合并 / 判分大模型，阶段推进到「打分中」
            _set_stage(rid, "scoring")

            with state.cond:
                fragments = [state.texts[i] for i in sorted(state.texts)]
                windows = list(state.windows) or None

            try:
                transcript = chunking.merge_transcripts(
                    fragments, llm_call=llm_call, config=cfg, windows=windows
                )
                result = evaluate_card(
                    front_html,
                    back_html,
                    transcript,
                    config=cfg,
                    llm_call=llm_call,
                )
                return JSONResponse(status_code=200, content=result)
            except AnswerExtractError as exc:
                return _error(400, str(exc), "ANSWER_COUNT_MISMATCH")
            except Exception as exc:  # noqa: BLE001
                return _error(500, str(exc), "INTERNAL_ERROR")
        finally:
            # 判分结束（含失败/异常）：把最终分片计数落成轻量快照，释放 _Recording 音频。
            with state.cond:
                done_chunks = len(state.texts)
                total_chunks = len(state.windows)
            with record_lock:
                if progress_states.get(rid) is state:
                    progress_states.pop(rid, None)
                if rid:
                    progress_counts[rid] = (done_chunks, total_chunks)
                    while len(progress_counts) > max_progress_counts:
                        progress_counts.pop(next(iter(progress_counts)))

    def _transcribe_and_score(wav: bytes, front_html: str, back_html: str) -> JSONResponse:
        """转写 + 判分（兼容旧单元调用；离线单段 WAV 路径）。"""
        state = _Recording()
        _enqueue_offline(state, wav)
        return _finish_evaluation(state, front_html, back_html)

    # ------------------------------ GET /health ---------------------------- #
    @app.get("/health")
    def health() -> JSONResponse:
        # 绕过环境代理（HTTP_PROXY/HTTPS_PROXY），直连本机回环地址
        session = requests.Session()
        session.trust_env = False
        try:
            llm_timeout = float(cfg.get("llm_timeout", _HEALTH_TIMEOUT))
        except (TypeError, ValueError):
            llm_timeout = _HEALTH_TIMEOUT
        timeout = min(_HEALTH_TIMEOUT, llm_timeout)

        # 两项探活各自包 try/except，单边异常不能让 /health 变 500
        try:
            evoice_status = _probe_evoice(session, cfg)
        except Exception:
            evoice_status = "unavailable"
        try:
            llm_status = _probe_llm(session, cfg, timeout)
        except Exception:
            llm_status = "unavailable"

        return JSONResponse(
            status_code=200,
            content={"status": "ok", "evoice": evoice_status, "llm": llm_status},
        )

    # ----------------------------- POST /evaluate -------------------------- #
    @app.post("/evaluate")
    def evaluate(req: EvaluateRequest) -> JSONResponse:
        try:
            result = evaluate_card(
                req.front_html,
                req.back_html,
                req.transcript,
                config=cfg,
                llm_call=llm_call,
            )
            return JSONResponse(status_code=200, content=result)
        except AnswerExtractError as exc:
            return _error(400, str(exc), "ANSWER_COUNT_MISMATCH")
        except Exception as exc:  # 未预期异常统一 500
            return _error(500, str(exc), "INTERNAL_ERROR")

    # ----------------------------- POST /record_stop ----------------------- #
    @app.post("/record_stop")
    def record_stop(req: StopRecordingRequest) -> JSONResponse:
        """通知进行中的录音立即停止（按 request_id 匹配）。

        - 匹配到正在录音的 request_id → 置位停止事件，返回 {"ok": True, "stopped": True}；
        - 未匹配（录音已结束或尚未开始）→ 登记为提前停止（下次同 request_id 的
          /record_and_evaluate 一进入录音即生效），返回 {"ok": True, "stopped": False}；
        - 幂等：重复调用不报错。
        """
        with record_lock:
            ev = stop_events.get(req.request_id)
            if ev is not None:
                ev.set()
                stopped = True
            else:
                if len(early_stops) >= 128:
                    early_stops.clear()
                early_stops.add(req.request_id)
                stopped = False
        return JSONResponse(status_code=200, content={"ok": True, "stopped": stopped})

    # ----------------------------- POST /record_start ---------------------- #
    @app.post("/record_start")
    def record_start(req: RecordStartRequest) -> JSONResponse:
        """三步式第 1 步：录音（边录边分片转写，不调用判分大模型）。

        - 录音期间满 60s 立即把切片送后台转写（5s 重叠、步长 55s）；
        - 录音结束补送重叠尾片，状态暂存等待 /record_submit 合并判分或 /record_discard 丢弃；
        - 被 /record_discard 取消：不暂存，返回 {"ok": True, "discarded": True}；
        - 录音失败：503 {"error", "code": "RECORD_FAILED"}。
        """
        rid = req.request_id
        max_s = req.max_seconds if req.max_seconds is not None else cfg["max_record_seconds"]
        stop_event = threading.Event()
        state = _Recording()
        state.request_id = rid
        with record_lock:
            if rid in discarded_ids:
                # 丢弃请求先到（用户刚开始录音就取消/翻面/切卡）：直接放弃，不开麦
                discarded_ids.discard(rid)
                return JSONResponse(status_code=200, content={"ok": True, "discarded": True})
            stop_events[rid] = stop_event
            if rid in early_stops:
                early_stops.discard(rid)
                stop_event.set()
            pending_states.pop(rid, None)
            active_states[rid] = state
            progress_states[rid] = state
            progress_counts.pop(rid, None)

        def _should_stop() -> bool:
            return stop_event.is_set()

        use_stream = _recorder_accepts_on_block(recorder)
        on_block = _make_on_block(state) if use_stream else None

        try:
            try:
                if use_stream:
                    wav = recorder(max_s, should_stop=_should_stop, on_block=on_block)
                else:
                    wav = recorder(max_s, should_stop=_should_stop)
            finally:
                with record_lock:
                    if stop_events.get(rid) is stop_event:
                        stop_events.pop(rid, None)
        except Exception as exc:
            with record_lock:
                discarded_ids.discard(rid)
                if active_states.get(rid) is state:
                    active_states.pop(rid, None)
            state.mark_discarded()
            return _error(503, str(exc) or "录音失败", "RECORD_FAILED")

        with record_lock:
            if active_states.get(rid) is state:
                active_states.pop(rid, None)
            if rid in discarded_ids:
                discarded_ids.discard(rid)
                state_discarded = True
            else:
                state_discarded = state.discarded
            if state_discarded:
                state.mark_discarded()
                return JSONResponse(status_code=200, content={"ok": True, "discarded": True})
            if use_stream:
                _finalize(state)
            else:
                # 旧签名录音器：submit 时才切片转写（点否不花转写算力）
                state.offline_wav = wav
            pending_states[rid] = state
            while len(pending_states) > max_pending_states:
                pending_states.pop(next(iter(pending_states)))
        return JSONResponse(status_code=200, content={"ok": True, "discarded": False})

    # ------------------------------ GET /record_stage --------------------- #
    @app.get("/record_stage")
    def record_stage(request_id: str = "") -> JSONResponse:
        """查询某次提交的真实阶段（供插件反面首屏与阶段轮询）。

        - request_id 在 stages 中：返回该提交的单调阶段（starting_model / transcribing / scoring）；
        - 尚无该 request_id（插件在服务端收到 /record_submit 前首查）：实时探测 evoice
          loaded 决定 starting_model（未就绪）/ transcribing（已就绪）；
        - 判分已返回时阶段停在 scoring，插件拿到 ready 即替换为结果，不再轮询；
        - 附带分片进度 done_chunks / total_chunks（已完成转写分片数 / 总分片数，
          无记录时为 0/0），供反面「转写中… (x/x)」展示真实进度。
        """
        with stage_lock:
            stage = stages.get(request_id) if request_id else None
        if stage is None:
            stage = "transcribing" if _asr_loaded() else "starting_model"
        done_chunks, total_chunks = 0, 0
        with record_lock:
            rec = progress_states.get(request_id)
            if rec is not None:
                with rec.cond:
                    done_chunks = len(rec.texts)
                    total_chunks = len(rec.windows)
            elif request_id in progress_counts:
                done_chunks, total_chunks = progress_counts[request_id]
        # 旧签名（离线单片）录音器不写 windows，用已完成数兜底，避免 (1/0)
        if total_chunks < done_chunks:
            total_chunks = done_chunks
        return JSONResponse(
            status_code=200,
            content={
                "stage": stage,
                "done_chunks": done_chunks,
                "total_chunks": total_chunks,
            },
        )

    # ----------------------------- POST /record_submit --------------------- #
    @app.post("/record_submit")
    def record_submit(req: RecordSubmitRequest) -> JSONResponse:
        """三步式第 2 步（是）：等待提前转写完成 → 合并 → 判分；暂存一次性消费。"""
        try:
            extract_card(req.front_html, req.back_html)
        except AnswerExtractError as exc:
            return _error(400, str(exc), "ANSWER_COUNT_MISMATCH")

        with record_lock:
            state = pending_states.pop(req.request_id, None)
        if state is None:
            return _error(409, "没有待提交的录音（可能已丢弃或已提交）", "NO_RECORDING")
        state.request_id = req.request_id
        # 提交入口即按 loaded 决定初始阶段：已就绪直接 transcribing，否则 starting_model
        _set_stage(
            req.request_id,
            "transcribing" if _asr_loaded() else "starting_model",
            reset=True,
        )
        return _finish_evaluation(state, req.front_html, req.back_html)

    # ----------------------------- POST /record_discard -------------------- #
    @app.post("/record_discard")
    def record_discard(req: StopRecordingRequest) -> JSONResponse:
        """三步式（否）：丢弃已提前转写的分片与暂存状态；仍在录音则停止并标记丢弃。

        幂等；不触发合并与判分。
        """
        rid = req.request_id
        with record_lock:
            ev = stop_events.get(rid)
            if ev is not None:
                ev.set()
            pending = pending_states.pop(rid, None)
            active = active_states.get(rid)
            progress_states.pop(rid, None)
            progress_counts.pop(rid, None)
            if len(discarded_ids) >= 128:
                discarded_ids.clear()
            discarded_ids.add(rid)
        if pending is not None:
            pending.mark_discarded()
        if active is not None:
            active.mark_discarded()
        discarded = bool(pending is not None or ev is not None or active is not None)
        return JSONResponse(
            status_code=200,
            content={"ok": True, "discarded": discarded},
        )

    # -------------------------- POST /record_and_evaluate ------------------ #
    @app.post("/record_and_evaluate")
    def record_and_evaluate(req: RecordAndEvaluateRequest) -> JSONResponse:
        # 先做一次数量校验，避免白录音（不改变后续判分结果）
        try:
            extract_card(req.front_html, req.back_html)
        except AnswerExtractError as exc:
            return _error(400, str(exc), "ANSWER_COUNT_MISMATCH")

        max_s = req.max_seconds if req.max_seconds is not None else cfg["max_record_seconds"]

        # 1. 录音：RecorderError 或任意录音异常 → 503 RECORD_FAILED
        # 带 request_id 时登记停止事件，供 POST /record_stop 手动停止录音。
        stop_event = None
        if req.request_id:
            stop_event = threading.Event()
            with record_lock:
                stop_events[req.request_id] = stop_event
                if req.request_id in early_stops:
                    early_stops.discard(req.request_id)
                    stop_event.set()

        def _should_stop() -> bool:
            return bool(stop_event is not None and stop_event.is_set())

        state = _Recording()
        use_stream = _recorder_accepts_on_block(recorder)
        on_block = _make_on_block(state) if use_stream else None

        try:
            try:
                if use_stream:
                    wav = recorder(max_s, should_stop=_should_stop, on_block=on_block)
                else:
                    wav = recorder(max_s, should_stop=_should_stop)
            finally:
                if req.request_id:
                    with record_lock:
                        stop_events.pop(req.request_id, None)
        except Exception as exc:
            state.mark_discarded()
            return _error(503, str(exc) or "录音失败", "RECORD_FAILED")

        # 2/3. 分片转写（流式已提前派发；旧签名在此离线切片入队）→ 合并 → 判分
        if not use_stream:
            _enqueue_offline(state, wav)
        _finalize(state)
        return _finish_evaluation(state, req.front_html, req.back_html)

    return app


# --------------------------------- 入口 ------------------------------------ #
def main() -> None:
    """读取本地配置并启动 uvicorn（仅监听本机回环地址）。"""
    import uvicorn

    cfg = cfgmod.load_config()
    app = create_app(cfg)
    uvicorn.run(app, host=cfg["listen_host"], port=cfg["listen_port"], log_level="info")


if __name__ == "__main__":
    main()
