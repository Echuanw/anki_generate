"""evoice 客户端（F4：语音采集与转写）。

封装本地 evoice 服务（默认 127.0.0.1:18000）的对接：
  - POST /api/login：口令换签名 HttpOnly Cookie（Session 自动持有并复用）；
  - POST /api/transcribe：上传音频字节，按 SSE 流式接收识别文本。

鉴权约定（见 docs/语音判题/语音判题-架构设计.md 8.1 节、02_语音识别模块.md 第 5 节）：
  - 口令存放于本地配置文件，不硬编码进代码；
  - 鉴权失败（401/403）不自动重登、不循环重试，避免触发 evoice「连错 3 次锁 IP」；
  - 服务不可达 / 超时抛 EvoiceUnavailableError。

环境注意：本机配置了 HTTP_PROXY / HTTPS_PROXY，requests 默认会把访问
127.0.0.1 的请求也发往代理导致 404 或连接失败，故 Session 设 trust_env=False
阻断环境代理与 .netrc；一律使用 self._session.post，不用顶层 requests.post。
"""
from __future__ import annotations

import json

import requests

from voice_service.retry import call_with_retry

__all__ = [
    "EvoiceError",
    "EvoiceAuthError",
    "EvoiceUnavailableError",
    "EvoiceClient",
    "create_client",
]


class EvoiceError(Exception):
    """evoice 调用失败的基类异常，携带机器可读错误码。"""

    def __init__(self, message: str = "", code: str = "TRANSCRIBE_FAILED") -> None:
        super().__init__(message)
        self.code = code


class EvoiceAuthError(EvoiceError):
    """鉴权失败（口令失效 / Cookie 失效），默认 code="AUTH_FAILED"。"""

    def __init__(self, message: str = "", code: str = "AUTH_FAILED") -> None:
        super().__init__(message, code=code)


class EvoiceUnavailableError(EvoiceError):
    """evoice 服务不可达 / 超时，默认 code="SERVICE_UNAVAILABLE"。"""

    def __init__(self, message: str = "", code: str = "SERVICE_UNAVAILABLE") -> None:
        super().__init__(message, code=code)


