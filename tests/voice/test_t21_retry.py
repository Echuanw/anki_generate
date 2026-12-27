"""T21 用例：网络调用重试机制（超时/网络不可达，指数退避 + 对称抖动）。

被测模块：voice_service/retry.py（公共重试工具）
集成点：
  - voice_service/evoice_client.py：EvoiceClient.transcribe 对 EvoiceUnavailableError 重试
  - voice_service/evaluator.py：call_llm 对 requests Timeout/ConnectionError 重试

契约（用户确认）：
  - max_retries = 2（最多 3 次尝试：首次 + 2 次重试）；
  - 退避间隔 base_delay = 5s、backoff_factor = 2 → 第 1 次重试前 ~5s、第 2 次 ~10s；
  - 对称 ±20% 抖动：delay = base * (1 + U(-0.2, 0.2))，即 ~[4,6]s、[8,12]s；
  - 仅对「超时 + 网络不可达」重试；401/403 鉴权失败、HTTP 5xx、业务/SSE 错误一律不重试；
  - evoice 口令鉴权失败仍绝不重试登录（防连错 3 次锁 IP）；
  - 单分片串行发送语义不变：重试发生在单个分片/单次 prompt 调用内部，不改变队列串行性。

可测试性约定：
  - retry.py 提供模块级默认 _default_sleep 与 _default_uniform，测试可 monkeypatch
    以捕获等待序列并固定抖动，避免真实等待 5/10 秒。
"""
from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from voice_service import evoice_client, evaluator, retry

WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64


# --------------------------------------------------------------------------- #
# 测试夹具：捕获 sleep / 固定抖动
# --------------------------------------------------------------------------- #
@pytest.fixture()
def sleep_log(monkeypatch):
    """捕获所有重试等待时长，不真实睡眠。"""
    calls = []
    monkeypatch.setattr(retry, "_default_sleep", lambda s: calls.append(s))
    return calls


@pytest.fixture()
def no_jitter(monkeypatch):
    """固定抖动因子为 0，使延迟恰为 5、10 秒便于精确断言。"""
    monkeypatch.setattr(retry, "_default_uniform", lambda a, b: 0.0)


# --------------------------------------------------------------------------- #
# retry.py 单元测试
# --------------------------------------------------------------------------- #
def test_default_retry_constants():
    assert retry.DEFAULT_MAX_RETRIES == 2
    assert retry.DEFAULT_BASE_DELAY == 5.0
    assert retry.DEFAULT_BACKOFF_FACTOR == 2.0
    assert retry.DEFAULT_JITTER_RATIO == 0.2


def test_compute_delay_exponential_no_jitter():
    assert retry.compute_delay(1, uniform=lambda a, b: 0.0) == pytest.approx(5.0)
    assert retry.compute_delay(2, uniform=lambda a, b: 0.0) == pytest.approx(10.0)
    assert retry.compute_delay(3, uniform=lambda a, b: 0.0) == pytest.approx(20.0)


def test_compute_delay_jitter_bounds():
    assert retry.compute_delay(1, uniform=lambda a, b: b) == pytest.approx(6.0)
    assert retry.compute_delay(1, uniform=lambda a, b: a) == pytest.approx(4.0)
    assert retry.compute_delay(2, uniform=lambda a, b: b) == pytest.approx(12.0)
    assert retry.compute_delay(2, uniform=lambda a, b: a) == pytest.approx(8.0)


def test_call_with_retry_first_success_no_sleep(sleep_log):
    calls = []

    def fn():
        calls.append(1)
        return "ok"

    assert retry.call_with_retry(fn, retry_exceptions=(ValueError,)) == "ok"
    assert len(calls) == 1
    assert sleep_log == []


def test_call_with_retry_succeeds_on_third_attempt(sleep_log, no_jitter):
    calls = []

    def fn():
        calls.append(1)
        if len(calls) < 3:
            raise ValueError("transient")
        return "ok"

    assert retry.call_with_retry(fn, retry_exceptions=(ValueError,)) == "ok"
    assert len(calls) == 3
    assert sleep_log == pytest.approx([5.0, 10.0])


