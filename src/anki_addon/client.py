"""本地判分服务 HTTP 客户端（纯逻辑，不依赖 aqt）。

职责（T10 / F7）：
  - ServiceError：统一异常，携带 .code 与 .message；
  - VoiceServiceClient：调用 127.0.0.1:18765 判分服务
      GET  /health
      POST /evaluate            （front_html, back_html, transcript）
      POST /record_and_evaluate （front_html, back_html, max_seconds, request_id）
      POST /record_start        （request_id, max_seconds）录音并暂存 WAV（不转写不判分）
      POST /record_stop         （request_id）通知服务立即停止进行中的录音
      POST /record_submit       （request_id, front_html, back_html）确认提交：转写 + 判分
      POST /record_discard      （request_id）丢弃暂存 WAV / 取消进行中的录音
      GET  /record_stage        （request_id）查询提交当前真实阶段（阶段文案驱动）

约定（docs/语音判题/语音判题-架构设计.md 第 8 节）：
  - 非 200 响应尽量解析 JSON body 的 "code" / "error"；
    无 code 时按状态码映射：401→AUTH_FAILED、503→SERVICE_UNAVAILABLE、
    502→TRANSCRIBE_FAILED、其它→ERROR；
  - 连接失败 / 超时（requests.RequestException）→ ServiceError(code="SERVICE_UNAVAILABLE")，
    不让裸 requests 异常外泄；
  - 自建 requests.Session 且 trust_env=False，绕过系统代理直连本机服务。
"""
from __future__ import annotations

import requests

# 错误码常量（与测试契约一致）。
AUTH_FAILED = "AUTH_FAILED"
SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
ANSWER_COUNT_MISMATCH = "ANSWER_COUNT_MISMATCH"
RECORD_FAILED = "RECORD_FAILED"
TRANSCRIBE_FAILED = "TRANSCRIBE_FAILED"
ERROR = "ERROR"

# 状态码 → 错误码映射（响应 body 无 code 字段时使用）。
_STATUS_CODE_MAP = {
    401: AUTH_FAILED,
    503: SERVICE_UNAVAILABLE,
    502: TRANSCRIBE_FAILED,
}


class ServiceError(Exception):
    """判分服务调用失败。

    .message：人类可读错误信息；.code：机器可读错误码。
    """

    def __init__(self, message: str = "", code: str = ERROR):
        super().__init__(message)
        self.message = message
        self.code = code


class VoiceServiceClient:
    """本地判分服务客户端（默认 http://127.0.0.1:18765）。"""

    def __init__(self, base_url: str, timeout: float = 120.0):
        self.base_url = str(base_url).rstrip("/")
        self.timeout = float(timeout)
        self._session = requests.Session()
        # 绕过系统/环境代理，直连 127.0.0.1。
        self._session.trust_env = False

    # ------------------------------------------------------------------ #
    # 内部工具
    # ------------------------------------------------------------------ #

    @staticmethod
    def _code_for_status(status: int) -> str:
        return _STATUS_CODE_MAP.get(status, ERROR)

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        url = f"{self.base_url}{path}"
        try:
            if method == "GET":
                resp = self._session.get(url, timeout=self.timeout)
            else:
                resp = self._session.post(url, json=payload, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ServiceError(f"判分服务不可用: {exc}", code=SERVICE_UNAVAILABLE) from exc

        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                raise ServiceError(
                    f"判分服务返回非 JSON 响应（HTTP {resp.status_code}）", code=ERROR
                ) from None
            if not isinstance(data, dict):
                raise ServiceError(
                    f"判分服务返回结构异常（期望对象，实际 {type(data).__name__}）", code=ERROR
                )
            return data

        # 非 200：尽量解析 JSON body 的 code / error。
        code = self._code_for_status(resp.status_code)
        message = f"HTTP {resp.status_code}"
        try:
            body = resp.json()
            if isinstance(body, dict):
                if body.get("code"):
                    code = str(body["code"])
                if body.get("error"):
                    message = str(body["error"])
        except ValueError:
            text = (resp.text or "").strip()
            if text:
                message = text
        raise ServiceError(message, code=code)

    # ------------------------------------------------------------------ #
    # 公开接口
    # ------------------------------------------------------------------ #

    def health(self) -> dict:
        """GET /health：返回服务状态 dict。"""
        return self._request("GET", "/health")

    def evaluate(self, front_html: str, back_html: str, transcript: str) -> dict:
        """POST /evaluate：跳过录音与转写，仅判分。"""
        return self._request(
            "POST",
            "/evaluate",
            {
                "front_html": front_html,
                "back_html": back_html,
                "transcript": transcript,
            },
        )

    def record_and_evaluate(
        self,
        front_html: str,
        back_html: str,
        max_seconds: float | None = None,
        request_id: str | None = None,
    ) -> dict:
        """POST /record_and_evaluate：录音 + 转写 + 判分一次完成。

        request_id 非空时随请求发送，供 stop_recording 在录音中途停止录音。
        """
        payload: dict = {"front_html": front_html, "back_html": back_html}
        if max_seconds is not None:
            payload["max_seconds"] = max_seconds
        if request_id:
            payload["request_id"] = request_id
        return self._request("POST", "/record_and_evaluate", payload)

    def stop_recording(self, request_id: str) -> dict:
        """POST /record_stop：通知服务立即停止 request_id 对应的进行中录音。"""
        return self._request("POST", "/record_stop", {"request_id": request_id})

    def start_recording(self, request_id: str, max_seconds: float | None = None) -> dict:
        """POST /record_start：开始一轮录音并暂存 WAV（响应在录音结束时返回，不转写不判分）。"""
        payload: dict = {"request_id": request_id}
        if max_seconds is not None:
            payload["max_seconds"] = max_seconds
        return self._request("POST", "/record_start", payload)

    def submit_recording(self, request_id: str, front_html: str, back_html: str) -> dict:
        """POST /record_submit：确认提交，对暂存的录音做转写 + 判分，返回判分结果。"""
        return self._request(
            "POST",
            "/record_submit",
            {"request_id": request_id, "front_html": front_html, "back_html": back_html},
        )

    def discard_recording(self, request_id: str) -> dict:
        """POST /record_discard：丢弃本次录音（不提交、不转写、不判分）。"""
        return self._request("POST", "/record_discard", {"request_id": request_id})

    def record_stage(self, request_id: str) -> dict:
        """GET /record_stage?request_id=...：查询提交当前真实阶段。

        使用本机短超时（不复用判分的长 request_timeout），避免轮询线程长时间阻塞；
        返回 {"stage": "starting_model" | "transcribing" | "scoring",
              "done_chunks": int, "total_chunks": int}（后两字段为分片进度，
          旧服务端可能缺失，调用方需容错）。
        该请求失败时抛 ServiceError，由调用方降级（保留已有阶段），不影响判分主流程。
        """
        from urllib.parse import quote

        url = f"{self.base_url}/record_stage?request_id={quote(str(request_id), safe='')}"
        try:
            resp = self._session.get(url, timeout=3.0)
        except requests.RequestException as exc:
            raise ServiceError(f"查询阶段失败: {exc}", code=SERVICE_UNAVAILABLE) from exc
        if resp.status_code != 200:
            raise ServiceError(f"查询阶段失败: HTTP {resp.status_code}", code=ERROR)
        try:
            data = resp.json()
        except ValueError:
            raise ServiceError("查询阶段返回非 JSON 响应", code=ERROR) from None
        if not isinstance(data, dict):
            raise ServiceError("查询阶段返回结构异常", code=ERROR)
        return data