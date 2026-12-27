"""本地判分 HTTP 服务（F5 / T7）。

常驻 127.0.0.1:18765 的 FastAPI 服务（契约见
docs/语音判题/语音判题-架构设计.md 第 6.4、8 节）：

  GET  /health              -> {"status", "evoice", "llm"} 依赖探活
  POST /evaluate            -> 纯文本判分（跳过录音与转写）
  POST /record_and_evaluate -> 一步完成：录音 → evoice 转写 → 判分（旧的兼容接口）
  POST /record_start        -> 三步式第 1 步：录音并暂存 WAV（不转写、不判分），返回 {ok, discarded}
  POST /record_stop         -> 通知进行中的录音立即停止（按 request_id 匹配）
  POST /record_submit       -> 三步式第 2 步：确认提交，对暂存 WAV 转写并判分（成功后删除暂存）
  POST /record_discard      -> 三步式第 3 步（否）：丢弃暂存 WAV / 取消进行中的录音（不转写不判分）

依赖注入（便于单测）：
  create_app(config=None, *, recorder=None, evoice_client=None, llm_call=None)
    - config 为 None 时调用 config.load_config()；为 dict 时直接使用；
    - recorder: callable(max_seconds, should_stop=None) -> WAV bytes；
      should_stop 为无参可调用，返回 True 表示应立即停止录音；默认用 recorder.record_wav；
    - evoice_client: 需有 .transcribe(wav_bytes) -> str；默认 evoice_client.create_client(cfg)；
    - llm_call: 透传给 evaluator.evaluate_card 的 llm_call。

模块导入时不加载配置文件（缺 config.json 也能 import）；
`python -m voice_service.server` 启动时读取本地配置并监听 listen_host:listen_port。
"""
from __future__ import annotations

import threading

import requests
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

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

    # 默认录音器：按配置取设备与静音停止时长
    if recorder is None:
        def _default_recorder(max_seconds: float, should_stop=None) -> bytes:
            return record_wav(
                max_seconds=max_seconds,
                device=cfg.get("microphone_device"),
                silence_stop_seconds=cfg.get("silence_stop_seconds", 2.0),
                should_stop=should_stop,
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
    # 三步式流程：record_start 录完暂存 WAV（不转写不判分），confirm 提交才处理，否直接丢弃
    pending_wavs: dict[str, bytes] = {}
    discarded_ids: set[str] = set()
    max_pending_wavs = 8

    def _transcribe_and_score(wav: bytes, front_html: str, back_html: str) -> JSONResponse:
        """转写 + 判分（/record_and_evaluate 与 /record_submit 共用的第 2、3 步）。"""
        try:
            transcript = evoice_client.transcribe(wav)
        except EvoiceAuthError as exc:
            return _error(401, str(exc) or "evoice 鉴权失败", "AUTH_FAILED")
        except EvoiceUnavailableError as exc:
            return _error(503, str(exc) or "evoice 服务不可达", "SERVICE_UNAVAILABLE")
        except EvoiceError as exc:
            return _error(502, str(exc) or "evoice 转写失败", "TRANSCRIBE_FAILED")

        try:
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
        except Exception as exc:
            return _error(500, str(exc), "INTERNAL_ERROR")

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
        """三步式第 1 步：录音并暂存 WAV（阻塞到录音结束；不转写、不判分）。

        - 录音结束（静音自动停 / 达上限 / /record_stop）后把 WAV 暂存在内存中，
          等待 /record_submit 提交或 /record_discard 丢弃；
        - 期间被 /record_discard 取消：不暂存，返回 {"ok": True, "discarded": True}；
        - 录音失败：503 {"error", "code": "RECORD_FAILED"}。
        """
        rid = req.request_id
        max_s = req.max_seconds if req.max_seconds is not None else cfg["max_record_seconds"]
        stop_event = threading.Event()
        with record_lock:
            if rid in discarded_ids:
                # 丢弃请求先到（用户刚开始录音就取消/翻面/切卡）：直接放弃，不开麦
                discarded_ids.discard(rid)
                return JSONResponse(status_code=200, content={"ok": True, "discarded": True})
            stop_events[rid] = stop_event
            if rid in early_stops:
                early_stops.discard(rid)
                stop_event.set()
            pending_wavs.pop(rid, None)

        def _should_stop() -> bool:
            return stop_event.is_set()

        try:
            try:
                wav = recorder(max_s, should_stop=_should_stop)
            finally:
                with record_lock:
                    if stop_events.get(rid) is stop_event:
                        stop_events.pop(rid, None)
        except Exception as exc:
            with record_lock:
                discarded_ids.discard(rid)
            return _error(503, str(exc) or "录音失败", "RECORD_FAILED")

        with record_lock:
            if rid in discarded_ids:
                discarded_ids.discard(rid)
                return JSONResponse(status_code=200, content={"ok": True, "discarded": True})
            pending_wavs[rid] = wav
            while len(pending_wavs) > max_pending_wavs:
                pending_wavs.pop(next(iter(pending_wavs)))
        return JSONResponse(status_code=200, content={"ok": True, "discarded": False})

    # ----------------------------- POST /record_submit --------------------- #
    @app.post("/record_submit")
    def record_submit(req: RecordSubmitRequest) -> JSONResponse:
        """三步式第 2 步（是）：对暂存的 WAV 转写并判分；暂存音频一次性消费。"""
        try:
            extract_card(req.front_html, req.back_html)
        except AnswerExtractError as exc:
            return _error(400, str(exc), "ANSWER_COUNT_MISMATCH")

        with record_lock:
            wav = pending_wavs.pop(req.request_id, None)
        if wav is None:
            return _error(409, "没有待提交的录音（可能已丢弃或已提交）", "NO_RECORDING")
        return _transcribe_and_score(wav, req.front_html, req.back_html)

    # ----------------------------- POST /record_discard -------------------- #
    @app.post("/record_discard")
    def record_discard(req: StopRecordingRequest) -> JSONResponse:
        """三步式（否）：丢弃暂存 WAV；若仍在录音则同时置位停止事件并标记丢弃。

        幂等；不触发转写与判分。
        """
        rid = req.request_id
        with record_lock:
            ev = stop_events.get(rid)
            if ev is not None:
                ev.set()
            removed = pending_wavs.pop(rid, None) is not None
            if len(discarded_ids) >= 128:
                discarded_ids.clear()
            discarded_ids.add(rid)
        return JSONResponse(
            status_code=200,
            content={"ok": True, "discarded": bool(removed or ev is not None)},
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

        try:
            try:
                wav = recorder(max_s, should_stop=_should_stop)
            finally:
                if req.request_id:
                    with record_lock:
                        stop_events.pop(req.request_id, None)
        except Exception as exc:
            return _error(503, str(exc) or "录音失败", "RECORD_FAILED")

        # 2/3. 转写 + 判分
        return _transcribe_and_score(wav, req.front_html, req.back_html)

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