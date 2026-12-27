"""T20 用例：三服务守护的按周日志轮转。

被测对象：tools/service_supervisor.py
  - week_tag：ISO 周标记 YYYY-Www（跨年周按 ISO 年归属）；
  - weekly_log_path：{stem}.{YYYY-Www}.log；
  - prune_weekly_logs：每种日志只保留当前周与前一周；更早周文件与旧版无周号
    {stem}.log 被删除；其他服务日志与非周日志不误删；
  - WeeklyLogWriter：写入前检查当前周，跨周自动切换文件并清理旧周（服务不重启）；
  - Supervisor._pipe_output：子进程 stdout 经管道泵线程实时写入周日志。
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MOD_PATH = ROOT / "tools" / "service_supervisor.py"


@pytest.fixture(scope="module")
def supmod():
    spec = importlib.util.spec_from_file_location("service_supervisor_t20", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # dataclass 解析字符串注解时需要按模块名在 sys.modules 中查到本模块
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# ------------------------------ week_tag / 路径 ---------------------------- #
def test_week_tag_iso_and_year_boundary(supmod):
    assert supmod.week_tag(datetime(2026, 12, 27)) == "2026-W52"
    assert supmod.week_tag(datetime(2027, 1, 1)) == "2026-W53"  # ISO 周归属 2026
    assert supmod.week_tag(datetime(2026, 1, 1)) == "2026-W01"
    assert supmod.week_tag(datetime(2025, 12, 29)) == "2026-W01"


def test_weekly_log_path_and_stem(supmod, tmp_path):
    p = supmod.weekly_log_path(tmp_path, "voice_service", datetime(2026, 12, 27))
    assert p == tmp_path / "voice_service.2026-W52.log"
    assert supmod.log_stem("voice_service.log") == "voice_service"
    assert supmod.log_stem("voice_service") == "voice_service"


# --------------------------------- 清理策略 -------------------------------- #
def test_prune_keeps_current_and_previous_week_only(supmod, tmp_path):
    now = datetime(2026, 12, 27)  # 2026-W52
    for stem, tag in (
        ("voice_service", "2026-W50"),
        ("voice_service", "2026-W51"),
        ("voice_service", "2026-W52"),
        ("evoice", "2026-W48"),
        ("voice_service", "2025-W52"),
        ("voice_service", "2026-W52-extra"),
    ):
        (tmp_path / f"{stem}.{tag}.log").write_text("x", encoding="utf-8")
    # 旧版无周号日志 + 非日志文件
    (tmp_path / "voice_service.log").write_text("legacy", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("keep", encoding="utf-8")

    removed = supmod.prune_weekly_logs(tmp_path, "voice_service", now)
    names = {p.name for p in removed}
    assert names == {
        "voice_service.2026-W50.log",
        "voice_service.2025-W52.log",
        "voice_service.log",
    }
    left = {p.name for p in tmp_path.iterdir()}
    assert "voice_service.2026-W51.log" in left
    assert "voice_service.2026-W52.log" in left
    assert "voice_service.2026-W50.log" not in left
    assert "voice_service.log" not in left
    # 其他服务、非周日志、非 log 文件不误删
    assert "evoice.2026-W48.log" in left
    assert "voice_service.2026-W52-extra.log" in left
    assert "notes.txt" in left


def test_prune_cross_year_keeps_previous_iso_week(supmod, tmp_path):
    now = datetime(2027, 1, 1)  # 2026-W53，前一周为 2026-W52
    for tag in ("2026-W51", "2026-W52", "2026-W53"):
        (tmp_path / f"llm.{tag}.log").write_text("x", encoding="utf-8")
    supmod.prune_weekly_logs(tmp_path, "llm", now)
    left = {p.name for p in tmp_path.iterdir()}
    assert left == {"llm.2026-W52.log", "llm.2026-W53.log"}


# ------------------------------- WeeklyLogWriter --------------------------- #
class _Clock:
    def __init__(self, dt: datetime):
        self.dt = dt

    def __call__(self) -> datetime:
        return self.dt


def test_writer_rotates_by_week_without_restart(supmod, tmp_path):
    clock = _Clock(datetime(2026, 12, 20))  # 2026-W51（周日）
    writer = supmod.WeeklyLogWriter(tmp_path, "voice_service", now_fn=clock)
    writer.write(b"week51-line\n")
    f51 = tmp_path / "voice_service.2026-W51.log"
    assert f51.read_text(encoding="utf-8") == "week51-line\n"

    # 跨周到 W52：写入自动切新文件，W51（前一周）保留
    clock.dt = datetime(2026, 12, 21)  # 2026-W52（周一）
    writer.write(b"week52-line\n")
    f52 = tmp_path / "voice_service.2026-W52.log"
    assert f52.read_text(encoding="utf-8") == "week52-line\n"
    assert f51.exists()

    # 同一周继续追加到同一文件
    clock.dt = datetime(2026, 12, 27)
    writer.write(b"week52-line-2\n")
    assert f52.read_text(encoding="utf-8") == "week52-line\nweek52-line-2\n"

    # 再跨到 W53：W51 过期被删，W52（前一周）与 W53 保留
    clock.dt = datetime(2026, 12, 28)
    writer.write(b"week53-line\n")
    f53 = tmp_path / "voice_service.2026-W53.log"
    assert f53.read_text(encoding="utf-8") == "week53-line\n"
    assert f52.exists()
    assert not f51.exists()
    writer.close()


def test_writer_start_cleans_legacy_and_old_weeks(supmod, tmp_path):
    (tmp_path / "evoice.log").write_text("legacy", encoding="utf-8")
    (tmp_path / "evoice.2026-W30.log").write_text("old", encoding="utf-8")
    (tmp_path / "evoice.2026-W51.log").write_text("prev", encoding="utf-8")
    clock = _Clock(datetime(2026, 12, 24))  # 2026-W52
    writer = supmod.WeeklyLogWriter(tmp_path, "evoice", now_fn=clock)
    writer.write(b"hello\n")
    left = {p.name for p in tmp_path.iterdir()}
    assert left == {"evoice.2026-W51.log", "evoice.2026-W52.log"}
    writer.close()


# ----------------------------- 子进程管道落盘 ------------------------------ #
def test_supervisor_pipe_output_writes_weekly_log(supmod, tmp_path, monkeypatch):
    monkeypatch.setattr(supmod, "LOG_DIR", tmp_path)
    spec = supmod.ServiceSpec(
        key="demo",
        name="Demo",
        addr="127.0.0.1:1",
        port=1,
        cmd=[],
        cwd=tmp_path,
        log_name="demo.log",
    )
    sup = supmod.Supervisor([spec])
    state = sup.services[0]
    proc = subprocess.Popen(
        [sys.executable, "-c", "print('line-1'); print('line-2')"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    sup._pipe_output(state, proc)
    assert proc.wait(timeout=15) == 0

    expected = supmod.weekly_log_path(tmp_path, "demo")
    deadline = time.monotonic() + 5.0
    text = ""
    while time.monotonic() < deadline:
        if expected.is_file():
            text = expected.read_text(encoding="utf-8")
            if "line-2" in text:
                break
        time.sleep(0.05)
    assert "line-1" in text and "line-2" in text
    # 仅有当前周与（如存在的）前一周文件，无旧版 demo.log
    assert not (tmp_path / "demo.log").exists()
    sup.close_logs()
