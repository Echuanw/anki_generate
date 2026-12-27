"""本地配置模块（T1 / F1）。

提供：
  - DEFAULT_CONFIG：默认配置字典（口令为空占位，绝不硬编码真实口令）；
  - load_config(path=None)：读取 JSON 配置并与默认值合并后校验；
  - validate_config(cfg)：字段合法性校验，失败抛 ValueError。

仅使用标准库（json、pathlib）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional, Union

# 默认配置文件路径：项目根 config/config-voice.json（相对本模块定位，不依赖当前工作目录）。
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "config-voice.json"

_ALLOWED_LISTEN_HOSTS = {"127.0.0.1", "localhost", "::1"}

DEFAULT_CONFIG: dict = {
    "evoice_url": "http://127.0.0.1:18000",
    "evoice_password": "",
    # evoice 转写读超时：公网 + CPU Whisper 推理时，30s 音频首条 SSE delta 可能超过 30s，
    # 默认放宽到 120s，避免长语音误报 SERVICE_UNAVAILABLE。
    "evoice_timeout": 120,
    "listen_host": "127.0.0.1",
    "listen_port": 18765,
    "microphone_device": None,
    "max_record_seconds": 300,
    "silence_stop_seconds": 30.0,
    "llm_base_url": "http://127.0.0.1:8080/v1",
    "llm_model": "qwen4-35b-a3b-abliterated-iq3_xxs",
    "llm_timeout": 120,
    "llm_api_key": "",
}


def validate_config(cfg: dict) -> dict:
    """校验配置字段，非法则抛 ValueError；通过则返回 cfg 本身。"""
    if not isinstance(cfg, dict):
        raise ValueError(f"配置必须是 dict，实际为 {type(cfg).__name__}")

    # listen_host：仅允许本机回环地址
    host = cfg.get("listen_host")
    if host not in _ALLOWED_LISTEN_HOSTS:
        raise ValueError(
            f"listen_host 必须是 {_ALLOWED_LISTEN_HOSTS} 之一，当前为 {host!r}"
        )

    # listen_port：必须是 int（bool 不算）且 1..65535
    port = cfg.get("listen_port")
    if isinstance(port, bool) or not isinstance(port, int):
        raise ValueError(f"listen_port 必须是整数，当前为 {port!r}")
    if not (1 <= port <= 65535):
        raise ValueError(f"listen_port 必须在 1..65535 范围内，当前为 {port!r}")

    # evoice_url / llm_base_url：必须是 str 且以 http:// 或 https:// 开头
    for key in ("evoice_url", "llm_base_url"):
        value = cfg.get(key)
        if not isinstance(value, str) or not (
            value.startswith("http://") or value.startswith("https://")
        ):
            raise ValueError(
                f"{key} 必须是以 http:// 或 https:// 开头的字符串，当前为 {value!r}"
            )

    # evoice_timeout：数值且 > 0（缺失时兼容旧配置，按默认值处理）
    evoice_timeout = cfg.get("evoice_timeout", DEFAULT_CONFIG["evoice_timeout"])
    if isinstance(evoice_timeout, bool) or not isinstance(evoice_timeout, (int, float)):
        raise ValueError(f"evoice_timeout 必须是数值，当前为 {evoice_timeout!r}")
    if evoice_timeout <= 0:
        raise ValueError(f"evoice_timeout 必须大于 0，当前为 {evoice_timeout!r}")

    # max_record_seconds：数值且 > 0
    max_rec = cfg.get("max_record_seconds")
    if isinstance(max_rec, bool) or not isinstance(max_rec, (int, float)):
        raise ValueError(
            f"max_record_seconds 必须是数值，当前为 {max_rec!r}"
        )
    if max_rec <= 0:
        raise ValueError(
            f"max_record_seconds 必须大于 0，当前为 {max_rec!r}"
        )

    return cfg


def load_config(path: Optional[Union[str, Path]] = None) -> dict:
    """读取配置文件并与 DEFAULT_CONFIG 合并（文件字段覆盖默认值），随后校验。

    path 为 None 时读取项目根 config/config-voice.json。
    文件不存在时抛 FileNotFoundError，并提示如何修复；
    JSON 解析失败时抛 ValueError。
    """
    cfg_path = DEFAULT_CONFIG_PATH if path is None else Path(path)

    if not cfg_path.is_file():
        raise FileNotFoundError(
            f"配置文件不存在：{cfg_path}。"
            "修复方法：复制 config/config-voice.example.json 为 config/config-voice.json，"
            "并在其中填写 evoice 口令（evoice_password）等字段。"
        )

    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"配置文件 JSON 解析失败（{cfg_path}）：{exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(
            f"配置文件顶层必须是 JSON 对象（{cfg_path}），实际为 {type(data).__name__}"
        )

    merged: dict = dict(DEFAULT_CONFIG)
    merged.update(data)
    return validate_config(merged)