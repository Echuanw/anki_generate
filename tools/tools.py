"""执行宿主沙箱工具集（P0）。

为本地大模型提供白名单工具：read_file / write_file / delete_file / run_cmd / run_test。
约束：
  - 文件工具仅允许操作项目根目录内路径；
  - 写入/删除仅允许白名单目录（src/voice_service、src/anki_addon、scripts），
    且禁止触碰 src/voice_service/config.json（本地真实口令配置，只读）；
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

# 允许写入/删除的相对路径前缀（白名单，相对项目根，统一小写）
WRITE_PREFIXES = ("src/voice_service", "src/anki_addon", "scripts")
# 即使在白名单目录内也禁止写入的路径前缀（相对项目根，统一小写比较）
READONLY_PREFIXES = ("src/voice_service/config.json",)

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
    if not any(rel == prefix or rel.startswith(prefix + "/") for prefix in WRITE_PREFIXES):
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
    header = (
        f"[read_file] {_rel(p)} (共 {len(lines)} 行，显示 {start}-{min(end, len(lines))})\n"
        "提示：修改本文件请用 edit_file(path, old_text, new_text)；old_text 可直接复制下方片段，行号前缀会自动忽略。\n"
    )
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


_LINENO_PREFIX = re.compile(r"^\s*\d+\| ?", re.M)


def _strip_lineno_prefix(text: str) -> str:
    """若文本每一非空行都带 read_file 的行号前缀（如 '  12| code'），自动剥离。"""
    lines = text.split("\n")
    nonempty = [ln for ln in lines if ln.strip()]
    if not nonempty:
        return text
    if not all(_LINENO_PREFIX.match(ln) for ln in nonempty):
        return text
    return "\n".join(_LINENO_PREFIX.sub("", ln) for ln in lines)


def edit_file(path: str, old_text: str, new_text: str) -> str:
    """局部替换文件内容：old_text 必须在文件中唯一匹配，否则报错要求补充上下文。

    old_text 允许直接复制 read_file 的输出片段（带 "NNN| " 行号前缀时会自动剥离）。
    """
    if not isinstance(old_text, str) or not old_text:
        raise ToolError("old_text 不能为空")
    if not isinstance(new_text, str):
        raise ToolError("new_text 必须为字符串")
    p = _norm(path)
    _check_writable(p)
    if not p.is_file():
        raise ToolError(f"文件不存在: {_rel(p)}（新建文件请用 write_file）")
    is_bat = p.suffix.lower() in (".bat", ".cmd")
    raw = p.read_bytes()
    if is_bat:
        try:
            text = raw.decode("gbk").replace("\r\n", "\n")
        except UnicodeDecodeError as exc:
            raise ToolError(f"批处理文件解码失败: {exc}") from exc
    else:
        try:
            text = raw.decode("utf-8").replace("\r\n", "\n")
        except UnicodeDecodeError as exc:
            raise ToolError(f"文件不是 UTF-8 文本: {_rel(p)}") from exc
    old_n = _strip_lineno_prefix(old_text.replace("\r\n", "\n"))
    new_n = new_text.replace("\r\n", "\n")
    count = text.count(old_n)
    if count == 0:
        stripped = old_n.strip("\n")
        if stripped and stripped != old_n and text.count(stripped) == 1:
            raise ToolError("old_text 首尾换行不匹配：文件里能唯一匹配到去掉首尾换行后的文本，请调整 old_text 的首尾换行")
        raise ToolError("未找到 old_text：请按 read_file 带行号的原样文本核对（注意缩进、标点与换行）")
    if count > 1:
        raise ToolError(f"old_text 在文件中匹配到 {count} 处，不唯一：请补充更多上下文行使其唯一")
    idx = text.index(old_n)
    line_no = text[:idx].count("\n") + 1
    updated = text[:idx] + new_n + text[idx + len(old_n):]
    if is_bat:
        try:
            data = updated.replace("\n", "\r\n").encode("gbk")
        except UnicodeEncodeError as exc:
            raise ToolError(f"批处理脚本只能使用 GBK 可编码的字符: {exc}") from exc
        p.write_bytes(data)
    else:
        p.write_bytes(updated.encode("utf-8"))
    return (
        f"[edit_file] 已修改 {_rel(p)}（第 {line_no} 行起，"
        f"旧 {old_n.count(chr(10)) + 1} 行 -> 新 {new_n.count(chr(10)) + 1} 行）"
    )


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
    # 禁止用 shell 读源码（编码/截断/乱码不可控），必须用 read_file
    if re.search(r"\b(get-content|gc|type|readalltext)\b", low) and re.search(
        r"(?:(?:src[\\/])?(?:anki_addon|voice_service)|scripts)[\\/][^\s\"']*\.(py|json|bat|txt|md)", low
    ):
        raise ToolError(
            "禁止用命令行读项目文件（输出会有编码问题）；请改用 read_file 工具（可传 start_line/end_line 分区间读取）"
        )
    # 非 uv 的裸 pip install 拦截
    for m in re.finditer(r"\bpip3?\s+install\b", low):
        prefix = low[max(0, m.start() - 8) : m.start()]
        if "uv " not in prefix:
            raise ToolError("禁止全局 pip install，请使用 `uv pip install` 并指定 .venv-voice")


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
            "PYTHONPATH": str(ROOT / "src"),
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
    cand = ROOT / ".venv-voice" / "Scripts" / "python.exe"
    if cand.is_file():
        return str(cand)
    return sys.executable


def run_test(path: str = "tests/voice", extra_args: str = "", timeout: int = 300) -> str:
    """运行 pytest（默认使用项目根 .venv-voice 解释器）。"""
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
        "edit_file": edit_file,
        "delete_file": delete_file,
        "run_cmd": run_cmd,
        "run_test": run_test,
    }
    ok = False
    result = ""
    try:
        if name not in handlers:
            raise ToolError(f"未知工具: {name}")
        result = handlers[name](**(args or {}))
        ok = True
        return result
    except TypeError as exc:
        result = f"[工具参数错误] {name}: {exc}"
        return result
    except ToolError as exc:
        result = f"[工具拒绝/失败] {exc}"
        return result
    except Exception as exc:  # noqa: BLE001
        result = f"[工具异常] {name}: {type(exc).__name__}: {exc}"
        return result
    finally:
        _audit(name, args or {}, len(result), ok)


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
            "description": "创建新文件或整体覆盖写入。仅用于新建文件；修改已有文件请用 edit_file，不要用它覆盖已有文件。仅允许写入 src/voice_service/、src/anki_addon/、scripts/ 目录；tests/ 只读。",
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
            "name": "edit_file",
            "description": "修改已有文件：把 old_text 替换为 new_text（局部编辑的首选工具）。old_text 必须在文件里唯一匹配（含完整缩进与换行）；不唯一或匹配不到会报错，此时补充上下文行重试。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对项目根的文件路径"},
                    "old_text": {"type": "string", "description": "要被替换的原文片段（必须与文件内容完全一致且唯一）"},
                    "new_text": {"type": "string", "description": "替换后的新文本"},
                },
                "required": ["path", "old_text", "new_text"],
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
            "description": "用项目根 .venv-voice 中的 pytest 运行指定测试文件/目录（测试用例位于 tests/voice/）。",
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
