"""T7 用例：本地判分 HTTP 服务（F5）。

被测模块：voice_service/server.py（FastAPI）
契约：
  - create_app(config: dict | None = None, *, recorder=None, evoice_client=None, llm_call=None) -> FastAPI
      * config 为 None 时用 config.load_config()；为 dict 时直接使用（含默认合并由调用方保证，至少包含 DEFAULT_CONFIG 字段）。
      * recorder: callable(max_seconds: float, should_stop=None) -> bytes（WAV 字节）；
          should_stop 为无参可调用，返回 True 表示应立即停止录音；None 时默认用 recorder.record_wav
          （取 config 的 max_record_seconds / microphone_device / silence_stop_seconds）。
      * evoice_client: 需提供 .transcribe(wav_bytes, asr_id="") -> str；None 时默认用 evoice_client.create_client(config)。
      * llm_call: 透传给 evaluator.evaluate_card 的 llm_call；None 时走默认 call_llm。
  - 路由：
      GET  /health -> 200 {"status": "ok", "evoice": "ok"|"unavailable", "llm": "ok"|"unavailable"}
           探活必须绕过环境代理（requests.Session trust_env=False）、超时短（<=3s）；evoice 探 GET {evoice_url}/ 任意 HTTP 响应算 ok，连接失败算 unavailable；
           llm 探 GET {llm_base_url}/models（有 llm_api_key 则带 Bearer），HTTP 200 算 ok，否则 unavailable。
      POST /evaluate  body {"front_html": str, "back_html": str, "transcript": str}
           -> 200 返回 evaluator.evaluate_card 的完整 6.4 JSON；
           -> AnswerExtractError（空位/答案数量不一致）返回 400 {"error": str, "code": "ANSWER_COUNT_MISMATCH"}。
      POST /record_and_evaluate body {"front_html": str, "back_html": str, "max_seconds": float | None, "request_id": str | None}
           步骤：录音(recorder(max_seconds 或 config["max_record_seconds"], should_stop=可调用)) → 转写(evoice_client.transcribe(wav)) → 判分(evaluate_card)；
           request_id 非空时登记停止事件：POST /record_stop 置位后 recorder 的 should_stop() 返回 True（手动停止录音）。
           -> 200 返回完整 6.4 JSON（transcript 为识别文本）；
           -> evoice 鉴权失败（EvoiceAuthError）返回 401 {"error": 非空, "code": "AUTH_FAILED"}，且不得继续调用判分；
           -> evoice 不可达（EvoiceUnavailableError）返回 503 {"error": 非空, "code": "SERVICE_UNAVAILABLE"}；
           -> evoice 其它失败（EvoiceError）返回 502 {"error": 非空, "code": "TRANSCRIBE_FAILED"}；
           -> 录音失败（RecorderError 或任意录音异常）返回 503 {"error": 非空, "code": "RECORD_FAILED"}。
      POST /record_stop body {"request_id": str}
           -> 200 {"ok": True, "stopped": True|False}：
              匹配正在录音的 request_id → 置位停止事件（stopped=True）；
              未匹配（尚未开始/已结束）→ 登记提前停止（stopped=False），同 id 的 /record_and_evaluate 一进入录音即生效；
              幂等，重复调用不报错；录音结束时清理登记。
  - main()：读取本地配置（load_config()），启动 uvicorn，监听 config["listen_host"]:config["listen_port"]（仅本机回环）。
  - 模块导入时不得加载配置（不能因缺 config-voice.json 而导入失败）；直接 `python -m voice_service.server` 启动。
"""
from __future__ import annotations

import json
import socket
import threading
import time

import pytest
from fastapi.testclient import TestClient

from voice_service import config as cfgmod
from voice_service import server
from voice_service.evoice_client import EvoiceAuthError, EvoiceError, EvoiceUnavailableError
from voice_service.recorder import RecorderError

FRONT_2 = '<p>包括<span class="blank"></span>与<span class="blank"></span></p>'
BACK_2 = '<p>包括<span class="ans">整体规划</span>与<span class="ans">整体控制</span></p>'
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _dead_cfg() -> dict:
    cfg = dict(cfgmod.DEFAULT_CONFIG)
    cfg["evoice_url"] = f"http://127.0.0.1:{_closed_port()}"
    cfg["llm_base_url"] = f"http://127.0.0.1:{_closed_port()}/v1"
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


