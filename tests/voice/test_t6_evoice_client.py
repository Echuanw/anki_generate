"""T6 用例：evoice 客户端与口令鉴权（F4）。

被测模块：voice_service/evoice_client.py
契约：
  - 异常体系：
      EvoiceError(Exception)（基类，实例属性 .code: str）
      EvoiceAuthError(EvoiceError)，默认 code="AUTH_FAILED"
      EvoiceUnavailableError(EvoiceError)，默认 code="SERVICE_UNAVAILABLE"
  - class EvoiceClient(base_url: str, password: str, timeout: float = 30.0)
      * login() -> None：POST {base_url}/api/login，JSON body {"password": password}；
        成功(200) 保存响应的 Cookie（Session 自动持有）；401/403 抛 EvoiceAuthError；
        连接失败/超时抛 EvoiceUnavailableError。
      * transcribe(wav_bytes: bytes, asr_id: str = "", filename: str = "audio.wav") -> str：
        若尚未登录先调用一次 login()；已登录则复用 Cookie，不重复登录；
        POST {base_url}/api/transcribe，multipart 表单字段 file=(filename, wav_bytes, "audio/wav")、asr_id；
        响应为 SSE（text/event-stream），逐行解析 `data: {...}`：
          {"delta": {"text": "..."}} → 拼接文本；{"done": true} → 结束；{"error": "..."} → 抛 EvoiceError（code="TRANSCRIBE_FAILED"）；
        返回拼接后的文本（strip）。
        该请求若返回 401 → 抛 EvoiceAuthError(code="AUTH_FAILED")，且不得重新登录（不调用 login）；
        连接失败/超时 → EvoiceUnavailableError。
      * 单次 transcribe 调用内登录最多尝试一次；登录失败立即抛错，不循环重试（避免触发 evoice 连错 3 次锁 IP）。
  - create_client(config: dict) -> EvoiceClient：用 config["evoice_url"]、config["evoice_password"] 构造，
    timeout 取自 config["evoice_timeout"]（缺失时回退默认 120s，避免长语音公网转写读超时）。
  - 源码不得出现明文口令字面量（测试里会用不同口令构造验证确实取自参数/配置）。
"""
from __future__ import annotations

import json
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from voice_service import evoice_client
from voice_service.evoice_client import (
    EvoiceAuthError,
    EvoiceClient,
    EvoiceError,
    EvoiceUnavailableError,
    create_client,
)

WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64