class EvoiceClient:
    """evoice HTTP 客户端：口令登录换 Cookie，上传音频按 SSE 收识别文本。

    单次 transcribe 调用内登录最多尝试一次；登录失败立即抛错，不循环重试。
    """

    def __init__(self, base_url: str, password: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.password = password
        self.timeout = timeout
        self._session = requests.Session()
        # 阻断环境代理（HTTP_PROXY/HTTPS_PROXY）与 .netrc，确保直连回环地址
        self._session.trust_env = False
        self._logged_in = False

    def login(self) -> None:
        """POST /api/login 用口令换 Cookie；成功置 _logged_in=True。

        401/403 → EvoiceAuthError；网络异常/超时 → EvoiceUnavailableError。
        """
        try:
            resp = self._session.post(
                f"{self.base_url}/api/login",
                json={"password": self.password},
                timeout=self.timeout,
            )
        except (requests.RequestException, OSError) as exc:
            raise EvoiceUnavailableError("evoice 服务不可达") from exc

        if resp.status_code == 200:
            self._logged_in = True
            return
        if resp.status_code in (401, 403):
            raise EvoiceAuthError("evoice 口令失效，请修改本地配置", code="AUTH_FAILED")
        raise EvoiceError(
            f"evoice 登录失败: HTTP {resp.status_code}", code="TRANSCRIBE_FAILED"
        )

    def model_loaded(self, asr_id: str = "") -> bool:
        """GET /api/asr-models：判断指定（或默认）ASR 模型是否已驻留内存。

        依据 evoice 的 `loaded` 字段（asr.loaded_ids() = 已加载模型 id 列表）：
          - default 为 /api/asr-models 返回的默认 ASR 模型 id；
          - 目标 id = asr_id 或 default；目标出现在 loaded 中即视为「模型已就绪」。
        未登录时先 login 一次（复用同一 Session Cookie）；鉴权/网络错误按
        transcribe 同一异常体系上抛，由调用方决定如何降级，不在本方法内重试登录。
        """
        if not self._logged_in:
            self.login()
        try:
            resp = self._session.get(
                f"{self.base_url}/api/asr-models", timeout=self.timeout
            )
        except (requests.RequestException, OSError) as exc:
            raise EvoiceUnavailableError("evoice 服务不可达") from exc

        if resp.status_code in (401, 403):
            raise EvoiceAuthError("evoice 口令失效，请修改本地配置", code="AUTH_FAILED")
        if resp.status_code != 200:
            raise EvoiceError(
                f"evoice 查询 ASR 模型失败: HTTP {resp.status_code}",
                code="TRANSCRIBE_FAILED",
            )
        try:
            data = resp.json()
        except ValueError:
            raise EvoiceError(
                "evoice 查询 ASR 模型返回非 JSON", code="TRANSCRIBE_FAILED"
            ) from None
        if not isinstance(data, dict):
            return False
        default = str(data.get("default") or "")
        target = asr_id or default
        loaded = data.get("loaded") or []
        if not isinstance(loaded, list):
            return False
        return bool(target) and target in [str(x) for x in loaded]

    def transcribe(
        self,
        wav_bytes: bytes,
        asr_id: str = "",
        filename: str = "audio.wav",
        on_first_delta=None,
    ) -> str:
        """上传音频并按 SSE 收识别文本，返回拼接后的文本（strip）。

        未登录时先调用一次 login()（失败直接抛出，绝不循环重试、不二次登录）；
        响应 401/403 → EvoiceAuthError，不重新登录；
        网络异常/超时 → EvoiceUnavailableError；
        SSE 中 {"error": ...} → EvoiceError(code="TRANSCRIBE_FAILED")。
        on_first_delta：可选回调，首个非空 SSE delta 到达时调用至多一次，
        用于把「启动转写模型中」切换为「转写中」（模型已就绪的真实信号）。
        """
        if not self._logged_in:
            self.login()
        first_delta_fired = [False]

        def _do_transcribe() -> str:
            try:
                resp = self._session.post(
                    f"{self.base_url}/api/transcribe",
                    files={"file": (filename, wav_bytes, "audio/wav")},
                    data={"asr_id": asr_id},
                    stream=True,
                    timeout=self.timeout,
                )
            except (requests.RequestException, OSError) as exc:
                raise EvoiceUnavailableError("evoice 服务不可达") from exc

            if resp.status_code in (401, 403):
                # 鉴权失败：不重新登录（避免触发 evoice 连错 3 次锁 IP）
                raise EvoiceAuthError("evoice 口令失效，请修改本地配置", code="AUTH_FAILED")
            if resp.status_code != 200:
                raise EvoiceError(
                    f"evoice 转写失败: HTTP {resp.status_code}", code="TRANSCRIBE_FAILED"
                )

            # SSE 响应体按 UTF-8 解码（Content-Type 未带 charset 时 requests 会猜 latin-1）
            resp.encoding = "utf-8"
            parts: list[str] = []
            try:
                for line in resp.iter_lines(decode_unicode=True):
                    if not line:
                        continue
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[len("data:"):].strip()
                    if not payload:
                        continue
                    try:
                        evt = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(evt, dict):
                        continue
                    if "delta" in evt:
                        delta = evt.get("delta") or {}
                        text = delta.get("text", "") if isinstance(delta, dict) else ""
                        if text:
                            if not first_delta_fired[0] and callable(on_first_delta):
                                first_delta_fired[0] = True
                                try:
                                    on_first_delta()
                                except Exception:  # noqa: BLE001  回调异常绝不影响转写
                                    pass
                            parts.append(text)
                    elif "error" in evt:
                        msg = evt.get("error")
                        raise EvoiceError(
                            f"evoice 转写失败: {msg}", code="TRANSCRIBE_FAILED"
                        )
                    elif evt.get("done"):
                        break
            except (requests.RequestException, OSError) as exc:
                # SSE 流中途读超时/断连同样视为服务不可达，纳入重试
                raise EvoiceUnavailableError("evoice 服务不可达") from exc
            finally:
                resp.close()

            return "".join(parts).strip()

        # 仅对「服务不可达/超时」重试；鉴权/业务错误（EvoiceAuthError、
        # EvoiceError 基类）不在 retry_exceptions 中，立即上抛不重试。
        # login 在重试循环外，绝不因重试而重复登录。
        return call_with_retry(
            _do_transcribe, retry_exceptions=(EvoiceUnavailableError,)
        )


def create_client(config: dict) -> EvoiceClient:
    """按本地配置构造 EvoiceClient（口令取自配置，不硬编码）。

    timeout 取自 config["evoice_timeout"]（缺失时回退默认 120s）：公网 + CPU Whisper
    转写时，30s 音频的首条 SSE delta 可能超过旧的 30s 默认超时，需按配置放宽。
    """
    timeout = config.get("evoice_timeout", 120.0)
    return EvoiceClient(config["evoice_url"], config["evoice_password"], timeout=timeout)