"""T12 用例：安装与运维脚本（F8）——静态契约校验。

被测文件：
  - scripts/voice_install_addon.bat：用 mklink /J 建立 Junction
        addons21\\anki_voice → 项目 src\\anki_addon 目录；
        幂等：目标已存在时不重复创建、不报错退出；不使用需管理员的方式（mklink /D 需要管理员，/J 不需要）。
  - scripts/voice_start_service.bat：启动本地判分服务（127.0.0.1:18765）
        * 若 config/config-voice.json 不存在：从 config-voice.example.json 复制一份并提示用户填写口令（★绝不能覆盖已存在的 config-voice.json）；
        * 探测 evoice（18000）与本地模型（8080）是否在线并打印提示（探测需绕过系统代理，如 curl --noproxy "*"）；
        * 用项目根 .venv\\Scripts\\python.exe、PYTHONPATH=src 启动 voice_service.server（后台窗口或独立窗口），并轮询 /health 报告启动结果。
  - scripts/voice_stop_service.bat：停止占用 18765 端口的服务进程（仅限监听该端口的 PID），不误杀其它进程。
  编码：.bat 统一 UTF-8（无 BOM）+ CRLF 行尾；内容为纯 ASCII（注释与 echo 提示均用英文，避免 cmd 在 UTF-8 下截断多字节行）。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"


def _text(name: str) -> str:
    """读取批处理文本。约定：.bat 统一 UTF-8（无 BOM）+ CRLF 行尾；内容须为纯 ASCII（注释与 echo 均英文）。"""
    p = SCRIPTS / name
    assert p.is_file(), f"scripts/{name} 必须存在"
    raw = p.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{name} 不能带 BOM"
    assert b"\r\n" in raw, f"{name} 必须使用 CRLF 行尾"
    assert raw.replace(b"\r\n", b"").count(b"\n") == 0, f"{name} 不允许混入裸 LF 行尾"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AssertionError(f"{name} 必须保存为 UTF-8 编码") from exc
    assert raw.isascii(), f"{name} 内容须为纯 ASCII（注释与 echo 提示均用英文）"
    return text


def test_script_files_exist_and_encoding_ok():
    for name in (
        "voice_install_addon.bat",
        "voice_start_service.bat",
        "voice_stop_service.bat",
        "anki_generate.bat",
    ):
        p = SCRIPTS / name
        assert p.is_file(), f"缺少 scripts/{name}"
        raw = p.read_bytes()
        assert b"@echo off" in raw[:40].lower()
        text = _text(name)
        # 注释统一用英文：rem 行不允许出现非 ASCII 字符
        for idx, line in enumerate(text.splitlines(), 1):
            if line.strip().lower().startswith("rem"):
                assert line.isascii(), f"{name}:{idx} 的 rem 注释须为英文（不允许非 ASCII）: {line}"
        assert "set \"PYTHONIOENCODING=utf-8\"" in text, f"{name} 需设置 PYTHONIOENCODING=utf-8"
        if name not in ("voice_install_addon.bat", "voice_stop_service.bat"):
            assert "%~dp0.." in text, f"{name} 应通过 %~dp0.. 定位项目根目录"


def test_anki_generate_bat_moved_under_scripts_and_uses_root_paths():
    """原根目录 run_daily.bat 已移到 scripts/anki_generate.bat：需从脚本目录回到项目根再运行 build.py。"""
    t = _text("anki_generate.bat")
    low = t.lower()
    assert "%~dp0.." in t, "需通过 %~dp0.. 定位项目根目录"
    assert 'cd /d "%~dp0"' not in low, "不能直接 cd 到脚本自身目录（scripts/），应回到项目根"
    assert "build.py" in low, "需调用 build.py"
    assert "report_all.txt" in low and "generated_packages.txt" in low
    assert "%root%\\output" in low, "报告/清单路径应基于项目根"
    assert "anki_auto" in low, "计划任务用的 ANKI_AUTO 开关需保留"



def test_install_addon_bat_env_checks():
    """部署脚本须校验本地环境：uv、.venv、requirements 依赖，缺失时自动创建/安装。"""
    t = _text("voice_install_addon.bat")
    low = t.lower()
    assert "where uv" in low or "uv.exe" in low, "需检查 uv 是否可用"
    assert "venv --python 3.12" in low, "缺少虚拟环境时需用 uv venv --python 3.12 创建"
    assert ".venv" in low, "需检查项目根 .venv 虚拟环境"
    assert "requirements.txt" in low, "需对照 src\\voice_service\\requirements.txt 检查依赖"
    assert "pip install" in low, "依赖缺失时需用 uv pip install 安装"
    assert "importlib" in low or "find_spec" in low or "import " in low, "需逐包校验依赖是否可导入"
    assert "exit /b 1" in low, "环境检查失败需返回非零退出码"


def test_install_addon_bat_junction_contract():
    t = _text("voice_install_addon.bat")
    low = t.lower()
    assert "mklink /j" in low, "必须用 mklink /J 建立 Junction"
    assert "anki_voice" in low and "anki_addon" in low
    assert "addons21" in low
    assert "%appdata%" in low or "%userprofile%" in low
    assert "if exist" in low, "必须对已存在目标做幂等处理（if exist）"
    assert "mklink /d" not in low, "不得用需要管理员权限的 mklink /D"


def test_install_addon_bat_targets_project_dir():
    t = _text("voice_install_addon.bat")
    # 应基于脚本自身位置定位项目（%~dp0），而非写死盘符依赖当前目录
    assert "%~dp0" in t, "脚本应使用 %~dp0 定位自身目录"
    low = t.lower()
    assert "voice_service\\anki_addon" not in low, "源目录应为 项目根\\src\\anki_addon，不是 voice_service\\anki_addon"
    assert re.search(r"src[\\/]anki_addon", low), "SRC 应指向 src\\anki_addon（语音插件源码位于 src/ 下）"
    assert re.search(r'set\s+"src=[^\r\n]*anki_addon"', low) or re.search(r"set\s+src=.*anki_addon", low), "应显式设置 SRC 指向 anki_addon 目录"


def test_start_service_bat_contract():
    t = _text("voice_start_service.bat")
    low = t.lower()
    assert "18765" in t, "需检查/报告服务端口 18765"
    assert "18000" in t, "需探测 evoice 18000"
    assert "8080" in t, "需探测本地模型 8080"
    assert "voice_service" in low
    assert "server" in low, "需启动 voice_service.server"
    assert "venv" in low or "python.exe" in low
    assert ".venv" in low, "应使用项目根 .venv 解释器启动服务"
    assert re.search(r"src[\\/]voice_service", low), "配置与代码路径应指向 src\\voice_service"
    assert "pythonpath" in low, "从项目根以 -m voice_service.server 启动需设置 PYTHONPATH 指向 src"
    assert "--noproxy" in low or "no_proxy" in low, "探测 127.0.0.1 必须绕过系统代理"


def test_start_service_bat_never_overwrites_existing_config():
    t = _text("voice_start_service.bat")
    low = t.lower()
    assert "config-voice.example.json" in low and "config-voice.json" in low
    # 复制示例配置必须带存在性判断，禁止无条件 copy/覆盖
    guarded = re.search(r"if\s+not\s+exist\s+[^\r\n]*config-voice\.json", low)
    assert guarded is not None, "创建 config-voice.json 必须先 if not exist 判断，绝不覆盖已有配置"
    lines = t.splitlines()
    for idx, line in enumerate(lines):
        s = line.strip().lower()
        if "copy" in s and "config-voice.example.json" in s:
            window = "\n".join(lines[max(0, idx - 4) : idx + 1]).lower()
            assert "if not exist" in window and "config-voice.json" in window, (
                f"复制配置行不在 if not exist 保护块内: {line}"
            )
    assert "pause" in low or "exit /b" in low


def test_start_service_bat_stops_after_generating_config():
    lines = _text("voice_start_service.bat").splitlines()
    for idx, line in enumerate(lines):
        if "copy" in line.lower() and "config-voice.example.json" in line.lower():
            window = "\n".join(lines[idx : idx + 6]).lower()
            assert "exit /b 1" in window, "生成示例配置后应提示填写口令并退出（exit /b 1），不得带空配置继续启动"
            return
    raise AssertionError("未找到复制 config-voice.example.json 的行")


def test_batch_echo_lines_do_not_leak_redirection():
    """echo 文案里出现未转义的 > 会被 cmd 当作重定向（如 `->` 会尝试写入目标文件）。"""
    for name in ("voice_install_addon.bat", "voice_start_service.bat", "voice_stop_service.bat"):
        for idx, line in enumerate(_text(name).splitlines(), 1):
            s = line.strip()
            if s.lower().startswith("echo") and "->" in s and "-^>" not in s:
                raise AssertionError(
                    f"{name}:{idx} 的 echo 行包含未转义的 ->（需写成 -^> 或改用其它符号）: {line}"
                )


def test_stop_service_bat_contract():
    t = _text("voice_stop_service.bat")
    low = t.lower()
    assert "18765" in t
    assert "stop-process" in low or "taskkill" in low, "需按端口找到进程并终止"
    assert "listen" in low or "listening" in low, "应只处理监听该端口的进程，避免误杀"
