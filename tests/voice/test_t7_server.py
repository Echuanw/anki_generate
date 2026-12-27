"""T7 用例：本地判分 HTTP 服务（F5）。

被测模块：voice_service/server.py（FastAPI）
契约：
  - create_app(config: dict | None = None, *, recorder=None, evoice_client=None, llm_call=None) -> FastAPI
      * config 为 None 时用 config.load_config()；为 dict 时直接使用（含默认合并由调用方保证，至少包含 DEFAULT_CONFIG 字段）。
      * recorder: callable(max_seconds: float) -> bytes（WAV 字节）；None 时默认用 recorder.record_wav（取 config 的 max_record_seconds / microphone_device / silence_stop_seconds）。
      * evoice_client: 需提供 .transcribe(wav_bytes, asr_id="") -> str；None 时默认用 evoice_client.create_client(config)。
      * llm_call: 透传给 evaluator.evaluate_card 的 llm_call；None 时走默认 call_llm。
  - 路由：
      GET  /health -> 200 {"status": "ok", "evoice": "ok"|"unavailable", "llm": "ok"|"unavailable"}
           探活必须绕过环境代理（requests.Session trust_env=False）、超时短（<=3s）；evoice 探 GET {evoice_url}/ 任意 HTTP 响应算 ok，连接失败算 unavailable；
           llm 探 GET {llm_base_url}/models（有 llm_api_key 则带 Bearer），HTTP 200 算 ok，否则 unavailable。
      POST /evaluate  body {"front_html": str, "back_html": str, "transcript": str}
           -> 200 返回 evaluator.evaluate_card 的完整 6.4 JSON；
           -> AnswerExtractError（空位/答案数量不一致）返回 400 {"error": str, "code": "ANSWER_COUNT_MISMATCH"}。
      POST /record_and_evaluate body {"front_html": str, "back_html": str, "max_seconds": float | None}
           步骤：录音(recorder(max_seconds 或 config["max_record_seconds"])) → 转写(evoice_client.transcribe(wav)) → 判分(evaluate_card)；
           -> 200 返回完整 6.4 JSON（transcript 为识别文本）；
           -> evoice 鉴权失败（EvoiceAuthError）返回 401 {"error": 非空, "code": "AUTH_FAILED"}，且不得继续调用判分；
           -> evoice 不可达（EvoiceUnavailableError）返回 503 {"error": 非空, "code": "SERVICE_UNAVAILABLE"}；
           -> evoice 其它失败（EvoiceError）返回 502 {"error": 非空, "code": "TRANSCRIBE_FAILED"}；
           -> 录音失败（RecorderError 或任意录音异常）返回 503 {"error": 非空, "code": "RECORD_FAILED"}。
  - main()：读取本地配置（load_config()），启动 uvicorn，监听 config["listen_host"]:config["listen_port"]（仅本机回环）。
  - 模块导入时不得加载配置（不能因缺 config.json 而导入失败）；直接 `python -m voice_service.server` 启动。
"""
from __future__ import annotations

import json
import socket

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

    def fake_recorder(max_seconds):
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
        recorder=lambda ms: (rec_calls.append(ms), WAV)[1],
        evoice_client=FakeEvoice(),
    )
    resp = client.post(
        "/record_and_evaluate", json={"front_html": FRONT_2, "back_html": BACK_2}
    )
    assert resp.status_code == 200
    assert rec_calls == [60]


def test_record_and_evaluate_auth_failed_returns_401_and_skips_llm():
    ev = FakeEvoice(exc=EvoiceAuthError("口令失效", code="AUTH_FAILED"))
    client, llm_calls = _make_client(recorder=lambda ms: WAV, evoice_client=ev)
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
    client, _ = _make_client(recorder=lambda ms: WAV, evoice_client=ev)
    resp = client.post(
        "/record_and_evaluate", json={"front_html": FRONT_2, "back_html": BACK_2}
    )
    assert resp.status_code == 503
    assert resp.json()["code"] == "SERVICE_UNAVAILABLE"


def test_record_and_evaluate_transcribe_failed_returns_502():
    ev = FakeEvoice(exc=EvoiceError("sse error", code="TRANSCRIBE_FAILED"))
    client, _ = _make_client(recorder=lambda ms: WAV, evoice_client=ev)
    resp = client.post(
        "/record_and_evaluate", json={"front_html": FRONT_2, "back_html": BACK_2}
    )
    assert resp.status_code == 502
    assert resp.json()["code"] == "TRANSCRIBE_FAILED"


def test_record_and_evaluate_recorder_failure_returns_503_record_failed():
    def bad_recorder(max_seconds):
        raise RecorderError("录音设备打不开")

    client, _ = _make_client(recorder=bad_recorder)
    resp = client.post(
        "/record_and_evaluate", json={"front_html": FRONT_2, "back_html": BACK_2}
    )
    assert resp.status_code == 503
    body = resp.json()
    assert body["code"] == "RECORD_FAILED"
    assert body["error"]


def test_module_import_does_not_require_config_file():
    # server 模块已在测试顶部导入成功即证明不在导入期加载 config.json
    assert hasattr(server, "create_app")
    assert callable(getattr(server, "main", None))