class MockEvoice:
    """最小 evoice mock：/api/login + /api/transcribe（SSE）。"""

    def __init__(self, password="test-pass-123", deltas=None, sse_error=None):
        self.password = password
        self.deltas = list(deltas) if deltas is not None else ["整体", "规划"]
        self.sse_error = sse_error
        self.valid_token = "validtoken"
        self.login_calls = 0
        self.transcribe_calls = 0
        self.last_body = b""
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # 静音
                pass

            def _send_json(self, status, obj, extra_headers=None):
                payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                if self.path == "/api/login":
                    outer.login_calls += 1
                    try:
                        data = json.loads(body.decode("utf-8") or "{}")
                    except Exception:
                        data = {}
                    if data.get("password") == outer.password:
                        self._send_json(
                            200,
                            {"ok": True},
                            {"Set-Cookie": f"evoice_session={outer.valid_token}; Path=/; HttpOnly"},
                        )
                    else:
                        self._send_json(401, {"error": "口令错误"})
                    return
                if self.path == "/api/transcribe":
                    outer.transcribe_calls += 1
                    outer.last_body = body
                    cookie = self.headers.get("Cookie") or ""
                    if f"evoice_session={outer.valid_token}" not in cookie:
                        self._send_json(401, {"detail": "未认证"})
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if outer.sse_error:
                        evt = "data: " + json.dumps({"error": outer.sse_error}, ensure_ascii=False) + "\n\n"
                        self.wfile.write(evt.encode("utf-8"))
                        self.wfile.flush()
                        return
                    for d in outer.deltas:
                        evt = "data: " + json.dumps(
                            {"delta": {"text": d, "start": 0, "end": 1}}, ensure_ascii=False
                        ) + "\n\n"
                        self.wfile.write(evt.encode("utf-8"))
                        self.wfile.flush()
                    self.wfile.write(b'data: {"done": true}\n\n')
                    self.wfile.flush()
                    return
                self._send_json(404, {"detail": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def mock_evoice():
    srv = MockEvoice()
    yield srv
    srv.close()


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_login_then_transcribe_returns_text(mock_evoice):
    client = EvoiceClient(mock_evoice.url, "test-pass-123", timeout=5.0)
    text = client.transcribe(WAV, asr_id="small")
    assert text == "整体规划"
    assert mock_evoice.login_calls == 1
    assert mock_evoice.transcribe_calls == 1
    assert b"RIFF" in mock_evoice.last_body
    assert b"small" in mock_evoice.last_body
    assert b"audio.wav" in mock_evoice.last_body


def test_login_cookie_reused_across_calls(mock_evoice):
    client = EvoiceClient(mock_evoice.url, "test-pass-123", timeout=5.0)
    assert client.transcribe(WAV) == "整体规划"
    assert client.transcribe(WAV) == "整体规划"
    assert mock_evoice.login_calls == 1, "已登录应复用 Cookie，不应重复登录"
    assert mock_evoice.transcribe_calls == 2


def test_sse_multiple_deltas_concatenated():
    srv = MockEvoice(deltas=["项目", "范围", "管理"])
    try:
        client = EvoiceClient(srv.url, "test-pass-123", timeout=5.0)
        assert client.transcribe(WAV) == "项目范围管理"
    finally:
        srv.close()


def test_wrong_password_raises_auth_failed_without_retry(mock_evoice):
    client = EvoiceClient(mock_evoice.url, "wrong-pass", timeout=5.0)
    with pytest.raises(EvoiceAuthError) as ei:
        client.transcribe(WAV)
    assert ei.value.code == "AUTH_FAILED"
    assert mock_evoice.login_calls == 1, "登录失败不得重试（避免触发连错 3 次锁 IP）"
    assert mock_evoice.transcribe_calls == 0
    assert issubclass(EvoiceAuthError, EvoiceError)


def test_transcribe_401_does_not_relogin(mock_evoice):
    client = EvoiceClient(mock_evoice.url, "test-pass-123", timeout=5.0)
    client.login()
    assert mock_evoice.login_calls == 1
    # 模拟 evoice 重启：服务端换了令牌，旧 Cookie 失效
    mock_evoice.valid_token = "rotated-token"
    with pytest.raises(EvoiceAuthError) as ei:
        client.transcribe(WAV)
    assert ei.value.code == "AUTH_FAILED"
    assert mock_evoice.login_calls == 1, "401 后不得自动重新登录"
    assert mock_evoice.transcribe_calls == 1


def test_unreachable_service_raises_service_unavailable():
    client = EvoiceClient(f"http://127.0.0.1:{_free_port()}", "test-pass-123", timeout=2.0)
    with pytest.raises(EvoiceUnavailableError) as ei:
        client.transcribe(WAV)
    assert ei.value.code == "SERVICE_UNAVAILABLE"
    assert issubclass(EvoiceUnavailableError, EvoiceError)


def test_sse_error_event_raises_evoice_error():
    srv = MockEvoice(sse_error="模型推理失败")
    try:
        client = EvoiceClient(srv.url, "test-pass-123", timeout=5.0)
        with pytest.raises(EvoiceError) as ei:
            client.transcribe(WAV)
        assert not isinstance(ei.value, (EvoiceAuthError, EvoiceUnavailableError))
        assert ei.value.code == "TRANSCRIBE_FAILED"
        assert "模型推理失败" in str(ei.value)
    finally:
        srv.close()


def test_create_client_uses_config_password():
    srv = MockEvoice(password="pwd-from-config")
    try:
        cfg = {"evoice_url": srv.url, "evoice_password": "pwd-from-config"}
        client = create_client(cfg)
        assert isinstance(client, EvoiceClient)
        assert client.transcribe(WAV) == "整体规划"
        assert srv.login_calls == 1
        assert client.timeout == 120.0, "缺失 evoice_timeout 时回退默认 120s"
    finally:
        srv.close()


def test_create_client_uses_config_evoice_timeout():
    srv = MockEvoice(password="pwd-from-config")
    try:
        cfg = {
            "evoice_url": srv.url,
            "evoice_password": "pwd-from-config",
            "evoice_timeout": 180,
        }
        client = create_client(cfg)
        assert client.timeout == 180, "evoice_timeout 应注入到 EvoiceClient.timeout"
        assert client.transcribe(WAV) == "整体规划"
    finally:
        srv.close()


def test_password_has_no_default_or_hardcoded_literal():
    with pytest.raises(TypeError):
        EvoiceClient("http://127.0.0.1:1")  # password 必填，无默认字面量
    src = (Path(evoice_client.__file__)).read_text(encoding="utf-8")
    # 不得出现 password = "xxx" / "evoice_password": "xxx" 之类非空字面量赋值
    for m in re.finditer(r"password[\"']?\s*[:=]\s*[\"']([^\"']+)[\"']", src):
        pytest.fail(f"evoice_client.py 疑似硬编码口令: {m.group(0)}")
