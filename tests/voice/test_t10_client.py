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
        * stop_recording(request_id) -> dict：POST /record_stop，body {"request_id": ...}，返回 200 JSON；
        * 非 200：解析 JSON body 的 code 字段（缺失则按状态码映射 401→AUTH_FAILED、503→SERVICE_UNAVAILABLE、
          502→TRANSCRIBE_FAILED、其它→ERROR），抛 ServiceError(code=..., message=body 的 error 或 HTTP 文本)；
        * 连接失败 / 超时（requests.RequestException）→ ServiceError(code="SERVICE_UNAVAILABLE")；不得抛出裸 requests 异常。
  controller.py：
    - class TaskStore：以 (guid, ord) 为键缓存状态；条目结构：
        pending → {"status": "pending"}
        ready   → {"status": "ready", "result": <判分 JSON dict>}
        failed  → {"status": "failed", "code": str, "message": str}
      方法：get(guid, ord_) -> dict | None；set_pending(guid, ord_)；set_ready(guid, ord_, result)；
           set_failed(guid, ord_, code, message)；is_active(guid, ord_) -> bool（pending/ready 为 True，failed/无 为 False）；clear()。
    - class TaskManager(client, store=None, on_update=None, on_auth_failed=None, run_async=True, max_seconds=60, id_factory=None)：
        * submit(guid, ord_, front_html, back_html, max_seconds=None) -> bool：
            若 store.is_active(guid, ord_) 为 True → 直接返回 False（缓存命中，不重复请求）；
            否则 set_pending 并启动判分：run_async=True 时用后台线程，False 时同步执行；返回 True；
            每次提交生成一个 request_id（id_factory，默认 uuid4 hex）并随请求传给服务。
        * 内部执行：client.record_and_evaluate(front_html, back_html, ms, request_id=rid)；
            成功 → store.set_ready；回调 on_update(guid, ord_, "ready", result)；
            ServiceError(code="AUTH_FAILED") → store.set_failed(guid, ord_, "AUTH_FAILED", msg)；
                调 on_auth_failed(err) 一次（只提示一次、不重试）；on_update(guid, ord_, "failed", 条目)；
            其它 ServiceError / 异常 → store.set_failed(code, message)；on_update(guid, ord_, "failed", 条目)；
            任务结束后清除该卡的 request_id 登记。
        * stop(guid, ord_) -> bool：无进行中 request_id → 返回 False；
            有 → client.stop_recording(request_id)，成功返回 True；调用异常吞掉并返回 False。
        * 失败后再次 submit 同一 (guid, ord_) 应允许重试（因为 failed 不算 active）。
      缓存键必须区分同 guid 不同 ord 的卡片。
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
                if self.path not in ("/evaluate", "/record_and_evaluate"):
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
    store.clear()
    assert store.get("g1", 0) is None


# ------------------------------ TaskManager ------------------------------ #
class FakeClient:
    def __init__(self, result=None, exc=None, delay=0.0):
        self.result = result or RESULT
        self.exc = exc
        self.delay = delay
        self.calls = []
        self.request_ids = []
        self.stop_calls = []

    def record_and_evaluate(self, front_html, back_html, max_seconds=None, request_id=None):
        self.calls.append((front_html, back_html, max_seconds))
        self.request_ids.append(request_id)
        if self.delay:
            time.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.result

    def stop_recording(self, request_id):
        self.stop_calls.append(request_id)
        return {"ok": True, "stopped": True}


def test_task_manager_sync_success_updates_store_and_callback():
    store = controller.TaskStore()
    updates = []
    fake = FakeClient()
    tm = controller.TaskManager(
        fake, store=store, on_update=lambda g, o, st, payload: updates.append((g, o, st)),
        run_async=False,
    )
    assert tm.submit("g1", 0, FRONT, BACK, max_seconds=9) is True
    assert store.get("g1", 0)["status"] == "ready"
    assert store.get("g1", 0)["result"] == RESULT
    assert updates == [("g1", 0, "ready")]
    assert fake.calls == [(FRONT, BACK, 9)]


def test_task_manager_duplicate_submit_hits_cache():
    store = controller.TaskStore()
    fake = FakeClient()
    tm = controller.TaskManager(fake, store=store, run_async=False)
    assert tm.submit("g1", 0, FRONT, BACK) is True
    assert tm.submit("g1", 0, FRONT, BACK) is False, "已就绪的卡不应重复判分"
    assert len(fake.calls) == 1