class FakeEvoice:
    def __init__(self, text="整体规划整体控制", exc=None):
        self.text = text
        self.exc = exc
        self.calls = []

    def transcribe(self, wav_bytes, asr_id=""):
        self.calls.append(wav_bytes)
        if self.exc is not None:
            raise self.exc
        return self.text


def _make_client(recorder=None, evoice_client=None, llm_call=None, llm_verdicts=("correct", "correct")):
    llm_calls = []

    def fake_llm(messages):
        llm_calls.append(messages)
        if callable(llm_verdicts):
            return llm_verdicts(messages)
        return _llm_json(llm_verdicts)

    app = server.create_app(
        _dead_cfg(),
        recorder=recorder,
        evoice_client=evoice_client,
        llm_call=llm_call if llm_call is not None else fake_llm,
    )
    return TestClient(app), llm_calls


# ------------------------------- /health --------------------------------- #
def test_health_returns_200_with_dependency_fields():
    client, _ = _make_client()
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) >= {"status", "evoice", "llm"}
    assert body["status"] == "ok"
    assert body["evoice"] in {"ok", "unavailable", "auth_failed"}
    assert body["llm"] in {"ok", "unavailable"}


def test_health_reports_unavailable_for_dead_dependencies():
    client, _ = _make_client()
    body = client.get("/health").json()
    assert body["evoice"] == "unavailable"
    assert body["llm"] == "unavailable"


