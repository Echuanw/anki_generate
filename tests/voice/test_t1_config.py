"""T1 用例：服务骨架与本地配置（F1）。

被测模块：voice_service/config.py
契约：
  - DEFAULT_CONFIG: dict          默认配置
  - load_config(path=None) -> dict
        path 为 None 时读取默认 config/config-voice.json（项目根 config 目录）；
        path 指向 example 时返回与默认值一致的配置；
        文件缺失抛 FileNotFoundError，报错信息必须提示如何修复（提及 config-voice.example.json）；
        读取后与 DEFAULT_CONFIG 合并（文件里的字段覆盖默认值）。
  - validate_config(cfg) -> dict   校验失败抛 ValueError；通过则返回 cfg。
      校验项：listen_host 仅允许 127.0.0.1 / localhost / ::1；listen_port 为 1..65535 的 int；
      evoice_url / llm_base_url 必须以 http:// 或 https:// 开头；max_record_seconds > 0。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from voice_service import config as cfgmod

ROOT = Path(__file__).resolve().parents[2]
VOICE_DIR = ROOT / "src" / "voice_service"
CONFIG_DIR = ROOT / "config"
EXAMPLE = CONFIG_DIR / "config-voice.example.json"

REQUIRED_KEYS = {
    "evoice_url",
    "evoice_password",
    "evoice_timeout",
    "listen_host",
    "listen_port",
    "microphone_device",
    "max_record_seconds",
    "silence_stop_seconds",
    "llm_base_url",
    "llm_model",
    "llm_timeout",
    "llm_api_key",
}


def _base_cfg() -> dict:
    return {
        "evoice_url": "http://127.0.0.1:18000",
        "evoice_password": "",
        "listen_host": "127.0.0.1",
        "listen_port": 18765,
        "microphone_device": None,
        "max_record_seconds": 300,
        "silence_stop_seconds": 2.0,
        "llm_base_url": "http://127.0.0.1:8080/v1",
        "llm_model": "qwen4-35b-a3b-abliterated-iq3_xxs",
        "llm_timeout": 120,
        "llm_api_key": "",
    }


def test_example_file_exists_and_is_valid_json():
    assert EXAMPLE.is_file(), "config/config-voice.example.json 必须存在"
    data = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    assert REQUIRED_KEYS.issubset(data.keys())
    assert data["evoice_password"] == "", "示例配置口令必须为空占位，不得写入真实口令"
    assert data["max_record_seconds"] == 300, "录音时长目标为 5 分钟（300 秒）"
    assert float(data["silence_stop_seconds"]) == 30, "静音自动结束阈值调大为 30 秒"
    assert data["llm_timeout"] == 120, "判分/合并大模型超时按 120 秒配置"
    assert data["evoice_timeout"] == 120, "evoice 转写读超时默认放宽到 120 秒"


def test_load_example_returns_expected_defaults():
    cfg = cfgmod.load_config(EXAMPLE)
    assert cfg["evoice_url"] == "http://127.0.0.1:18000"
    assert cfg["listen_host"] == "127.0.0.1"
    assert cfg["listen_port"] == 18765
    assert cfg["llm_base_url"] == "http://127.0.0.1:8080/v1"
    assert cfg["max_record_seconds"] == 300
    assert cfg["evoice_password"] == ""
    assert cfg["microphone_device"] is None
    assert cfg["llm_model"] == "qwen4-35b-a3b-abliterated-iq3_xxs"
    assert float(cfg["silence_stop_seconds"]) == 30, "默认静音自动结束阈值为 30 秒"
    assert cfg["llm_timeout"] == 120
    assert cfg["evoice_timeout"] == 120, "示例配置 evoice 转写超时默认 120 秒"


def test_default_config_has_required_keys_and_no_password():
    assert REQUIRED_KEYS.issubset(cfgmod.DEFAULT_CONFIG.keys())
    assert cfgmod.DEFAULT_CONFIG["evoice_password"] == ""


def test_load_config_merges_overrides(tmp_path):
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps({"evoice_password": "p@ss"}), encoding="utf-8")
    cfg = cfgmod.load_config(p)
    assert cfg["evoice_password"] == "p@ss"
    # 未覆盖项来自默认值
    assert cfg["listen_port"] == 18765
    assert cfg["evoice_url"] == "http://127.0.0.1:18000"


def test_missing_config_file_raises_helpful_error(tmp_path):
    missing = tmp_path / "nope.json"
    with pytest.raises(FileNotFoundError) as ei:
        cfgmod.load_config(missing)
    msg = str(ei.value)
    assert "config-voice.example.json" in msg, "报错信息应提示参考 config-voice.example.json 创建本地配置"


@pytest.mark.parametrize(
    "field,value",
    [
        ("listen_port", 0),
        ("listen_port", 70000),
        ("listen_port", "18765"),
        ("listen_port", True),
        ("listen_host", "0.0.0.0"),
        ("evoice_url", "ftp://127.0.0.1:18000"),
        ("llm_base_url", "127.0.0.1:8080/v1"),
        ("max_record_seconds", 0),
        ("max_record_seconds", -5),
        ("evoice_timeout", 0),
        ("evoice_timeout", -10),
        ("evoice_timeout", "120"),
        ("evoice_timeout", True),
    ],
)
def test_validate_config_rejects_bad_values(field, value):
    cfg = _base_cfg()
    cfg[field] = value
    with pytest.raises(ValueError):
        cfgmod.validate_config(cfg)


def test_validate_config_accepts_valid():
    cfg = _base_cfg()
    out = cfgmod.validate_config(cfg)
    assert out["listen_port"] == 18765


def test_load_config_validates(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text(json.dumps({"listen_host": "0.0.0.0"}), encoding="utf-8")
    with pytest.raises(ValueError):
        cfgmod.load_config(p)


def test_no_hardcoded_password_in_source():
    pattern = re.compile(r"evoice_password[\"']?\s*[:=]\s*[\"']([^\"']+)[\"']")
    for py in VOICE_DIR.glob("*.py"):
        text = py.read_text(encoding="utf-8")
        for m in pattern.finditer(text):
            pytest.fail(f"{py.name} 中疑似硬编码口令: {m.group(0)}")


def test_requirements_and_venv_present():
    req = VOICE_DIR / "requirements.txt"
    assert req.is_file(), "voice_service/requirements.txt 必须存在"
    content = req.read_text(encoding="utf-8").lower()
    for pkg in ("fastapi", "uvicorn", "requests", "sounddevice", "soundfile", "pytest"):
        assert pkg in content, f"requirements.txt 应列出 {pkg}"
    venv_py = ROOT / ".venv" / "Scripts" / "python.exe"
    assert venv_py.is_file(), "项目根 .venv 应已用 uv venv 建好"
