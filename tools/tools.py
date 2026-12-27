"""执行宿主沙箱工具集（P0）。

为本地大模型提供白名单工具：read_file / write_file / delete_file / run_cmd / run_test。
约束：
  - 文件工具仅允许操作项目根目录内路径；
  - 写入/删除仅允许白名单目录（voice_service、anki_addon、scripts），
    且禁止触碰 voice_service/tests（测试用例由 WorkBuddy 维护，只读）；
  - run_cmd 拦截危险命令，单次命令超时，输出做编码兼容（UTF-8 优先、GBK 回退）；
  - 所有工具调用写入 logs 供审计。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

# 允许写入/删除的相对路径首段（白名单）
WRITE_PREFIXES = ("voice_service", "anki_addon", "scripts")
# 即使在白名单目录内也禁止写入的路径前缀（相对项目根，统一小写比较）
READONLY_PREFIXES = (
    "voice_service/tests",
    "voice_service/config.json",
)

MAX_OUTPUT_CHARS = 14000
DEFAULT_CMD_TIMEOUT = 300

_DENY_CMDS: list[tuple[str, str]] = [
    (r"\brm\s+-[a-z]*[rf]", "rm -rf 类递归/强制删除"),
    (r"\brmdir\b", "rmdir"),
    (r"\brd\s+/s\b", "rd /s"),
    (r"\bdel\s+.*(/s|/f|/q)", "del /s /f /q"),
    (r"\bRemove-Item\b", "PowerShell Remove-Item"),
    (r"\bformat\s+[a-z]:", "format 磁盘"),
    (r"\bmkfs\b", "mkfs"),
    (r"\bshutdown\b", "shutdown"),
    (r"\breboot\b", "reboot"),
    (r"\bgit\s+(push|reset|clean|checkout|rebase|commit)\b", "git 写操作"),
    (r"\b(reg\s+(add|delete)|regedit)\b", "注册表写入"),
    (r"\btaskkill\b", "taskkill"),
    (r"\bcurl\b[^\n]*\s-o\s+", "curl 落盘"),
]


class ToolError(Exception):
    """工具层可预期的错误（回灌给模型作为失败信息）。"""


def _norm(path: str) -> Path:
    if not isinstance(path, str) or not path.strip():
        raise ToolError("path 不能为空")
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    try:
        resolved = p.resolve()
    except OSError as exc:
        raise ToolError(f"路径非法: {path} ({exc})") from exc
    try:
        resolved.relative_to(ROOT)
    except ValueError:
        raise ToolError(f"路径越界（必须位于项目根 {ROOT} 内）: {path}")
    return resolved


def _rel(p: Path) -> str:
    return p.relative_to(ROOT).as_posix()


def _check_writable(p: Path) -> None:
    rel = _rel(p).lower()
    first = rel.split("/", 1)[0]
    if first not in WRITE_PREFIXES:
        raise ToolError(
            f"路径不在写入白名单内: {_rel(p)}（仅允许 {', '.join(WRITE_PREFIXES)}）"
        )
    for prefix in READONLY_PREFIXES:
        if rel == prefix or rel.startswith(prefix + "/"):
            raise ToolError(f"路径为只读保护，禁止写入/删除: {_rel(p)}")
    parts = rel.split("/")
    if any(part in (".venv", "__pycache__", ".git") for part in parts):
        raise ToolError(f"禁止写入虚拟环境/缓存目录: {_rel(p)}")


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    head = text[: MAX_OUTPUT_CHARS // 2]
    tail = text[-MAX_OUTPUT_CHARS // 2 :]
    return f"{head}\n...（输出过长已截断 {len(text)} 字符）...\n{tail}"


def _audit(tool: str, args: dict, result_len: int, ok: bool) -> None:
    log_dir = ROOT / "tools" / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "tool": tool,
            "args": {k: (v[:300] + "..." if isinstance(v, str) and len(v) > 300 else v) for k, v in args.items()},
            "ok": ok,
            "result_len": result_len,
        }
        with open(log_dir / "tool_calls.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 工具实现
# --------------------------------------------------------------------------- #
def read_file(path: str, start_line: int = 1, end_line: int | None = None) -> str:
    p = _norm(path)
    if not p.is_file():
        raise ToolError(f"文件不存在: {_rel(p)}")
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        text = p.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    start = max(1, int(start_line or 1))
    end = len(lines) if end_line is None else min(len(lines), int(end_line))
    chunk = lines[start - 1 : end]
    numbered = "\n".join(f"{i + start:>4}| {line}" for i, line in enumerate(chunk))
    header = f"[read_file] {_rel(p)} (共 {len(lines)} 行，显示 {start}-{min(end, len(lines))})\n"
    return header + numbered


def write_file(path: str, content: str) -> str:
    if not isinstance(content, str):
        raise ToolError("content 必须为字符串")
    p = _norm(path)
    _check_writable(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = content.replace("\r\n", "\n")
    if p.suffix.lower() in (".bat", ".cmd"):
        # Windows 批处理：CRLF 行尾 + GBK(cp936) 编码（含中文时 cmd 原生可正确解析，
        # 避免 UTF-8 + chcp 65001 在某些场景下 cmd 读取错位）；沙箱自动转换，模型无需关心编码。
        text = text.replace("\n", "\r\n")
        try:
            data = text.encode("gbk")
        except UnicodeEncodeError as exc:
            raise ToolError(f"批处理脚本只能使用 GBK 可编码的字符: {exc}")
        p.write_bytes(data)
        return f"[write_file] 已写入 {_rel(p)}（{len(content)} 字符，GBK+CRLF）"
    p.write_bytes(text.encode("utf-8"))
    return f"[write_file] 已写入 {_rel(p)}（{len(content)} 字符）"


def delete_file(path: str) -> str:
    p = _norm(path)
    _check_writable(p)
    if not p.exists():
        raise ToolError(f"文件不存在: {_rel(p)}")
    if p.is_dir():
        raise ToolError("delete_file 只能删除单个文件，不能删除目录")
    p.unlink()
    return f"[delete_file] 已删除 {_rel(p)}"


def _check_command(command: str) -> None:
    if not isinstance(command, str) or not command.strip():
        raise ToolError("command 不能为空")
    low = command.lower()
    for pattern, reason in _DENY_CMDS:
        if re.search(pattern, low):
            raise ToolError(f"命令被沙箱拦截（{reason}）: {command[:200]}")
    # 非 uv 的裸 pip install 拦截
    for m in re.finditer(r"\bpip3?\s+install\b", low):
        prefix = low[max(0, m.start() - 8) : m.start()]
        if "uv " not in prefix:
            raise ToolError("禁止全局 pip install，请使用 `uv pip install` 并指定 voice_service/.venv")


def _decode(data: bytes) -> str:
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("gbk")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


def run_cmd(command: str, timeout: int = DEFAULT_CMD_TIMEOUT) -> str:
    _check_command(command)
    try:
        timeout = int(timeout or DEFAULT_CMD_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_CMD_TIMEOUT
    timeout = max(5, min(timeout, 900))
    env = os.environ.copy()
    env.update(
        {
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONPATH": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    t0 = time.time()
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(ROOT),
            capture_output=True,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        out = _decode(exc.stdout or b"") + _decode(exc.stderr or b"")
        return _truncate(f"[run_cmd] 超时（{timeout}s）: {command}\n{out}")
    elapsed = time.time() - t0
    out = _decode(proc.stdout)
    err = _decode(proc.stderr)
    parts = [f"[run_cmd] exit={proc.returncode} 用时={elapsed:.1f}s : {command}"]
    if out.strip():
        parts.append("--- stdout ---\n" + out.rstrip())
    if err.strip():
        parts.append("--- stderr ---\n" + err.rstrip())
    return _truncate("\n".join(parts))


def _venv_python() -> str:
    cand = ROOT / "voice_service" / ".venv" / "Scripts" / "python.exe"
    if cand.is_file():
        return str(cand)
    return sys.executable


def run_test(path: str = "voice_service/tests", extra_args: str = "", timeout: int = 300) -> str:
    """运行 pytest（默认使用 voice_service/.venv 解释器）。"""
    if not isinstance(path, str) or not path.strip():
        raise ToolError("path 不能为空")
    p = _norm(path)
    if not p.exists():
        raise ToolError(f"测试路径不存在: {_rel(p)}")
    cmd = f'"{_venv_python()}" -m pytest "{_rel(p)}" -q --no-header -p no:cacheprovider'
    if extra_args:
        cmd += " " + str(extra_args)
    return run_cmd(cmd, timeout)


def dispatch(name: str, args: dict[str, Any]) -> str:
    """按工具名分发，捕获一切异常转成可读文本回灌模型。"""
    handlers = {
        "read_file": read_file,
        "write_file": write_file,
        "delete_file": delete_file,
        "run_cmd": run_cmd,
        "run_test": run_test,
    }
    ok = False
    try:
        if name not in handlers:
            raise ToolError(f"未知工具: {name}")
        result = handlers[name](**(args or {}))
        ok = True
        return result
    except TypeError as exc:
        return f"[工具参数错误] {name}: {exc}"
    except ToolError as exc:
        return f"[工具拒绝/失败] {exc}"
    except Exception as exc:  # noqa: BLE001
        return f"[工具异常] {name}: {type(exc).__name__}: {exc}"
    finally:
        _audit(name, args or {}, 0, ok)


# --------------------------------------------------------------------------- #
# OpenAI tools schema
# --------------------------------------------------------------------------- #
TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取项目内文件的文本内容（带行号）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对项目根的文件路径"},
                    "start_line": {"type": "integer", "description": "起始行（可选）"},
                    "end_line": {"type": "integer", "description": "结束行（可选）"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "创建或整体覆盖写入一个文件（UTF-8）。仅允许写入 voice_service/、anki_addon/、scripts/ 目录；测试目录只读。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对项目根的文件路径"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "删除一个文件（仅限可写白名单目录内，且非测试目录）。",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_cmd",
            "description": "在项目根目录执行一条命令行指令（cmd 语法），返回退出码与合并输出。不要用来删文件或 git 写操作。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的命令"},
                    "timeout": {"type": "integer", "description": "超时秒数（默认 300）"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_test",
            "description": "用 voice_service/.venv 中的 pytest 运行指定测试文件/目录。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "测试文件或目录，相对项目根"},
                    "extra_args": {"type": "string", "description": "附加 pytest 参数（可选）"},
                    "timeout": {"type": "integer", "description": "超时秒数（默认 300）"},
                },
                "required": ["path"],
            },
        },
    },
]