# ------------------------------- /evaluate ------------------------------- #
def test_evaluate_happy_path_returns_six_four_json():
    client, llm_calls = _make_client(llm_verdicts=("correct", "partial"))
    resp = client.post(
        "/evaluate",
        json={"front_html": FRONT_2, "back_html": BACK_2, "transcript": "整体规划 还有控制"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {"transcript", "results", "summary", "suggested_button", "degraded"}
    assert body["transcript"] == "整体规划 还有控制"
    assert body["degraded"] is False
    assert [r["blank"] for r in body["results"]] == [1, 2]
    assert [r["expected"] for r in body["results"]] == ["整体规划", "整体控制"]
    assert [r["verdict"] for r in body["results"]] == ["correct", "partial"]
    assert len(llm_calls) == 1


def test_evaluate_count_mismatch_returns_400():
    client, _ = _make_client()
    resp = client.post(
        "/evaluate",
        json={
            "front_html": FRONT_2,
            "back_html": '<p>只有<span class="ans">整体规划</span></p>',
            "transcript": "整体规划",
        },
    )
    assert resp.status_code == 400
    body = resp.json()
    assert body["code"] == "ANSWER_COUNT_MISMATCH"
    assert body["error"]


def test_evaluate_missing_field_returns_422():
    client, _ = _make_client()
    resp = client.post("/evaluate", json={"front_html": FRONT_2, "back_html": BACK_2})
    assert resp.status_code == 422


def test_evaluate_llm_failure_degrades_not_500():
    def boom(messages):
        raise TimeoutError("llm timeout")

    client, _ = _make_client(llm_call=boom)
    resp = client.post(
        "/evaluate",
        json={"front_html": FRONT_2, "back_html": BACK_2, "transcript": "整体规划"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["degraded"] is True
    assert len(body["results"]) == 2


# -------------------------- /record_and_evaluate ------------------------- #
def test_record_and_evaluate_full_pipeline():
    rec_calls = []
    ev = FakeEvoice(text="整体规划还有整体控制")

    def fake_recorder(max_seconds, should_stop=None):
        rec_calls.append(max_seconds)
        return WAV

    client, llm_calls = _make_client(recorder=fake_recorder, evoice_client=ev)
    resp = client.post(
        "/record_and_evaluate",
        json={"front_html": FRONT_2, "back_html": BACK_2, "max_seconds": 15},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {"transcript", "results", "summary", "suggested_button", "degraded"}
    assert body["transcript"] == "整体规划还有整体控制"
    assert [r["verdict"] for r in body["results"]] == ["correct", "correct"]
    assert rec_calls == [15]
    assert ev.calls == [WAV]
    assert len(llm_calls) == 1


def test_record_and_evaluate_default_max_seconds_from_config():
    rec_calls = []
    client, _ = _make_client(
        recorder=lambda ms, should_stop=None: (rec_calls.append(ms), WAV)[1],
        evoice_client=FakeEvoice(),
    )
    resp = client.post(
        "/record_and_evaluate", json={"front_html": FRONT_2, "back_html": BACK_2}
    )
    assert resp.status_code == 200
    assert rec_calls == [300]


def test_record_and_evaluate_auth_failed_returns_401_and_skips_llm():
    ev = FakeEvoice(exc=EvoiceAuthError("口令失效", code="AUTH_FAILED"))
    client, llm_calls = _make_client(recorder=lambda ms, should_stop=None: WAV, evoice_client=ev)
    resp = client.post(
        "/record_and_evaluate", json={"front_html": FRONT_2, "back_html": BACK_2}
    )
    assert resp.status_code == 401
    body = resp.json()
    assert body["code"] == "AUTH_FAILED"
    assert body["error"]
    assert llm_calls == [], "鉴权失败后不应继续调用判分"


def test_record_and_evaluate_evoice_unavailable_returns_503():
    ev = FakeEvoice(exc=EvoiceUnavailableError("不可达", code="SERVICE_UNAVAILABLE"))
    client, _ = _make_client(recorder=lambda ms, should_stop=None: WAV, evoice_client=ev)
    resp = client.post(
        "/record_and_evaluate", json={"front_html": FRONT_2, "back_html": BACK_2}
    )
    assert resp.status_code == 503
    assert resp.json()["code"] == "SERVICE_UNAVAILABLE"


def test_record_and_evaluate_transcribe_failed_returns_502():
    ev = FakeEvoice(exc=EvoiceError("sse error", code="TRANSCRIBE_FAILED"))
    client, _ = _make_client(recorder=lambda ms, should_stop=None: WAV, evoice_client=ev)
    resp = client.post(
        "/record_and_evaluate", json={"front_html": FRONT_2, "back_html": BACK_2}
    )
    assert resp.status_code == 502
    assert resp.json()["code"] == "TRANSCRIBE_FAILED"


def test_record_and_evaluate_recorder_failure_returns_503_record_failed():
    def bad_recorder(max_seconds, should_stop=None):
        raise RecorderError("录音设备打不开")

    client, _ = _make_client(recorder=bad_recorder)
    resp = client.post(
        "/record_and_evaluate", json={"front_html": FRONT_2, "back_html": BACK_2}
    )
    assert resp.status_code == 503
    body = resp.json()
    assert body["code"] == "RECORD_FAILED"
    assert body["error"]


# ------------------------------ /record_stop ----------------------------- #
def _make_stop_app(recorder):
    def fake_llm(messages):
        return _llm_json(("correct", "correct"))

    return server.create_app(
        _dead_cfg(), recorder=recorder, evoice_client=FakeEvoice(), llm_call=fake_llm
    )


def test_record_stop_unknown_id_is_idempotent():
    client = TestClient(_make_stop_app(lambda ms, should_stop=None: WAV))
    r1 = client.post("/record_stop", json={"request_id": "nobody"})
    assert r1.status_code == 200
    assert r1.json() == {"ok": True, "stopped": False}
    r2 = client.post("/record_stop", json={"request_id": "nobody"})
    assert r2.status_code == 200 and r2.json()["stopped"] is False


def test_record_stop_before_recording_takes_effect_immediately():
    seen = {}

    def rec(ms, should_stop=None):
        seen["stopped_at_start"] = bool(should_stop and should_stop())
        return WAV

    client = TestClient(_make_stop_app(rec))
    early = client.post("/record_stop", json={"request_id": "rid-early"})
    assert early.status_code == 200 and early.json()["stopped"] is False
    resp = client.post(
        "/record_and_evaluate",
        json={"front_html": FRONT_2, "back_html": BACK_2, "request_id": "rid-early"},
    )
    assert resp.status_code == 200
    assert seen["stopped_at_start"] is True, "先到的停止请求应对随后的同 id 录音立即生效"


def test_record_stop_interrupts_active_recording():
    started = threading.Event()
    finished = threading.Event()
    seen = {}

    def rec(ms, should_stop=None):
        started.set()
        deadline = time.time() + 5.0
        while time.time() < deadline and not (should_stop and should_stop()):
            time.sleep(0.01)
        finished.set()
        seen["stopped"] = bool(should_stop and should_stop())
        return WAV

    app = _make_stop_app(rec)
    c_rec = TestClient(app)
    c_stop = TestClient(app)
    out = {}

    def do_record():
        resp = c_rec.post(
            "/record_and_evaluate",
            json={"front_html": FRONT_2, "back_html": BACK_2, "request_id": "rid-live"},
        )
        out["status"] = resp.status_code
        out["body"] = resp.json()

    t = threading.Thread(target=do_record)
    t.start()
    assert started.wait(3.0), "录音应已开始"
    rs = c_stop.post("/record_stop", json={"request_id": "rid-live"})
    assert rs.status_code == 200 and rs.json()["stopped"] is True
    assert finished.wait(3.0), "停止事件应让录音立即返回"
    t.join(5.0)
    assert out["status"] == 200
    assert seen["stopped"] is True
    # 录音结束后登记已清理：再次 stop 视为未命中
    again = c_stop.post("/record_stop", json={"request_id": "rid-live"})
    assert again.status_code == 200 and again.json()["stopped"] is False


def test_record_without_request_id_should_stop_always_false():
    seen = {}

    def rec(ms, should_stop=None):
        seen["v"] = should_stop() if callable(should_stop) else None
        return WAV

    client = TestClient(_make_stop_app(rec))
    resp = client.post(
        "/record_and_evaluate", json={"front_html": FRONT_2, "back_html": BACK_2}
    )
    assert resp.status_code == 200
    assert seen["v"] is False


# --------------- 三步式：/record_start / record_submit / discard ---------- #
def _make_client_reuse(app):
    return TestClient(app)


def test_staged_record_start_only_records_and_submit_scores():
    ev = FakeEvoice(text="整体规划还有整体控制")
    rec_calls = []

    def rec(ms, should_stop=None):
        rec_calls.append(ms)
        return WAV

    client, llm_calls = _make_client(recorder=rec, evoice_client=ev)
    r = client.post("/record_start", json={"request_id": "rid-s1", "max_seconds": 12})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "discarded": False}
    assert rec_calls == [12]
    assert ev.calls == [], "record_start 只录音，不应触发转写"
    assert llm_calls == [], "record_start 不应触发判分"

    s = client.post(
        "/record_submit",
        json={"request_id": "rid-s1", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 200
    body = s.json()
    assert body["transcript"] == "整体规划还有整体控制"
    assert [x["verdict"] for x in body["results"]] == ["correct", "correct"]
    assert ev.calls == [WAV]
    assert len(llm_calls) == 1

    # 暂存音频一次性消费：重复提交 409 NO_RECORDING，不再转写
    again = client.post(
        "/record_submit",
        json={"request_id": "rid-s1", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert again.status_code == 409
    assert again.json()["code"] == "NO_RECORDING"
    assert len(ev.calls) == 1


def test_staged_record_discard_drops_audio_without_transcribing():
    ev = FakeEvoice()
    client, llm_calls = _make_client(recorder=lambda ms, should_stop=None: WAV, evoice_client=ev)
    assert client.post("/record_start", json={"request_id": "rid-d1"}).status_code == 200
    d = client.post("/record_discard", json={"request_id": "rid-d1"})
    assert d.status_code == 200 and d.json() == {"ok": True, "discarded": True}
    # 丢弃后提交失败，且整个过程不转写、不判分
    s = client.post(
        "/record_submit",
        json={"request_id": "rid-d1", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 409 and s.json()["code"] == "NO_RECORDING"
    assert ev.calls == [] and llm_calls == [], "点击否后不得转写或判分"


def test_staged_record_discard_unknown_id_is_idempotent():
    client, _ = _make_client(recorder=lambda ms, should_stop=None: WAV)
    r = client.post("/record_discard", json={"request_id": "nope"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "discarded": False}


def test_staged_record_start_after_discard_does_not_record():
    """丢弃请求先于录音请求到达：同 id 录音应直接放弃，不打开麦克风。"""
    rec_calls = []
    client, _ = _make_client(
        recorder=lambda ms, should_stop=None: (rec_calls.append(ms), WAV)[1]
    )
    d = client.post("/record_discard", json={"request_id": "rid-early-discard"})
    assert d.status_code == 200 and d.json() == {"ok": True, "discarded": False}
    r = client.post("/record_start", json={"request_id": "rid-early-discard"})
    assert r.status_code == 200 and r.json() == {"ok": True, "discarded": True}
    assert rec_calls == [], "先到的丢弃请求应让同 id 的录音立即放弃（不开麦）"
    s = client.post(
        "/record_submit",
        json={"request_id": "rid-early-discard", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 409 and s.json()["code"] == "NO_RECORDING"


def test_staged_record_start_default_max_seconds_from_config():
    rec_calls = []
    client, _ = _make_client(
        recorder=lambda ms, should_stop=None: (rec_calls.append(ms), WAV)[1],
        evoice_client=FakeEvoice(),
    )
    r = client.post("/record_start", json={"request_id": "rid-def"})
    assert r.status_code == 200
    assert rec_calls == [300]


def test_staged_record_start_recorder_failure_returns_503():
    def bad_recorder(max_seconds, should_stop=None):
        raise RecorderError("录音设备打不开")

    client, _ = _make_client(recorder=bad_recorder)
    r = client.post("/record_start", json={"request_id": "rid-bad"})
    assert r.status_code == 503
    body = r.json()
    assert body["code"] == "RECORD_FAILED" and body["error"]


def test_staged_record_submit_auth_failed_returns_401_and_skips_llm():
    ev = FakeEvoice(exc=EvoiceAuthError("口令失效", code="AUTH_FAILED"))
    client, llm_calls = _make_client(recorder=lambda ms, should_stop=None: WAV, evoice_client=ev)
    assert client.post("/record_start", json={"request_id": "rid-auth"}).status_code == 200
    s = client.post(
        "/record_submit",
        json={"request_id": "rid-auth", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 401
    assert s.json()["code"] == "AUTH_FAILED"
    assert llm_calls == [], "鉴权失败后不应继续调用判分"


def test_staged_record_stop_then_submit_uses_stored_audio():
    started = threading.Event()
    finished = threading.Event()

    def rec(ms, should_stop=None):
        started.set()
        deadline = time.time() + 5.0
        while time.time() < deadline and not (should_stop and should_stop()):
            time.sleep(0.01)
        finished.set()
        return WAV

    ev = FakeEvoice(text="整体规划还有整体控制")

    def fake_llm(messages):
        return _llm_json(("correct", "correct"))

    app = server.create_app(_dead_cfg(), recorder=rec, evoice_client=ev, llm_call=fake_llm)
    c_start = TestClient(app)
    c_ctrl = TestClient(app)
    out = {}

    def do_start():
        r = c_start.post("/record_start", json={"request_id": "rid-live", "max_seconds": 30})
        out["status"] = r.status_code
        out["body"] = r.json()

    t = threading.Thread(target=do_start)
    t.start()
    assert started.wait(3.0), "录音应已开始"
    rs = c_ctrl.post("/record_stop", json={"request_id": "rid-live"})
    assert rs.status_code == 200 and rs.json()["stopped"] is True
    assert finished.wait(3.0), "停止事件应让录音立即返回"
    t.join(5.0)
    assert out["status"] == 200
    assert out["body"] == {"ok": True, "discarded": False}

    s = c_ctrl.post(
        "/record_submit",
        json={"request_id": "rid-live", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 200
    assert s.json()["transcript"] == "整体规划还有整体控制"
    assert ev.calls == [WAV]


def test_staged_record_discard_while_recording_stops_and_drops():
    started = threading.Event()
    finished = threading.Event()

    def rec(ms, should_stop=None):
        started.set()
        deadline = time.time() + 5.0
        while time.time() < deadline and not (should_stop and should_stop()):
            time.sleep(0.01)
        finished.set()
        return WAV

    ev = FakeEvoice()
    app = server.create_app(_dead_cfg(), recorder=rec, evoice_client=ev)
    c_start = TestClient(app)
    c_ctrl = TestClient(app)
    out = {}

    def do_start():
        r = c_start.post("/record_start", json={"request_id": "rid-cancel", "max_seconds": 30})
        out["status"] = r.status_code
        out["body"] = r.json()

    t = threading.Thread(target=do_start)
    t.start()
    assert started.wait(3.0)
    d = c_ctrl.post("/record_discard", json={"request_id": "rid-cancel"})
    assert d.status_code == 200 and d.json() == {"ok": True, "discarded": True}
    assert finished.wait(3.0), "丢弃应同时让进行中的录音立即停止"
    t.join(5.0)
    assert out["status"] == 200
    assert out["body"] == {"ok": True, "discarded": True}, "被丢弃的录音不应暂存"

    s = c_ctrl.post(
        "/record_submit",
        json={"request_id": "rid-cancel", "front_html": FRONT_2, "back_html": BACK_2},
    )
    assert s.status_code == 409 and s.json()["code"] == "NO_RECORDING"
    assert ev.calls == [], "丢弃的录音不得转写"


def test_module_import_does_not_require_config_file():
    # server 模块已在测试顶部导入成功即证明不在导入期加载 config-voice.json
    assert hasattr(server, "create_app")
    assert callable(getattr(server, "main", None))