def test_task_manager_dedupes_pending():
    store = controller.TaskStore()
    store.set_pending("g2", 0)
    fake = FakeClient()
    tm = controller.TaskManager(fake, store=store, run_async=False)
    assert tm.submit("g2", 0, FRONT, BACK) is False
    assert fake.calls == []


def test_task_manager_auth_failed_callback_once_no_retry():
    store = controller.TaskStore()
    auth_events = []
    fake = FakeClient(exc=ServiceError("口令失效", code="AUTH_FAILED"))
    tm = controller.TaskManager(
        fake, store=store,
        on_update=lambda *a: None,
        on_auth_failed=lambda err: auth_events.append(err),
        run_async=False,
    )
    assert tm.submit("g3", 0, FRONT, BACK) is True
    entry = store.get("g3", 0)
    assert entry["status"] == "failed"
    assert entry["code"] == "AUTH_FAILED"
    assert len(auth_events) == 1, "AUTH_FAILED 应触发提示回调一次"
    assert len(fake.calls) == 1, "AUTH_FAILED 不得重试"
    # 失败后允许用户重试
    fake.exc = None
    assert tm.submit("g3", 0, FRONT, BACK) is True
    assert store.get("g3", 0)["status"] == "ready"


def test_task_manager_service_unavailable_no_auth_callback():
    store = controller.TaskStore()
    auth_events = []
    fake = FakeClient(exc=ServiceError("连不上", code="SERVICE_UNAVAILABLE"))
    tm = controller.TaskManager(
        fake, store=store,
        on_auth_failed=lambda err: auth_events.append(err),
        run_async=False,
    )
    assert tm.submit("g4", 0, FRONT, BACK) is True
    entry = store.get("g4", 0)
    assert entry["status"] == "failed"
    assert entry["code"] == "SERVICE_UNAVAILABLE"
    assert auth_events == []


def test_task_manager_async_thread_completes():
    store = controller.TaskStore()
    done = threading.Event()
    fake = FakeClient(delay=0.15)
    tm = controller.TaskManager(
        fake, store=store,
        on_update=lambda g, o, st, payload: done.set() if st == "ready" else None,
        run_async=True,
    )
    assert tm.submit("g5", 0, FRONT, BACK) is True
    assert store.get("g5", 0)["status"] == "pending", "异步提交后应立即可见 pending 状态"
    assert done.wait(3.0), "后台线程应在超时前完成判分"
    assert store.get("g5", 0)["status"] == "ready"


def test_task_manager_passes_request_id_and_stop_forwards_it():
    store = controller.TaskStore()
    done = threading.Event()
    fake = FakeClient(delay=0.2)
    tm = controller.TaskManager(
        fake,
        store=store,
        on_update=lambda g, o, st, payload: done.set() if st == "ready" else None,
        run_async=True,
        id_factory=lambda: "rid-abc",
    )
    assert tm.submit("g9", 0, FRONT, BACK) is True
    assert tm.stop("g9", 0) is True, "进行中的任务应能发送停止录音请求"
    assert fake.stop_calls == ["rid-abc"]
    assert done.wait(3.0)
    assert fake.request_ids == ["rid-abc"], "提交时的 request_id 应随判分请求发送"
    assert tm.stop("g9", 0) is False, "任务结束后 request_id 登记应已清除"


def test_task_manager_stop_without_active_task_returns_false():
    fake = FakeClient()
    tm = controller.TaskManager(fake, run_async=False)
    assert tm.stop("nope", 0) is False
    assert fake.stop_calls == []


def test_task_manager_stop_after_completion_returns_false():
    fake = FakeClient()
    tm = controller.TaskManager(fake, run_async=False)
    assert tm.submit("g1", 0, FRONT, BACK) is True
    assert tm.stop("g1", 0) is False
    assert fake.stop_calls == []


def test_task_manager_stop_swallows_client_error():
    class BoomStopClient(FakeClient):
        def stop_recording(self, request_id):
            raise ServiceError("判分服务不可用", code="SERVICE_UNAVAILABLE")

    fake = BoomStopClient(delay=0.1)
    tm = controller.TaskManager(fake, run_async=True)
    assert tm.submit("g8", 0, FRONT, BACK) is True
    assert tm.stop("g8", 0) is False, "停止录音调用失败不应抛出异常"


def test_client_module_uses_trust_env_false():
    src = open(client_mod.__file__, encoding="utf-8").read()
    assert "trust_env" in src, "客户端必须绕过系统代理（trust_env=False）访问本机服务"
