"""T10 用例：服务客户端与后台异步调用（F7）。

被测模块：anki_addon/client.py、anki_addon/controller.py（TaskManager / TaskStore 及缓存）
契约：
  client.py：
    - class ServiceError(Exception)：__init__(self, message="", code="ERROR")，属性 .code / .message；
      错误码常量：AUTH_FAILED、SERVICE_UNAVAILABLE、ANSWER_COUNT_MISMATCH、RECORD_FAILED、TRANSCRIBE_FAILED、ERROR
    - class VoiceServiceClient(base_url: str, timeout: float = 120.0)：
        * 内部 requests.Session 且 trust_env=False（绕过环境代理直连 127.0.0.1）；
        * health() -> dict：GET {base_url}/health；
        * evaluate(front_html, back_html, transcript) -> dict：POST /evaluate，返回 200 JSON；
        * record_and_evaluate(front_html, back_html, max_seconds=None, request_id=None) -> dict：
          POST /record_and_evaluate，返回 200 JSON；request_id 非空时写入请求体；
        * start_recording(request_id, max_seconds=None) -> dict：POST /record_start，body {"request_id", "max_seconds"?}；
          响应在录音结束时返回（服务端已暂存 WAV，不转写不判分）；
        * stop_recording(request_id) -> dict：POST /record_stop，body {"request_id": ...}，返回 200 JSON；
        * submit_recording(request_id, front_html, back_html) -> dict：POST /record_submit，返回判分 JSON；
        * discard_recording(request_id) -> dict：POST /record_discard，body {"request_id": ...}；
        * 非 200：解析 JSON body 的 code 字段（缺失则按状态码映射 401→AUTH_FAILED、503→SERVICE_UNAVAILABLE、
          502→TRANSCRIBE_FAILED、其它→ERROR），抛 ServiceError(code=..., message=body 的 error 或 HTTP 文本)；
        * 连接失败 / 超时（requests.RequestException）→ ServiceError(code="SERVICE_UNAVAILABLE")；不得抛出裸 requests 异常。
  controller.py：
    - class TaskStore：以 (guid, ord) 为键缓存状态；条目结构：
        pending → {"status": "pending"}
        ready   → {"status": "ready", "result": <判分 JSON dict>}
        failed  → {"status": "failed", "code": str, "message": str}
      方法：get(guid, ord_) -> dict | None；set_pending(guid, ord_)；set_ready(guid, ord_, result)；
           set_failed(guid, ord_, code, message)；is_active(guid, ord_) -> bool（pending/ready 为 True，failed/无 为 False）；
           remove(guid, ord_) -> bool；clear()。
    - class TaskManager(client, store=None, on_update=None, on_auth_failed=None, run_async=True, max_seconds=300, id_factory=None)：
        * start_recording(guid, ord_, max_seconds=None) -> True：
            生成 request_id（id_factory，默认 uuid4 hex）并记为该卡当前请求；清掉该卡旧缓存；
            异步调用 client.start_recording(rid, ms)：返回后回调 on_update(guid, ord_, "recorded", {"request_id": rid})；
            失败（ServiceError/异常）记 failed 并回调 on_update(guid, ord_, "failed", 条目)；
        * stop(guid, ord_) -> bool：无当前 request_id → False；有 → client.stop_recording(rid)，
            成功返回 True；调用异常吞掉返回 False；
        * submit_recording(guid, ord_, front_html, back_html) -> bool：
            无当前 request_id 或 store.is_active() 为 True → 返回 False（不重复提交）；
            否则 set_pending 并异步调用 client.submit_recording(rid, front_html, back_html)：
            成功 → set_ready + on_update(guid, ord_, "ready", result)；
            ServiceError(AUTH_FAILED) → set_failed + on_auth_failed(err) 恰好一次 + on_update failed；
            其它 ServiceError / 异常 → set_failed + on_update failed；
            结束后清除该卡的 request_id 登记；
        * discard(guid, ord_) -> bool：
            作废本轮录音/结果：任务代号递增（在途旧任务回调失效）+ 清 request_id + 删缓存 +
            调用 client.discard_recording(rid)（run_async=True 时在后台线程发出）；返回是否有东西被作废。
      缓存键必须区分同 guid 不同 ord 的卡片；旧任务晚到的结果不得覆盖新结果。
"""
from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from anki_addon import client as client_mod
from anki_addon import controller
from anki_addon.client import ServiceError, VoiceServiceClient

