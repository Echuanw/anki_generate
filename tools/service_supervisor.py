"""三服务守护面板：同时启动并守护 本地大模型 / evoice / voice_service。

由桌面的 start_all_service.bat 以项目 .venv 的 python 启动，表现为一个黑窗口：
  - 首屏探测三个服务：已在运行的直接接管（记录 PID，不重启）；未运行的立即拉起；
  - 之后每 --probe-interval 秒（默认 60）HTTP 探测一次；
  - 探测失败 → 状态改为「失败，正在重启」，杀掉旧进程树并重新拉起，
    重启期间每 1 秒快速探测，恢复后状态改回「活跃」；
  - 面板不做每秒刷新：每 --render-interval 秒（默认 60）清屏一次并输出一次完整面板；
  - 关闭黑窗口（点叉 / Ctrl+C / Ctrl+Break）时终止全部三个服务（含进程树）。

子进程输出经管道捕获后由本进程写入 logs/supervisor/{服务名}.{YYYY-Www}.log
（ISO 周标记，例：voice_service.2026-W52.log）；每种日志只保留当前周与前一周
两个文件，跨周自动切换并删除更早的周文件（含旧版无周号的 {服务名}.log），
黑窗口只负责状态面板。
仅使用项目 .venv 已装的 requests；HTTP 探测强制 trust_env=False 绕过系统代理。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

import requests

# --------------------------------------------------------------------------- #
# 路径常量（与现有启动脚本 / 配置保持一致）
# --------------------------------------------------------------------------- #
ROOT = Path(__file__).resolve().parents[1]
LLM_DIR = Path(r"D:\Code\AIModel\strata-public")
LLM_PY = LLM_DIR / "qwen4-runtime" / ".venv" / "Scripts" / "python.exe"
LLM_SCRIPT = LLM_DIR / "qwen4-runtime" / "terminal" / "serve" / "server.py"
LLM_CONFIG = LLM_DIR / "strata-public.json"
LLM_CWD = LLM_DIR / "qwen4-runtime" / "terminal"

EVOICE_DIR = Path(r"D:\Dev_Workspace\evoice")
EVOICE_PY = EVOICE_DIR / ".venv" / "Scripts" / "python.exe"
EVOICE_WHISPER_ROOT = r"D:\Code\OtherModel\huggingface\hub"

VOICE_PY = ROOT / ".venv" / "Scripts" / "python.exe"
VOICE_CFG = ROOT / "config" / "config-voice.json"
LOG_DIR = ROOT / "logs" / "supervisor"

# Windows 下不弹子进程窗口
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# --------------------------------------------------------------------------- #
# 终端颜色 / 宽字符对齐
# --------------------------------------------------------------------------- #
_COLOR = {
    "reset": "\x1b[0m",
    "bold": "\x1b[1m",
    "dim": "\x1b[2m",
    "green": "\x1b[32m",
    "yellow": "\x1b[33m",
    "red": "\x1b[31m",
    "cyan": "\x1b[36m",
    "gray": "\x1b[90m",
}


def _enable_vt() -> None:
    """在 Windows 控制台启用 ANSI 转义（失败静默忽略）。"""
    if os.name != "nt":
        return
    try:
        k32 = ctypes.windll.kernel32
        handle = k32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if k32.GetConsoleMode(handle, ctypes.byref(mode)):
            k32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def _disp_width(text: str) -> int:
    """按终端显示宽度计（CJK 全角字符算 2 列）。"""
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _pad(text: str, width: int) -> str:
    gap = width - _disp_width(text)
    return text + (" " * gap if gap > 0 else "")


# --------------------------------------------------------------------------- #
# 按周轮转日志
#   文件名：logs/supervisor/{stem}.{YYYY-Www}.log（ISO 周，例：voice_service.2026-W52.log）；
#   保留策略：每种日志只保留当前周与前一周共 2 个文件，更早的周文件与旧版无周号
#   的 {stem}.log 在切换/启动时自动删除。
# --------------------------------------------------------------------------- #
_WEEK_FILE_RE = re.compile(r"^(?P<stem>.+)\.(?P<tag>\d{4}-W\d{2})\.log$")


def week_tag(dt: Optional[datetime] = None) -> str:
    """返回 ISO 周标记 YYYY-Www（例：2026-W52；跨年周按 ISO 年归属）。"""
    d = dt or datetime.now()
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def log_stem(log_name: str) -> str:
    """从服务日志配置名（如 ``voice_service.log``）取不含扩展名的词干。"""
    p = Path(log_name)
    return p.stem if p.suffix else str(log_name)


def weekly_log_path(log_dir: Path, stem: str, dt: Optional[datetime] = None) -> Path:
    """返回某周对应的日志文件路径：{log_dir}/{stem}.{YYYY-Www}.log。"""
    return Path(log_dir) / f"{stem}.{week_tag(dt)}.log"


def prune_weekly_logs(
    log_dir: Path, stem: str, dt: Optional[datetime] = None, keep: int = 2
) -> list[Path]:
    """清理该服务的过期日志：只保留最近 keep 个周（默认当前周与前一周）。

    - 删除匹配 ``{stem}.{YYYY-Www}.log`` 且周标记不在保留集合内的文件；
    - 删除旧版无周号文件 ``{stem}.log``；
    - 其它文件（其他服务、非周日志）一律不碰；返回被删除的路径列表。
    """
    d = dt or datetime.now()
    keep_tags = {week_tag(d - timedelta(days=7 * i)) for i in range(max(1, keep))}
    log_dir = Path(log_dir)
    removed: list[Path] = []
    if not log_dir.is_dir():
        return removed
    legacy = log_dir / f"{stem}.log"
    if legacy.is_file():
        try:
            legacy.unlink()
            removed.append(legacy)
        except OSError:
            pass
    for p in sorted(log_dir.glob(f"{stem}.*.log")):
        m = _WEEK_FILE_RE.match(p.name)
        if not m or m.group("stem") != stem:
            continue
        if m.group("tag") in keep_tags:
            continue
        try:
            p.unlink()
            removed.append(p)
        except OSError:
            pass
    return removed


class WeeklyLogWriter:
    """线程安全的按周日志写入器（供子进程 stdout 管道泵线程调用）。

    - write() 每次检查当前时间所属 ISO 周：与上次不同则关闭旧文件、打开新周文件、
      立即清理过期周文件；这样服务跨周连续运行也无需重启即可切到新周文件；
    - 清理在打开新周文件时执行，启动即满足「只保留当前周与前一周」。
    """

    def __init__(self, log_dir: Path, stem: str, now_fn: Callable[[], datetime] = datetime.now) -> None:
        self.log_dir = Path(log_dir)
        self.stem = stem
        self._now = now_fn
        self._lock = threading.Lock()
        self._fh = None
        self._path: Optional[Path] = None
        self._tag: Optional[str] = None

    def _close_locked(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
        self._fh = None
        self._path = None
        self._tag = None

    def _ensure_open_locked(self, now: datetime) -> None:
        tag = week_tag(now)
        if self._fh is not None and self._tag == tag:
            return
        self._close_locked()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        path = weekly_log_path(self.log_dir, self.stem, now)
        self._fh = open(path, "ab")
        self._path = path
        self._tag = tag
        prune_weekly_logs(self.log_dir, self.stem, now)

    def write(self, data: bytes) -> None:
        """写入字节（通常是一行输出）；跨周时自动切换文件并清理旧周。"""
        if not data:
            return
        with self._lock:
            try:
                now = self._now()
                self._ensure_open_locked(now)
                if self._fh is None:
                    return
                self._fh.write(data)
                self._fh.flush()
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()


# --------------------------------------------------------------------------- #
# 服务定义
# --------------------------------------------------------------------------- #
@dataclass
class ServiceSpec:
    key: str
    name: str
    addr: str
    port: int
    cmd: list[str]
    cwd: Path
    log_name: str
    env_extra: dict[str, str] = field(default_factory=dict)
    probe_kind: str = "http"  # "http" | "llm" | "voice"
    url: str = ""


@dataclass
class ServiceState:
    spec: ServiceSpec
    status: str = "starting"  # active | starting | restarting | wait_retry
    proc: Optional[subprocess.Popen] = None
    pid: Optional[int] = None
    adopted: bool = False
    since: float = 0.0
    last_check: float = 0.0  # 上次发起/完成探测的 monotonic 时间
    last_ok_wall: Optional[float] = None  # 最近一次探测成功的本地时间（epoch）
    restarts: int = 0
    next_retry: float = 0.0
    future: Optional[Future] = None
    detail: str = ""
    session: requests.Session = field(default_factory=requests.Session)

    def __post_init__(self) -> None:
        self.session.trust_env = False  # 绕过 HTTP_PROXY / HTTPS_PROXY


# --------------------------------------------------------------------------- #
# 进程 / 端口辅助
# --------------------------------------------------------------------------- #
_NETSTAT_RE = re.compile(
    r"^\s*TCP\s+(\S+):(\d+)\s+\S+\s+LISTENING\s+(\d+)\s*$", re.IGNORECASE
)


def find_listening_pid(port: int) -> Optional[int]:
    """返回本机监听指定端口的 PID；找不到返回 None。"""
    try:
        raw = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        ).stdout or b""
    except Exception:
        return None
    # 中文 Windows 的 netstat 输出是 GBK/mbcs；不用 text=True，避免 PYTHONUTF8 下解码崩
    encoding = "mbcs" if os.name == "nt" else "utf-8"
    out = raw.decode(encoding, errors="ignore")
    for line in out.splitlines():
        m = _NETSTAT_RE.match(line)
        if m and int(m.group(2)) == port:
            pid = int(m.group(3))
            if pid > 0:
                return pid
    return None


def kill_pid_tree(pid: Optional[int]) -> None:
    """taskkill /T /F 杀进程树（venv 启动器会派生子解释器，必须带 /T）。"""
    if not pid:
        return
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 守护核心
# --------------------------------------------------------------------------- #
class Supervisor:
    def __init__(
        self,
        specs: list[ServiceSpec],
        llm_api_key: str = "",
        probe_interval: float = 60.0,
        tick: float = 1.0,
        render_interval: float = 60.0,
        startup_timeout: float = 120.0,
        retry_delay: float = 3.0,
        self_test_seconds: float = 0.0,
    ) -> None:
        self.services = [ServiceState(spec=s) for s in specs]
        self.llm_api_key = llm_api_key
        self.probe_interval = probe_interval
        self.tick = tick
        self.render_interval = render_interval
        self.startup_timeout = startup_timeout
        self.retry_delay = retry_delay
        self.self_test_seconds = self_test_seconds
        self.executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="probe")
        self.events: deque[tuple[str, str]] = deque(maxlen=8)
        self._stop_lock = threading.Lock()
        self._stopped = False
        self._is_tty = sys.stdout.isatty()
        self._started_at = time.monotonic()
        os.makedirs(LOG_DIR, exist_ok=True)
        # 服务词干 -> 按周日志写入器（同一服务重启后继续写入同一周文件）
        self._writers: dict[str, WeeklyLogWriter] = {}

    # ------------------------------ 按周日志 ------------------------------- #
    def _writer_for(self, log_name: str) -> WeeklyLogWriter:
        stem = log_stem(log_name)
        writer = self._writers.get(stem)
        if writer is None:
            writer = WeeklyLogWriter(LOG_DIR, stem)
            self._writers[stem] = writer
        return writer

    def _prepare_logs(self) -> None:
        """启动时按保留策略清理每种服务的过期日志（含旧版无周号日志）。"""
        now = datetime.now()
        for state in self.services:
            stem = log_stem(state.spec.log_name)
            try:
                prune_weekly_logs(LOG_DIR, stem, now)
            except OSError:
                pass

    def close_logs(self) -> None:
        """关闭所有按周日志写入器（退出时调用）。"""
        for writer in self._writers.values():
            try:
                writer.close()
            except OSError:
                pass

    def _pipe_output(self, state: ServiceState, proc: subprocess.Popen) -> None:
        """后台线程逐行泵取子进程输出，交由按周写入器落盘（跨周自动切文件）。"""
        stream = proc.stdout
        if stream is None:
            return
        writer = self._writer_for(state.spec.log_name)

        def _pump() -> None:
            try:
                for line in iter(stream.readline, b""):
                    if line:
                        writer.write(line)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    stream.close()
                except OSError:
                    pass

        threading.Thread(
            target=_pump, name=f"log-{state.spec.key}", daemon=True
        ).start()

    # ------------------------------ 事件记录 ------------------------------ #
    def _event(self, text: str) -> None:
        self.events.append((datetime.now().strftime("%H:%M:%S"), text))

    # ------------------------------- 探测 ---------------------------------- #
    def _probe(self, state: ServiceState) -> bool:
        s = state.spec
        url = s.url
        headers = {}
        try:
            if s.probe_kind == "llm":
                if self.llm_api_key:
                    headers["Authorization"] = f"Bearer {self.llm_api_key}"
                resp = state.session.get(url, headers=headers, timeout=5)
                return resp.status_code == 200
            if s.probe_kind == "evoice":
                resp = state.session.get(url, timeout=3)
                return resp.status_code < 500
            if s.probe_kind == "voice":
                # /health 会串联探测 evoice 与 LLM（实测约 4~6s），超时给足
                resp = state.session.get(url, timeout=20)
                return resp.status_code == 200
            resp = state.session.get(url, timeout=3)
            return resp.status_code < 500
        except (requests.RequestException, OSError):
            return False

    # ------------------------------ 启停动作 ------------------------------- #
    def _start(self, state: ServiceState, *, restart: bool) -> bool:
        s = state.spec
        # 清理端口上可能残留的旧实例（仅在探测失败后才会进入这里）
        self._kill_all_of(state)
        env = os.environ.copy()
        env.update(s.env_extra)
        env.setdefault("PYTHONUNBUFFERED", "1")  # 子进程输出经管道实时进入周日志
        try:
            self._writer_for(s.log_name).write(
                f"\n===== [{datetime.now():%Y-%m-%d %H:%M:%S}] start {s.key} =====\n".encode(
                    "utf-8"
                )
            )
            proc = subprocess.Popen(
                s.cmd,
                cwd=str(s.cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            self._pipe_output(state, proc)
        except Exception as exc:  # noqa: BLE001
            state.status = "wait_retry"
            state.since = time.monotonic()
            state.next_retry = time.monotonic() + self.retry_delay
            state.detail = f"启动失败：{exc}"
            self._event(f"{s.name} 启动失败：{exc}")
            return False

        state.proc = proc
        state.pid = proc.pid
        state.adopted = False
        state.status = "restarting" if restart else "starting"
        state.since = time.monotonic()
        state.last_check = time.monotonic() - self.tick  # 下一 tick 立即探测
        state.detail = ""
        if restart:
            state.restarts += 1
            self._event(f"{s.name} 已重新拉起（第 {state.restarts} 次），等待就绪…")
        else:
            self._event(f"{s.name} 启动中…")
        return True

    def _kill_all_of(self, state: ServiceState) -> None:
        """终止该服务关联的全部进程（启动器树、上次 PID、端口占用者）。"""
        pids: list[int] = []
        if state.proc is not None:
            pids.append(state.proc.pid)
        if state.pid:
            pids.append(state.pid)
        owner = find_listening_pid(state.spec.port)
        if owner:
            pids.append(owner)
        for pid in dict.fromkeys(pids):
            kill_pid_tree(pid)
        if pids:
            time.sleep(0.2)
            owner = find_listening_pid(state.spec.port)
            if owner and owner not in pids:
                kill_pid_tree(owner)
        state.proc = None
        state.pid = None

    def stop_all(self) -> None:
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
        for state in self.services:
            self._kill_all_of(state)
        self.close_logs()

    # ---------------------------- 启动期初始化 ----------------------------- #
    def boot(self) -> None:
        self._prepare_logs()
        self._event("正在检查三个服务状态…")
        for state in self.services:
            s = state.spec
            if self._probe(state):
                pid = find_listening_pid(s.port)
                state.adopted = True
                state.pid = pid
                state.status = "active"
                state.last_check = time.monotonic()
                state.last_ok_wall = time.time()
                state.since = time.monotonic()
                self._event(f"{s.name} 已在运行，直接接管（PID {pid}）")
            else:
                self._start(state, restart=False)

    # ------------------------------ 状态迁移 ------------------------------- #
    def _on_probe_result(self, state: ServiceState, ok: bool) -> None:
        now = time.monotonic()
        s = state.spec
        state.last_check = now
        if ok:
            if state.status != "active":
                owner = find_listening_pid(s.port)
                if owner:
                    state.pid = owner
                self._event(f"{s.name} 已恢复活跃")
            state.status = "active"
            state.last_ok_wall = time.time()
            state.detail = ""
            return

        if state.status == "active":
            # 原本活跃 → 掉线：标记失败并重启
            self._event(f"{s.name} 探测失败，正在重启…")
            state.detail = "探测无响应"
            self._start(state, restart=True)
            return

        # starting / restarting 状态下探测仍未成功
        proc_dead = state.proc is not None and state.proc.poll() is not None
        timed_out = (now - state.since) > self.startup_timeout
        if proc_dead or timed_out:
            reason = "进程已退出" if proc_dead else "启动超时"
            self._event(f"{s.name} {reason}，稍后重试")
            state.detail = f"{reason}，等待重试"
            self._kill_all_of(state)
            state.status = "wait_retry"
            state.since = now
            state.next_retry = now + self.retry_delay

    # ------------------------------- 主循环 -------------------------------- #
    def run(self) -> None:
        self.boot()
        self.render()  # 启动后立即清屏输出首屏
        last_render = time.monotonic()
        try:
            while True:
                now = time.monotonic()
                if self.self_test_seconds and (now - self._started_at) >= self.self_test_seconds:
                    break

                # 1) 收取异步探测结果
                for state in self.services:
                    fut = state.future
                    if fut is not None and fut.done():
                        state.future = None
                        try:
                            ok = bool(fut.result())
                        except Exception:  # noqa: BLE001
                            ok = False
                        self._on_probe_result(state, ok)

                # 2) 派发到期的探测 / 重试
                for state in self.services:
                    if state.future is not None:
                        continue
                    now = time.monotonic()
                    if state.status == "active":
                        if (now - state.last_check) >= self.probe_interval:
                            state.future = self.executor.submit(self._probe, state)
                    elif state.status in ("starting", "restarting"):
                        if (now - state.last_check) >= min(1.0, self.probe_interval):
                            state.future = self.executor.submit(self._probe, state)
                    elif state.status == "wait_retry":
                        if now >= state.next_retry:
                            self._start(state, restart=True)

                # 3) 渲染面板：按渲染节奏（默认每 60 秒）清屏并输出一次
                now = time.monotonic()
                if now - last_render >= self.render_interval:
                    self.render()
                    last_render = now

                time.sleep(max(0.05, self.tick))
        finally:
            self.stop_all()
            self.executor.shutdown(wait=False)

    # ------------------------------- 渲染 ---------------------------------- #
    def render(self) -> None:
        c = _COLOR if self._is_tty else {k: "" for k in _COLOR}
        lines: list[str] = []
        bar = "=" * 78
        lines.append(c["cyan"] + bar + c["reset"])
        lines.append(
            f"  {c['bold']}三服务守护面板{c['reset']}  "
            f"(LLM / Evoice / VoiceService)"
            f"{'':>4}  {datetime.now():%Y-%m-%d %H:%M:%S}"
        )
        lines.append(c["cyan"] + bar + c["reset"])
        lines.append("")
        for idx, state in enumerate(self.services, start=1):
            s = state.spec
            if state.status == "active":
                st = c["green"] + "● 活跃" + c["reset"]
            elif state.status == "starting":
                st = c["yellow"] + "◐ 启动中…" + c["reset"]
            elif state.status == "restarting":
                st = c["red"] + "✗ 失败，正在重启…" + c["reset"]
            else:
                st = c["red"] + "✗ 启动失败，稍后重试" + c["reset"]
            ok_at = (
                datetime.fromtimestamp(state.last_ok_wall).strftime("%H:%M:%S")
                if state.last_ok_wall
                else "--:--:--"
            )
            pid = str(state.pid) if state.pid else "—"
            tag = "  [已有实例]" if state.adopted and state.status == "active" else ""
            lines.append(
                f"  {idx}. {c['bold']}{_pad(s.name, 18)}{c['reset']}"
                f"{_pad(s.addr, 20)} {st}{tag}"
            )
            extra = f"     PID: {pid:<8} 最近探测: {ok_at}   自动重启: {state.restarts} 次"
            if state.detail:
                extra += f"   备注: {state.detail}"
            lines.append(c["gray"] + extra + c["reset"])
            lines.append("")

        lines.append(c["gray"] + "-" * 78 + c["reset"])
        lines.append(
            f"  面板刷新：每 {self.render_interval:g} 秒清屏输出一次；"
            f"探测间隔：每 {self.probe_interval:g} 秒一次"
        )
        lines.append("  服务失联时自动重启，重启期间每 1 秒复检")
        lines.append("  关闭本窗口（点叉 / Ctrl+C / Ctrl+Break）将同时停止以上三个服务")
        lines.append(
            f"  日志目录：{LOG_DIR}（按周分文件，每种保留当前周与前一周共 2 份）"
        )
        if self.events:
            lines.append("")
            lines.append(c["gray"] + "  最近事件：" + c["reset"])
            for ts, text in list(self.events)[-5:]:
                lines.append(f"    [{ts}] {text}")

        if self._is_tty:
            out = "\x1b[H\x1b[2J" + "\n".join(lines) + "\n"
            sys.stdout.write(out)
        else:
            sys.stdout.write("\n".join(lines) + "\n\n")
        sys.stdout.flush()


# --------------------------------------------------------------------------- #
# 配置组装 / 入口
# --------------------------------------------------------------------------- #
def load_llm_api_key() -> str:
    try:
        data = json.loads(VOICE_CFG.read_text(encoding="utf-8"))
        return str(data.get("llm_api_key") or "")
    except Exception:
        return ""


def build_specs() -> list[ServiceSpec]:
    return [
        ServiceSpec(
            key="llm",
            name="本地大模型",
            addr="127.0.0.1:8080",
            port=8080,
            cmd=[
                str(LLM_PY),
                str(LLM_SCRIPT),
                "--engine",
                "strata",
                "--config",
                str(LLM_CONFIG),
                "--port",
                "8080",
            ],
            cwd=LLM_CWD,
            log_name="llm.log",
            probe_kind="llm",
            url="http://127.0.0.1:8080/v1/models",
        ),
        ServiceSpec(
            key="evoice",
            name="Evoice 转写服务",
            addr="127.0.0.1:18000",
            port=18000,
            cmd=[str(EVOICE_PY), "-m", "evoice.api"],
            cwd=EVOICE_DIR,
            log_name="evoice.log",
            env_extra={
                "HF_ENDPOINT": "https://hf-mirror.com",
                "WHISPER_DOWNLOAD_ROOT": EVOICE_WHISPER_ROOT,
            },
            probe_kind="evoice",
            url="http://127.0.0.1:18000/",
        ),
        # ServiceSpec(
        #     key="voice_service",
        #     name="Anki 集成服务",
        #     addr="127.0.0.1:18765",
        #     port=18765,
        #     cmd=[str(VOICE_PY), "-m", "voice_service.server"],
        #     cwd=ROOT,
        #     log_name="voice_service.log",
        #     env_extra={"PYTHONPATH": str(ROOT / "src")},
        #     probe_kind="voice",
        #     url="http://127.0.0.1:18765/health",
        # ),
    ]


def _install_console_close_handler(supervisor: Supervisor) -> None:
    """点叉（CTRL_CLOSE_EVENT）等情况下先清理再退出。"""
    if os.name != "nt":
        return

    HANDLER = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)

    def _handler(evt: int) -> int:
        # 0 = CTRL_C（交给 Python KeyboardInterrupt）
        # 1 = CTRL_BREAK, 2 = CTRL_CLOSE, 5 = LOGOFF, 6 = SHUTDOWN
        if evt == 0:
            return 0
        supervisor.stop_all()
        os._exit(0)

    cb = HANDLER(_handler)
    ctypes.windll.kernel32.SetConsoleCtrlHandler(cb, True)
    # 保持回调引用，防止被 GC
    supervisor._console_cb = cb  # type: ignore[attr-defined]


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="三服务守护面板")
    parser.add_argument("--probe-interval", type=float, default=60.0)
    parser.add_argument("--render-interval", type=float, default=60.0)
    parser.add_argument("--tick", type=float, default=1.0)
    parser.add_argument("--startup-timeout", type=float, default=120.0)
    parser.add_argument("--retry-delay", type=float, default=3.0)
    parser.add_argument("--self-test-seconds", type=float, default=0.0)
    args = parser.parse_args(argv)

    _enable_vt()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    sup = Supervisor(
        build_specs(),
        llm_api_key=load_llm_api_key(),
        probe_interval=args.probe_interval,
        tick=args.tick,
        render_interval=args.render_interval,
        startup_timeout=args.startup_timeout,
        retry_delay=args.retry_delay,
        self_test_seconds=args.self_test_seconds,
    )
    _install_console_close_handler(sup)

    def _on_break(signum, frame):  # noqa: ARG001
        raise KeyboardInterrupt

    for sig_name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_break)
            except Exception:
                pass

    try:
        sup.run()
    except KeyboardInterrupt:
        pass
    finally:
        sup.stop_all()
    if sup._is_tty:
        print("\n已停止全部服务。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