def test_call_with_retry_exhausted_raises_last(sleep_log, no_jitter):
    calls = []

    def fn():
        calls.append(1)
        raise ValueError(f"fail-{len(calls)}")

    with pytest.raises(ValueError, match="fail-3"):
        retry.call_with_retry(fn, retry_exceptions=(ValueError,))
    assert len(calls) == 3
    assert sleep_log == pytest.approx([5.0, 10.0])


def test_call_with_retry_non_retryable_raises_immediately(sleep_log):
    calls = []

    def fn():
        calls.append(1)
        raise KeyError("do not retry")

    with pytest.raises(KeyError):
        retry.call_with_retry(fn, retry_exceptions=(ValueError,))
    assert len(calls) == 1
    assert sleep_log == []


def test_call_with_retry_jitter_within_bounds(sleep_log):
    """默认随机抖动下，两次等待须落在 [4,6] 与 [8,12]。"""
    def fn():
        raise ValueError("always")

    with pytest.raises(ValueError):
        retry.call_with_retry(fn, retry_exceptions=(ValueError,))
    assert len(sleep_log) == 2
    assert 4.0 <= sleep_log[0] <= 6.0
    assert 8.0 <= sleep_log[1] <= 12.0


# --------------------------------------------------------------------------- #
# Flaky evoice mock：前 N 次 /api/transcribe 直接断开连接（网络不可达）
# --------------------------------------------------------------------------- #
class FlakyEvoice:
    def __init__(self, fail_times=0, sse_error=None, password="pwd"):
        self.fail_times = fail_times
        self.sse_error = sse_error
        self.password = password
        self.login_calls = 0
        self.transcribe_calls = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body_raw = self.rfile.read(length)
                if self.path == "/api/login":
                    outer.login_calls += 1
                    try:
                        submitted = json.loads(body_raw.decode("utf-8")).get("password")
                    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
                        submitted = None
                    if submitted != outer.password:
                        payload = json.dumps({"error": "invalid password"}).encode("utf-8")
                        self.send_response(401)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    payload = json.dumps({"ok": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Set-Cookie", "evoice_session=valid; Path=/; HttpOnly")
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if self.path == "/api/transcribe":
                    outer.transcribe_calls += 1
                    if outer.transcribe_calls <= outer.fail_times:
                        self.connection.close()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if outer.sse_error:
                        self.wfile.write(
                            ("data: " + json.dumps({"error": outer.sse_error}) + "\n\n").encode("utf-8")
                        )
                    else:
                        self.wfile.write(b'data: {"delta": {"text": "\\u6574\\u4f53"}}\n\n')
                        self.wfile.write(b'data: {"done": true}\n\n')
                    self.wfile.flush()
                    return
                self.send_response(404)
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def test_evoice_transcribe_retries_unavailable_then_succeeds(sleep_log, no_jitter):
    srv = FlakyEvoice(fail_times=2)
    try:
        client = evoice_client.EvoiceClient(srv.url, "pwd", timeout=5.0)
        assert client.transcribe(WAV) == "整体"
        assert srv.login_calls == 1, "重试转写不得重复登录"
        assert srv.transcribe_calls == 3
        assert sleep_log == pytest.approx([5.0, 10.0])
    finally:
        srv.close()


def test_evoice_transcribe_exhausted_raises_unavailable(sleep_log, no_jitter):
    srv = FlakyEvoice(fail_times=10)
    try:
        client = evoice_client.EvoiceClient(srv.url, "pwd", timeout=5.0)
        with pytest.raises(evoice_client.EvoiceUnavailableError):
            client.transcribe(WAV)
        assert srv.login_calls == 1
        assert srv.transcribe_calls == 3
        assert sleep_log == pytest.approx([5.0, 10.0])
    finally:
        srv.close()


def test_evoice_sse_error_not_retried(sleep_log):
    srv = FlakyEvoice(sse_error="模型推理失败")
    try:
        client = evoice_client.EvoiceClient(srv.url, "pwd", timeout=5.0)
        with pytest.raises(evoice_client.EvoiceError) as ei:
            client.transcribe(WAV)
        assert not isinstance(ei.value, evoice_client.EvoiceUnavailableError)
        assert srv.transcribe_calls == 1
        assert sleep_log == []
    finally:
        srv.close()


def test_evoice_auth_failure_not_retried(sleep_log):
    srv = FlakyEvoice()
    try:
        client = evoice_client.EvoiceClient(srv.url, "wrong", timeout=5.0)
        with pytest.raises(evoice_client.EvoiceAuthError):
            client.transcribe(WAV)
        assert srv.login_calls == 1
        assert srv.transcribe_calls == 0
        assert sleep_log == []
    finally:
        srv.close()


# --------------------------------------------------------------------------- #
# Flaky LLM mock：/v1/chat/completions，前 N 次断连 或 返回 503
# --------------------------------------------------------------------------- #
class FlakyLLM:
    def __init__(self, fail_times=0, status_on_fail=503):
        self.fail_times = fail_times
        self.status_on_fail = status_on_fail
        self.calls = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                if self.path != "/v1/chat/completions":
                    self.send_response(404)
                    self.end_headers()
                    return
                outer.calls += 1
                if outer.calls <= outer.fail_times:
                    if outer.status_on_fail is None:
                        self.connection.close()
                        return
                    body = json.dumps({"error": "server error"}).encode("utf-8")
                    self.send_response(outer.status_on_fail)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = json.dumps(
                    {"choices": [{"message": {"content": "判定完成"}}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _llm_cfg(base_url):
    cfg = dict(evaluator.DEFAULT_CONFIG)
    cfg["llm_base_url"] = base_url
    cfg["llm_api_key"] = ""
    cfg["llm_timeout"] = 5
    return cfg


def test_call_llm_retries_connection_error_then_succeeds(sleep_log, no_jitter):
    srv = FlakyLLM(fail_times=2, status_on_fail=None)
    try:
        assert evaluator.call_llm([{"role": "user", "content": "hi"}], _llm_cfg(srv.url)) == "判定完成"
        assert srv.calls == 3
        assert sleep_log == pytest.approx([5.0, 10.0])
    finally:
        srv.close()


def test_call_llm_exhausted_raises(sleep_log, no_jitter):
    srv = FlakyLLM(fail_times=10, status_on_fail=None)
    try:
        with pytest.raises(requests.exceptions.RequestException):
            evaluator.call_llm([{"role": "user", "content": "hi"}], _llm_cfg(srv.url))
        assert srv.calls == 3
        assert sleep_log == pytest.approx([5.0, 10.0])
    finally:
        srv.close()


def test_call_llm_5xx_not_retried(sleep_log):
    srv = FlakyLLM(fail_times=10, status_on_fail=503)
    try:
        with pytest.raises(requests.exceptions.HTTPError):
            evaluator.call_llm([{"role": "user", "content": "hi"}], _llm_cfg(srv.url))
        assert srv.calls == 1
        assert sleep_log == []
    finally:
        srv.close()


def test_evaluate_card_degrades_after_llm_retries_exhausted(sleep_log, no_jitter):
    srv = FlakyLLM(fail_times=10, status_on_fail=None)
    try:
        front = '<p>包括<span class="blank"></span></p>'
        back = '<p>包括<span class="ans">整体规划</span></p>'
        res = evaluator.evaluate_card(front, back, "整体规划", config=_llm_cfg(srv.url))
        assert res["degraded"] is True
        assert srv.calls == 3
        assert sleep_log == pytest.approx([5.0, 10.0])
    finally:
        srv.close()