FRONT = '<p>A<span class="blank"></span></p>'
BACK = '<p>A<span class="ans">整体规划</span></p>'
RESULT = {
    "transcript": "整体规划",
    "results": [{"blank": 1, "expected": "整体规划", "verdict": "correct", "reason": "ok"}],
    "summary": "答对 1/1 空",
    "suggested_button": "easy",
    "degraded": False,
}


class MockService:
    """可编排响应的本地 HTTP mock 判分服务。"""

    def __init__(self):
        self.mode = "ok"          # ok / auth / unavailable_error / bad_request / slow
        self.calls = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, status, obj):
                payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                if self.path == "/health":
                    self._json(200, {"status": "ok", "evoice": "ok", "llm": "ok"})
                else:
                    self._json(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    body = {}
                outer.calls.append((self.path, body))
                mode = outer.mode
                if self.path == "/record_stop":
                    self._json(200, {"ok": True, "stopped": True})
                    return
                if self.path == "/record_start":
                    self._json(200, {"ok": True, "discarded": False})
                    return
                if self.path == "/record_discard":
                    self._json(200, {"ok": True, "discarded": True})
                    return
                if self.path not in ("/evaluate", "/record_and_evaluate", "/record_submit"):
                    self._json(404, {"error": "not found"})
                    return
                if mode == "slow":
                    time.sleep(2.0)
                    self._json(200, RESULT)
                elif mode == "auth":
                    self._json(401, {"error": "evoice 口令失效", "code": "AUTH_FAILED"})
                elif mode == "unavailable_error":
                    self._json(503, {"error": "evoice 不可达", "code": "SERVICE_UNAVAILABLE"})
                elif mode == "bad_request":
                    self._json(400, {"error": "数量不一致", "code": "ANSWER_COUNT_MISMATCH"})
                else:
                    self._json(200, RESULT)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def mock_service():
    srv = MockService()
    yield srv
    srv.close()


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ------------------------------- client ---------------------------------- #
def test_health_ok(mock_service):
    c = VoiceServiceClient(mock_service.url, timeout=5.0)
    body = c.health()
    assert body["status"] == "ok"
    assert body["evoice"] == "ok"


def test_record_and_evaluate_success_and_payload(mock_service):
    c = VoiceServiceClient(mock_service.url, timeout=5.0)
    res = c.record_and_evaluate(FRONT, BACK, max_seconds=12)
    assert res == RESULT
    path, body = mock_service.calls[-1]
    assert path == "/record_and_evaluate"
    assert body["front_html"] == FRONT
    assert body["back_html"] == BACK
    assert body["max_seconds"] == 12
    assert "request_id" not in body, "未传 request_id 时不应带该字段"


def test_record_and_evaluate_passes_request_id(mock_service):
    c = VoiceServiceClient(mock_service.url, timeout=5.0)
    c.record_and_evaluate(FRONT, BACK, max_seconds=5, request_id="rid-9")
    path, body = mock_service.calls[-1]
    assert path == "/record_and_evaluate"
    assert body["request_id"] == "rid-9"


def test_stop_recording_posts_record_stop(mock_service):
    c = VoiceServiceClient(mock_service.url, timeout=5.0)
    res = c.stop_recording("rid-9")
    assert res.get("ok") is True
    path, body = mock_service.calls[-1]
    assert path == "/record_stop"
    assert body == {"request_id": "rid-9"}


def test_start_recording_posts_record_start(mock_service):
    c = VoiceServiceClient(mock_service.url, timeout=5.0)
    res = c.start_recording("rid-9", max_seconds=12)
    assert res == {"ok": True, "discarded": False}
    path, body = mock_service.calls[-1]
    assert path == "/record_start"
    assert body == {"request_id": "rid-9", "max_seconds": 12}

    c.start_recording("rid-10")
    path2, body2 = mock_service.calls[-1]
    assert path2 == "/record_start"
    assert body2 == {"request_id": "rid-10"}, "未传 max_seconds 时不应带该字段"


def test_submit_recording_posts_payload(mock_service):
    c = VoiceServiceClient(mock_service.url, timeout=5.0)
    res = c.submit_recording("rid-9", FRONT, BACK)
    assert res == RESULT
    path, body = mock_service.calls[-1]
    assert path == "/record_submit"
    assert body == {"request_id": "rid-9", "front_html": FRONT, "back_html": BACK}


def test_discard_recording_posts_payload(mock_service):
    c = VoiceServiceClient(mock_service.url, timeout=5.0)
    res = c.discard_recording("rid-9")
    assert res == {"ok": True, "discarded": True}
    path, body = mock_service.calls[-1]
    assert path == "/record_discard"
    assert body == {"request_id": "rid-9"}


def test_stop_recording_connection_refused_raises_service_unavailable():
    c = VoiceServiceClient(f"http://127.0.0.1:{_closed_port()}", timeout=2.0)
    with pytest.raises(ServiceError) as ei:
        c.stop_recording("rid-9")
    assert ei.value.code == "SERVICE_UNAVAILABLE"


def test_evaluate_success(mock_service):
    c = VoiceServiceClient(mock_service.url, timeout=5.0)
    assert c.evaluate(FRONT, BACK, "整体规划") == RESULT
    path, body = mock_service.calls[-1]
    assert path == "/evaluate"
    assert body["transcript"] == "整体规划"


def test_401_raises_auth_failed(mock_service):
    mock_service.mode = "auth"
    c = VoiceServiceClient(mock_service.url, timeout=5.0)
    with pytest.raises(ServiceError) as ei:
        c.record_and_evaluate(FRONT, BACK)
    assert ei.value.code == "AUTH_FAILED"
    assert ei.value.message


def test_400_raises_code_from_body(mock_service):
    mock_service.mode = "bad_request"
    c = VoiceServiceClient(mock_service.url, timeout=5.0)
    with pytest.raises(ServiceError) as ei:
        c.evaluate(FRONT, BACK, "x")
    assert ei.value.code == "ANSWER_COUNT_MISMATCH"


def test_connection_refused_raises_service_unavailable():
    c = VoiceServiceClient(f"http://127.0.0.1:{_closed_port()}", timeout=2.0)
    with pytest.raises(ServiceError) as ei:
        c.record_and_evaluate(FRONT, BACK)
    assert ei.value.code == "SERVICE_UNAVAILABLE"


def test_timeout_raises_service_unavailable(mock_service):
    mock_service.mode = "slow"
    c = VoiceServiceClient(mock_service.url, timeout=0.4)
    with pytest.raises(ServiceError) as ei:
        c.record_and_evaluate(FRONT, BACK)
    assert ei.value.code == "SERVICE_UNAVAILABLE"


# ------------------------------ TaskStore -------------------------------- #
def test_task_store_states_and_keys():
    store = controller.TaskStore()
    assert store.get("g1", 0) is None
    assert store.is_active("g1", 0) is False
    store.set_pending("g1", 0)
    assert store.get("g1", 0) == {"status": "pending"}
    assert store.is_active("g1", 0) is True
    store.set_ready("g1", 0, RESULT)
    entry = store.get("g1", 0)
    assert entry["status"] == "ready" and entry["result"] == RESULT
    assert store.is_active("g1", 0) is True
    assert store.get("g1", 1) is None, "同 guid 不同 ord 应为不同缓存键"
    store.set_failed("g1", 1, "SERVICE_UNAVAILABLE", "连不上")
    e2 = store.get("g1", 1)
    assert e2 == {"status": "failed", "code": "SERVICE_UNAVAILABLE", "message": "连不上"}
    assert store.is_active("g1", 1) is False
    assert store.remove("g1", 0) is True
    assert store.get("g1", 0) is None
    assert store.remove("g1", 0) is False
    store.clear()
    assert store.get("g1", 1) is None


# ------------------------------ TaskManager ------------------------------ #
class FakeClient:
    def __init__(self, result=None, start_exc=None, submit_exc=None, delay=0.0):
        self.result = result or RESULT
        self.start_exc = start_exc
        self.submit_exc = submit_exc
        self.delay = delay
        self.start_calls = []
        self.submit_calls = []
        self.stop_calls = []
        self.discard_calls = []

    def start_recording(self, request_id, max_seconds=None):
        self.start_calls.append((request_id, max_seconds))
        if self.delay:
            time.sleep(self.delay)
        if self.start_exc is not None:
            raise self.start_exc
        return {"ok": True, "discarded": False}

    def stop_recording(self, request_id):
        self.stop_calls.append(request_id)
        return {"ok": True, "stopped": True}

    def submit_recording(self, request_id, front_html, back_html):
        self.submit_calls.append((request_id, front_html, back_html))
        if self.delay:
            time.sleep(self.delay)
        if self.submit_exc is not None:
            raise self.submit_exc
        return self.result

    def discard_recording(self, request_id):
        self.discard_calls.append(request_id)
        return {"ok": True, "discarded": True}


def test_task_manager_start_recording_records_and_callbacks():
    store = controller.TaskStore()
    updates = []
    fake = FakeClient()
    tm = controller.TaskManager(
        fake,
        store=store,
        on_update=lambda g, o, st, payload: updates.append((g, o, st)),
        run_async=False,
        id_factory=lambda: "rid-1",
    )
    assert tm.start_recording("g1", 0, max_seconds=9) is True
    assert fake.start_calls == [("rid-1", 9)]
    assert updates == [("g1", 0, "recorded")]
    assert store.get("g1", 0) is None, "录音阶段不应写入判分缓存"


def test_task_manager_start_recording_clears_old_cache():
    store = controller.TaskStore()
    store.set_failed("g1", 0, "SERVICE_UNAVAILABLE", "上次失败")
    tm = controller.TaskManager(FakeClient(), store=store, run_async=False)
    assert tm.start_recording("g1", 0) is True
    assert store.get("g1", 0) is None, "新一轮录音应清掉该卡旧缓存"


def test_task_manager_start_recording_failure_marks_failed():
    store = controller.TaskStore()
    updates = []
    fake = FakeClient(start_exc=ServiceError("录音设备打不开", code="RECORD_FAILED"))
    tm = controller.TaskManager(
        fake,
        store=store,
        on_update=lambda g, o, st, payload: updates.append((g, o, st)),
        run_async=False,
    )
    assert tm.start_recording("g2", 0) is True
    entry = store.get("g2", 0)
    assert entry["status"] == "failed" and entry["code"] == "RECORD_FAILED"
    assert updates == [("g2", 0, "failed")]


def test_task_manager_start_recording_auth_failed_fires_once():
    auth_events = []
    fake = FakeClient(start_exc=ServiceError("口令失效", code="AUTH_FAILED"))
    tm = controller.TaskManager(
        fake,
        on_auth_failed=lambda err: auth_events.append(err),
        run_async=False,
    )
    assert tm.start_recording("g3", 0) is True
    assert len(auth_events) == 1


def test_task_manager_stop_forwards_request_id():
    fake = FakeClient()
    tm = controller.TaskManager(fake, run_async=False, id_factory=lambda: "rid-abc")
    assert tm.stop("g9", 0) is False, "尚未开始录音时 stop 返回 False"
    assert tm.start_recording("g9", 0) is True
    assert tm.stop("g9", 0) is True
    assert fake.stop_calls == ["rid-abc"]


def test_task_manager_stop_swallows_client_error():
    class BoomStopClient(FakeClient):
        def stop_recording(self, request_id):
            raise ServiceError("判分服务不可用", code="SERVICE_UNAVAILABLE")

    tm = controller.TaskManager(BoomStopClient(), run_async=False)
    assert tm.start_recording("g8", 0) is True
    assert tm.stop("g8", 0) is False, "停止录音调用失败不应抛出异常"


def test_task_manager_submit_recording_updates_store_and_callback():
    store = controller.TaskStore()
    updates = []
    fake = FakeClient()
    tm = controller.TaskManager(
        fake,
        store=store,
        on_update=lambda g, o, st, payload: updates.append((g, o, st)),
        run_async=False,
        id_factory=lambda: "rid-7",
    )
    assert tm.submit_recording("g1", 0, FRONT, BACK) is False, "未开始录音不应能提交"
    assert tm.start_recording("g1", 0) is True
    assert tm.submit_recording("g1", 0, FRONT, BACK) is True
    assert fake.submit_calls == [("rid-7", FRONT, BACK)]
    entry = store.get("g1", 0)
    assert entry["status"] == "ready" and entry["result"] == RESULT
    assert updates == [("g1", 0, "recorded"), ("g1", 0, "ready")]
    # 提交完成后 request_id 登记已清除：再次提交返回 False
    assert tm.stop("g1", 0) is False
    assert tm.submit_recording("g1", 0, FRONT, BACK) is False
    assert len(fake.submit_calls) == 1


def test_task_manager_submit_recording_rejects_active_cache():
    store = controller.TaskStore()
    store.set_ready("g1", 0, RESULT)
    fake = FakeClient()
    tm = controller.TaskManager(fake, store=store, run_async=False)
    tm.start_recording("g1", 0)  # 会清缓存
    store.set_ready("g1", 0, RESULT)  # 模拟已有结果
    assert tm.submit_recording("g1", 0, FRONT, BACK) is False, "缓存已活跃不应重复提交"
    assert fake.submit_calls == []


def test_task_manager_submit_recording_auth_failed_callback_once():
    store = controller.TaskStore()
    auth_events = []
    fake = FakeClient(submit_exc=ServiceError("口令失效", code="AUTH_FAILED"))
    tm = controller.TaskManager(
        fake,
        store=store,
        on_auth_failed=lambda err: auth_events.append(err),
        run_async=False,
    )
    assert tm.start_recording("g3", 0) is True
    assert tm.submit_recording("g3", 0, FRONT, BACK) is True
    entry = store.get("g3", 0)
    assert entry["status"] == "failed" and entry["code"] == "AUTH_FAILED"
    assert len(auth_events) == 1
    assert len(fake.submit_calls) == 1, "AUTH_FAILED 不得重试"


def test_task_manager_submit_recording_service_unavailable_no_auth_callback():
    store = controller.TaskStore()
    auth_events = []
    fake = FakeClient(submit_exc=ServiceError("连不上", code="SERVICE_UNAVAILABLE"))
    tm = controller.TaskManager(
        fake,
        store=store,
        on_auth_failed=lambda err: auth_events.append(err),
        run_async=False,
    )
    assert tm.start_recording("g4", 0) is True
    assert tm.submit_recording("g4", 0, FRONT, BACK) is True
    entry = store.get("g4", 0)
    assert entry["status"] == "failed" and entry["code"] == "SERVICE_UNAVAILABLE"
    assert auth_events == []


def test_task_manager_async_start_then_submit_completes_in_threads():
    store = controller.TaskStore()
    recorded = threading.Event()
    ready = threading.Event()
    fake = FakeClient(delay=0.05)
    tm = controller.TaskManager(
        fake,
        store=store,
        on_update=lambda g, o, st, payload: (recorded if st == "recorded" else ready).set()
        if st in ("recorded", "ready")
        else None,
        run_async=True,
    )
    assert tm.start_recording("g5", 0) is True
    assert recorded.wait(3.0), "异步录音结束应回调 recorded"
    assert store.get("g5", 0) is None, "录音未确认提交前不应有判分缓存"
    assert tm.submit_recording("g5", 0, FRONT, BACK) is True
    assert store.get("g5", 0)["status"] == "pending", "提交后应立即可见 pending"
    assert ready.wait(3.0), "确认提交后应回调 ready"
    assert store.get("g5", 0)["status"] == "ready"


def test_task_manager_discard_clears_cache_and_notifies_client():
    store = controller.TaskStore()
    fake = FakeClient()
    tm = controller.TaskManager(fake, store=store, run_async=False, id_factory=lambda: "rid-d")
    assert tm.start_recording("g6", 0) is True
    assert tm.submit_recording("g6", 0, FRONT, BACK) is True
    assert store.get("g6", 0)["status"] == "ready"
    # 提交完成后 rid 已清除，discard 仍应能清掉已缓存结果
    assert tm.discard("g6", 0) is True
    assert store.get("g6", 0) is None
    assert tm.discard("g6", 0) is False


def test_task_manager_discard_during_recording_notifies_and_drops_late_callback():
    store = controller.TaskStore()
    updates = []
    started = threading.Event()
    release = threading.Event()

    class BlockingStartClient(FakeClient):
        def start_recording(self, request_id, max_seconds=None):
            self.start_calls.append((request_id, max_seconds))
            started.set()
            release.wait(3.0)
            return {"ok": True, "discarded": False}

    fake = BlockingStartClient()
    tm = controller.TaskManager(
        fake,
        store=store,
        on_update=lambda g, o, st, payload: updates.append((g, o, st)),
        run_async=True,
        id_factory=lambda: "rid-live",
    )
    assert tm.start_recording("g7", 0) is True
    assert started.wait(3.0)
    assert tm.discard("g7", 0) is True
    assert fake.discard_calls == ["rid-live"], "丢弃应通知服务丢弃该次录音"
    release.set()
    time.sleep(0.2)
    assert updates == [], "已作废的录音晚到回调不应触发（不应进入待确认）"
    assert store.get("g7", 0) is None


def test_task_manager_old_submit_result_cannot_overwrite_new_round():
    """重新开始一轮后，上一轮晚到的判分结果不得覆盖新结果。"""
    store = controller.TaskStore()
    updates = []
    old_entered = threading.Event()
    release_old = threading.Event()
    counter = {"n": 0}
    ids = iter(["rid-old", "rid-new"])

    class MixedClient(FakeClient):
        def submit_recording(self, request_id, front_html, back_html):
            self.submit_calls.append((request_id, front_html, back_html))
            counter["n"] += 1
            idx = counter["n"]
            if idx == 1:
                old_entered.set()
                release_old.wait(3.0)
            return {"stamp": idx}

    fake = MixedClient()
    tm = controller.TaskManager(
        fake,
        store=store,
        on_update=lambda g, o, st, payload: updates.append((g, o, st, payload.get("stamp"))),
        run_async=True,
        id_factory=lambda: next(ids),
    )
    assert tm.start_recording("g10", 0) is True
    time.sleep(0.05)
    assert tm.submit_recording("g10", 0, FRONT, BACK) is True
    assert old_entered.wait(3.0)
    # 忽略并开启新一轮
    assert tm.discard("g10", 0) is True
    assert tm.start_recording("g10", 0) is True
    time.sleep(0.05)
    assert tm.submit_recording("g10", 0, FRONT, BACK) is True
    deadline = time.time() + 3.0
    while time.time() < deadline and store.get("g10", 0) is None:
        time.sleep(0.02)
    assert store.get("g10", 0)["result"] == {"stamp": 2}
    release_old.set()
    time.sleep(0.2)
    assert store.get("g10", 0)["result"] == {"stamp": 2}, "旧任务晚到不得覆盖新结果"
    ready_updates = [u for u in updates if u[2] == "ready"]
    assert ready_updates and all(stamp == 2 for *_, stamp in ready_updates), f"旧回调不应出现: {updates}"


def test_client_module_uses_trust_env_false():
    src = open(client_mod.__file__, encoding="utf-8").read()
    assert "trust_env" in src, "客户端必须绕过系统代理（trust_env=False）访问本机服务"
