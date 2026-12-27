"""T22 用例：反面加载文案由真实阶段驱动（模型就绪 / 首个 delta / 打分）。

背景：此前 TaskStore pending 一律映射「启动转写模型中」，导致转写模型已常驻时
第二题翻面仍错误显示「启动转写模型中」。本用例验证完整链路：
  - evoice_client.model_loaded() 读 /api/asr-models 的 loaded + default；
  - evoice_client.transcribe(on_first_delta=...) 首个非空 SSE delta 触发一次；
  - server 在每个分片发送前探测 loaded 决定 starting_model / transcribing，
    首个 delta 校正为 transcribing，分片就绪进入打分前置 scoring，并经 /record_stage 暴露；
  - back_ui.resolve_display 按 stage 映射，缺省回落 starting_model（兼容旧契约）；
  - TaskStore.set_stage / TaskManager 阶段探测与轮询、on_show_answer 首屏实时探测。
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from anki_addon import back_ui, client as addon_client, controller
from voice_service import config as cfgmod
from voice_service import server
from voice_service.evoice_client import EvoiceAuthError, EvoiceClient

FRONT = '<p>包括<span class="blank"></span></p>'
BACK = '<p>包括<span class="ans">整体规划</span></p>'
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64


def _llm_json():
    return json.dumps(
        {"results": [{"blank": 1, "verdict": "correct", "reason": "ok"}],
         "summary": "答对 1/1 空", "suggested_button": "easy"},
        ensure_ascii=False,
    )


def _cfg():
    cfg = dict(cfgmod.DEFAULT_CONFIG)
    cfg["llm_timeout"] = 2
    return cfg


# --------------------------- evoice_client ----------------------------- #
class _MockEvoice:
    """最小 HTTP mock：/api/login、/api/asr-models、/api/transcribe（SSE）。"""

    def __init__(self, loaded=None, default="asr-default", deltas=None, asr_models_status=200):
        self.loaded = list(loaded) if loaded is not None else []
        self.default = default
        self.deltas = list(deltas) if deltas is not None else ["整体", "规划"]
        self.asr_models_status = asr_models_status
        self.login_calls = 0
        self.asr_models_calls = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _json(self, status, obj):
                payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                if status == 200:
                    self.send_header("Set-Cookie", "token=ok; Path=/")
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                if self.path == "/api/login":
                    outer.login_calls += 1
                    self._json(200, {"ok": True})
                    return
                if self.path == "/api/transcribe":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for d in outer.deltas:
                        self.wfile.write(
                            ("data: " + json.dumps({"delta": {"text": d}}, ensure_ascii=False) + "\n\n").encode("utf-8")
                        )
                    self.wfile.write(b'data: {"done": true}\n\n')
                    self.wfile.flush()
                    return
                self._json(404, {"error": "not found"})

            def do_GET(self):
                if self.path == "/api/asr-models":
                    outer.asr_models_calls += 1
                    self._json(
                        outer.asr_models_status,
                        {"default": outer.default, "loaded": outer.loaded},
                    )
                    return
                self._json(404, {"error": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def test_model_loaded_true_when_default_in_loaded():
    ev = _MockEvoice(loaded=["asr-default"], default="asr-default")
    try:
        c = EvoiceClient(ev.base_url, "pass")
        assert c.model_loaded() is True
        assert ev.login_calls == 1
        assert ev.asr_models_calls == 1
        assert c.model_loaded() is True
        assert ev.login_calls == 1, "已登录应复用 Cookie，不重复登录"
    finally:
        ev.close()


def test_model_loaded_false_when_default_absent():
    ev = _MockEvoice(loaded=["other-asr"], default="asr-default")
    try:
        assert EvoiceClient(ev.base_url, "pass").model_loaded() is False
    finally:
        ev.close()


def test_model_loaded_auth_failure_raises():
    ev = _MockEvoice(loaded=[], asr_models_status=401)
    try:
        with pytest.raises(EvoiceAuthError):
            EvoiceClient(ev.base_url, "pass").model_loaded()
    finally:
        ev.close()


def test_transcribe_on_first_delta_fires_once():
    ev = _MockEvoice(deltas=["整体", "规划", "控制"])
    try:
        fired = []
        text = EvoiceClient(ev.base_url, "pass").transcribe(
            WAV, on_first_delta=lambda: fired.append(1)
        )
        assert text == "整体规划控制"
        assert len(fired) == 1, "首个非空 delta 回调应只触发一次"
    finally:
        ev.close()


def test_transcribe_on_first_delta_no_delta_no_callback():
    ev = _MockEvoice(deltas=[])
    try:
        fired = []
        assert EvoiceClient(ev.base_url, "pass").transcribe(
            WAV, on_first_delta=lambda: fired.append(1)
        ) == ""
        assert fired == []
    finally:
        ev.close()


# ---------------------------- back_ui --------------------------------- #
@pytest.mark.parametrize(
    "stage,expect",
    [
        ("starting_model", "starting_model"),
        ("transcribing", "transcribing"),
        ("scoring", "scoring"),
        (None, "starting_model"),
        ("unknown", "starting_model"),
    ],
)
def test_resolve_display_pending_by_stage(stage, expect):
    entry = {"status": "pending"}
    if stage is not None:
        entry["stage"] = stage
    state, _ = back_ui.resolve_display(entry)
    assert state == expect


def test_stage_texts_match_reality():
    assert "启动转写模型中" in back_ui.render_back_state("starting_model", 0.0)["text"]
    assert "转写中" in back_ui.render_back_state("transcribing", 0.0)["text"]
    assert "打分中" in back_ui.render_back_state("scoring", 0.0)["text"]


# ------------------------- server 阶段链路 ---------------------------- #
class _StageFakeEvoice:
    """可控 loaded 与首个 delta 回调的 evoice 替身。"""

    def __init__(self, loaded=True, call_first_delta=True):
        self.loaded = loaded
        self.call_first_delta = call_first_delta
        self.probe_calls = 0
        self.transcribe_calls = 0

    def model_loaded(self):
        self.probe_calls += 1
        return self.loaded

    def transcribe(self, wav_bytes, on_first_delta=None):
        self.transcribe_calls += 1
        if self.call_first_delta and callable(on_first_delta):
            on_first_delta()
        return "整体规划"


def _stage_app(evoice_client):
    def fake_llm(messages):
        return _llm_json()

    def rec(max_seconds, should_stop=None, on_block=None):
        return WAV

    return TestClient(
        server.create_app(_cfg(), recorder=rec, evoice_client=evoice_client, llm_call=fake_llm)
    )


def test_server_stage_when_model_already_loaded():
    """模型已就绪：首次查询/提交即 transcribing，打分前推进到 scoring。"""
    ev = _StageFakeEvoice(loaded=True)
    client = _stage_app(ev)
    assert client.get("/record_stage", params={"request_id": "rid-ready"}).json()["stage"] == "transcribing"
    assert client.post("/record_start", json={"request_id": "rid-ready"}).status_code == 200
    resp = client.post(
        "/record_submit",
        json={"request_id": "rid-ready", "front_html": FRONT, "back_html": BACK},
    )
    assert resp.status_code == 200
    assert client.get("/record_stage", params={"request_id": "rid-ready"}).json()["stage"] == "scoring"
    assert ev.probe_calls >= 1


def test_server_stage_when_model_not_loaded_then_first_delta():
    """模型未就绪：starting_model → 首个 delta 校正为 transcribing → scoring。"""
    ev = _StageFakeEvoice(loaded=False, call_first_delta=True)
    client = _stage_app(ev)
    assert client.get("/record_stage", params={"request_id": "rid-cold"}).json()["stage"] == "starting_model"
    assert client.post("/record_start", json={"request_id": "rid-cold"}).status_code == 200
    resp = client.post(
        "/record_submit",
        json={"request_id": "rid-cold", "front_html": FRONT, "back_html": BACK},
    )
    assert resp.status_code == 200
    assert client.get("/record_stage", params={"request_id": "rid-cold"}).json()["stage"] == "scoring"


# ------------------------- controller 阶段链路 ------------------------ #
def test_task_store_set_stage_and_pending_default_compat():
    store = controller.TaskStore()
    store.set_pending("g", 0)
    assert store.get("g", 0) == {"status": "pending"}, "缺省 set_pending 保持旧契约"
    assert store.set_stage("g", 0, "transcribing") is True
    assert store.get("g", 0) == {"status": "pending", "stage": "transcribing"}
    assert store.set_stage("g", 0, "transcribing") is False, "同阶段不应重复触发更新"
    assert store.set_stage("g", 0, "starting_model") is True
    assert back_ui.resolve_display(store.get("g", 0))[0] == "starting_model"
    store.set_ready("g", 0, {"summary": "ok"})
    assert store.set_stage("g", 0, "scoring") is False, "非 pending 不得改阶段"


class _StageClient:
    def __init__(self, stages):
        self.stages = list(stages)
        self.record_stage_calls = []

    def start_recording(self, request_id, max_seconds=None):
        return {"ok": True, "discarded": False}

    def submit_recording(self, request_id, front_html, back_html):
        return {"summary": "ok", "results": []}

    def discard_recording(self, request_id):
        return {"ok": True, "discarded": True}

    def record_stage(self, request_id):
        self.record_stage_calls.append(request_id)
        stage = self.stages[min(len(self.record_stage_calls) - 1, len(self.stages) - 1)]
        return {"stage": stage}


def test_submit_probes_initial_stage():
    """提交瞬间应探测到真实初始阶段（模型已就绪 → transcribing）。"""
    client = _StageClient(["transcribing"])
    updates = []
    store = controller.TaskStore()
    tm = controller.TaskManager(
        client,
        store=store,
        on_update=lambda g, o, status, payload: updates.append((status, payload)),
        run_async=False,
        id_factory=lambda: "rid-poll",
    )
    assert tm.start_recording("g", 0) is True
    assert tm.submit_recording("g", 0, FRONT, BACK) is True
    assert client.record_stage_calls == ["rid-poll"], "提交时应实时探测一次真实阶段"
    assert ("ready", {"summary": "ok", "results": []}) in updates


def test_task_manager_poll_stage_updates_and_callbacks():
    """后台轮询在阶段变化时更新缓存并回调 on_update('stage')。"""
    client = _StageClient(["starting_model", "transcribing", "scoring"])
    updates = []
    store = controller.TaskStore()
    tm = controller.TaskManager(
        client,
        store=store,
        on_update=lambda g, o, status, payload: updates.append((status, payload)),
        run_async=True,
        id_factory=lambda: "rid-bg",
    )
    assert tm.start_recording("g", 0) is True
    assert tm.submit_recording("g", 0, FRONT, BACK) is True
    # 等待后台轮询把 transcribing 推入缓存（典型 <=0.4s）
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        entry = store.get("g", 0) or {}
        if entry.get("stage") in ("transcribing", "scoring") or entry.get("status") == "ready":
            break
        time.sleep(0.05)
    stage_updates = [p["stage"] for s, p in updates if s == "stage"]
    assert "transcribing" in stage_updates or store.get("g", 0).get("status") == "ready"
    # 清理：丢弃以停止后台轮询线程
    tm.discard("g", 0)
    tm.store.clear()


def test_on_show_answer_uses_real_stage_for_first_display():
    """翻面首屏按实时探测的 stage 渲染，而不是写死 starting_model。"""
    controller.reset_front_state()
    controller.set_task_manager(None)
    client = _StageClient(["transcribing"])
    release = threading.Event()

    class _BlockingClient(_StageClient):
        def submit_recording(self, request_id, front_html, back_html):
            release.wait(2.0)  # 保持 pending，便于观察翻面首屏
            return {"summary": "ok", "results": []}

    tm = controller.TaskManager(
        _BlockingClient(["transcribing"]), run_async=True, id_factory=lambda: "rid-first"
    )
    controller.set_task_manager(tm)
    assert tm.start_recording("guid-first", 0) is True
    assert tm.submit_recording("guid-first", 0, FRONT, BACK) is True

    rendered = []

    class _FakeWeb:
        def eval(self, js):
            rendered.append(js)

    class _Taskman:
        @staticmethod
        def run_on_main(fn):
            fn()

    class _FakeMW:
        reviewer = type("R", (), {"web": _FakeWeb()})()
        taskman = _Taskman()

    import sys
    import types

    aqt = types.ModuleType("aqt")
    aqt.mw = _FakeMW()
    saved = sys.modules.get("aqt")
    sys.modules["aqt"] = aqt
    try:
        note = type("N", (), {"guid": "guid-first", "__getitem__": lambda self, k: ""})()
        card = type("C", (), {"ord": 0, "note": lambda self: note})()
        controller.on_show_answer(card)
    finally:
        if saved is None:
            sys.modules.pop("aqt", None)
        else:
            sys.modules["aqt"] = saved
        release.set()
        controller.set_task_manager(None)

    assert rendered, "翻面应注入反面盒子"
    assert any('data-state=\\"transcribing\\"' in js or 'data-state="transcribing"' in js
               for js in rendered), "模型已就绪时首屏应为 transcribing（转写中）"
