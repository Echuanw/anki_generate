"""T23 用例：反面加载态逐行 append 时间线 + 转写分片进度 (x/x)。

验证三层链路：
  - server /record_stage 上报真实 done_chunks / total_chunks（录音分片转写进度）；
  - back_ui 按 rows/progress 渲染逐行累加 HTML（已完成 ✓ + 静态耗时，进行中
    spinner + 计时 + (x/x)），缺省回落单行兼容旧契约；ui_style 同步对应样式；
  - controller.TaskStore.update_stage_info / TaskManager._apply_stage_probe /
    _render_back_entry 按真实阶段与进度维护时间线，情形 A（模型未就绪 3 行）
    与情形 B（模型已就绪 2 行）均正确，评分完成后一次性切到结果页（无加载行）。
"""
from __future__ import annotations

import json
import threading
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from anki_addon import back_ui, controller, ui_style
from voice_service import config as cfgmod
from voice_service import server

FRONT = '<p>包括<span class="blank"></span></p>'
BACK = '<p>包括<span class="ans">整体规划</span></p>'
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64
SR = 16000


def _llm_json():
    return json.dumps(
        {"results": [{"blank": 1, "verdict": "correct", "reason": "ok"}],
         "summary": "答对 1/1 空", "suggested_button": "easy"},
        ensure_ascii=False,
    )


def _cfg():
    cfg = dict(cfgmod.DEFAULT_CONFIG)
    cfg["llm_timeout"] = 2
    return cfg


# ---------------------------- server 分片进度 ---------------------------- #
class _ProgressEvoice:
    """可控速度的 evoice 替身：每片转写耗时可配，便于观察中间进度。"""

    def __init__(self, delay: float = 0.0, loaded: bool = True):
        self.delay = delay
        self.loaded = loaded
        self.calls = 0

    def model_loaded(self):
        return self.loaded

    def transcribe(self, wav_bytes, on_first_delta=None):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if callable(on_first_delta):
            on_first_delta()
        return "整体规划"


def _progress_app(evoice_client):
    def fake_llm(messages):
        return _llm_json()

    def rec(max_seconds, should_stop=None, on_block=None):
        # 喂 170 秒静音 → 3 个 60s 窗口（55s 步长）：[0,60] [55,115] [110,170]
        if on_block is not None:
            on_block(np.zeros((170 * SR,), dtype=np.float32))
        return WAV

    return TestClient(
        server.create_app(_cfg(), recorder=rec, evoice_client=evoice_client, llm_call=fake_llm)
    )


def test_server_reports_real_chunk_progress():
    """提交期间 /record_stage 上报真实分片进度，结束后仍保留最终 (x/x) 快照。"""
    ev = _ProgressEvoice(delay=0.06, loaded=True)
    client = _progress_app(ev)
    rid = "rid-progress"
    assert client.post("/record_start", json={"request_id": rid}).status_code == 200

    done = threading.Event()
    resp_box = {}

    def _submit():
        resp_box["resp"] = client.post(
            "/record_submit",
            json={"request_id": rid, "front_html": FRONT, "back_html": BACK},
        )
        done.set()

    t = threading.Thread(target=_submit, daemon=True)
    t.start()
    seen = []
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        data = client.get("/record_stage", params={"request_id": rid}).json()
        seen.append((data["done_chunks"], data["total_chunks"]))
        if done.is_set():
            break
        time.sleep(0.01)
    t.join(timeout=8.0)
    assert not t.is_alive(), "提交应在超时前完成"
    assert resp_box["resp"].status_code == 200
    assert all(total == 3 for _, total in seen), f"总分片应恒为 3，实际 {seen}"
    assert any(0 < d < 3 for d, _ in seen), f"应观察到中间进度，实际 {seen}"
    # 判分结束后仍可读到最终 (3/3)
    final = client.get("/record_stage", params={"request_id": rid}).json()
    assert (final["done_chunks"], final["total_chunks"]) == (3, 3)
    assert final["stage"] == "scoring"


def test_server_progress_zero_when_no_recording():
    """无录音时分片进度为 0/0，不误报。"""
    client = _progress_app(_ProgressEvoice(loaded=False))
    data = client.get("/record_stage", params={"request_id": "rid-none"}).json()
    assert data["stage"] == "starting_model"
    assert (data["done_chunks"], data["total_chunks"]) == (0, 0)


# ---------------------------- back_ui 逐行渲染 ---------------------------- #
_ROWS_A = [
    {"stage": "starting_model", "done": True, "elapsed": 2.0},
    {"stage": "transcribing", "done": True, "elapsed": 6.0, "done_chunks": 3, "total_chunks": 3},
    {"stage": "scoring", "done": False, "elapsed": 3.0},
]


def test_render_rows_case_a_done_rows_plus_active_scoring():
    """情形 A：已完成的启动模型/转写行 ✓ + 静态耗时，仅打分行转圈。"""
    html = back_ui.render_box_html("scoring", 3.0, rows=_ROWS_A)
    assert html.count('class="av-stage-row done"') == 2
    assert html.count('class="av-stage-row active"') == 1
    assert html.count('class="av-spinner"') == 1
    assert html.count('class="av-stage-check"') == 2
    assert "启动转写模型中 00:02" in html
    assert "转写中 00:06" in html
    assert '(3/3)' in html and 'class="av-stage-progress"' in html
    assert 'data-elapsed="3.000"' in html
    assert "打分中…" in html
    assert html.startswith('<div id="av-back-box" class="av-box" data-state="scoring">')


def test_render_rows_case_b_transcribing_with_progress():
    """情形 B（模型已就绪）：首行直接转写中 (x/x)，不出现启动模型行。"""
    rows = [{"stage": "transcribing", "done": False, "elapsed": 3.0}]
    html = back_ui.render_box_html("transcribing", 3.0, rows=rows, progress=(2, 3))
    assert "启动转写模型中" not in html
    assert 'class="av-stage-row active"' in html
    assert '(2/3)' in html
    assert 'data-elapsed="3.000"' in html
    assert html.count('class="av-spinner"') == 1


def test_render_rows_progress_overrides_active_transcribing_only():
    """progress 只挂到进行中的 transcribing 行，不影响已完成行。"""
    rows = [
        {"stage": "starting_model", "done": True, "elapsed": 2.0},
        {"stage": "transcribing", "done": False, "elapsed": 4.0},
    ]
    html = back_ui.render_box_html("transcribing", 4.0, rows=rows, progress=(2, 3))
    assert '(2/3)' in html
    assert html.count('class="av-stage-progress"') == 1
    assert 'data-elapsed="4.000"' in html


@pytest.mark.parametrize("done,total,expect", [(-1, 3, False), (4, 3, False), (2, 0, False), ("x", 3, False), (2, 3, True)])
def test_progress_html_guards_bad_values(done, total, expect):
    assert ('class="av-stage-progress"' in back_ui._progress_html(done, total)) is expect


def test_ui_style_has_timeline_selectors():
    style = ui_style.build_ui_style()
    for sel in (".av-stages", ".av-stage-row", ".av-stage-check",
                ".av-stage-progress", ".nightMode .av-stage-check",
                ".nightMode .av-stage-progress"):
        assert sel in style, f"注入样式缺少 {sel}"


# ---------------------------- controller 时间线 ---------------------------- #
class _TimelineClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def start_recording(self, request_id, max_seconds=None):
        return {"ok": True, "discarded": False}

    def submit_recording(self, request_id, front_html, back_html):
        return {"summary": "ok", "results": []}

    def discard_recording(self, request_id):
        return {"ok": True, "discarded": True}

    def record_stage(self, request_id):
        self.calls.append(request_id)
        idx = min(len(self.calls) - 1, len(self.responses) - 1)
        return dict(self.responses[idx])


def test_task_store_update_stage_info_case_a():
    """模型未就绪：starting_model → transcribing (1/3→3/3) → scoring，逐行累加。"""
    store = controller.TaskStore()
    store.set_pending("g", 0)
    assert store.update_stage_info("g", 0, "starting_model", now=10.0) is True
    assert store.update_stage_info("g", 0, "transcribing", 1, 3, now=12.0) is True
    assert store.update_stage_info("g", 0, "transcribing", 2, 3, now=13.0) is True
    assert store.update_stage_info("g", 0, "transcribing", 3, 3, now=14.0) is True
    assert store.update_stage_info("g", 0, "scoring", now=15.0) is True
    entry = store.get("g", 0)
    tl = entry["timeline"]
    assert [r["stage"] for r in tl] == ["starting_model", "transcribing", "scoring"]
    assert [r["done"] for r in tl] == [True, True, False]
    assert tl[0]["elapsed"] == 2.0
    assert (tl[1]["done_chunks"], tl[1]["total_chunks"]) == (3, 3)
    assert entry["progress"] == [3, 3]
    assert back_ui.resolve_display(entry)[0] == "scoring"
    html = controller._render_back_entry(entry)
    assert html.count('class="av-stage-row done"') == 2
    assert html.count('class="av-stage-row active"') == 1
    assert '(3/3)' in html


def test_task_store_update_stage_info_case_b():
    """模型已就绪：首行直接 transcribing (1/2) → scoring，无启动模型行。"""
    store = controller.TaskStore()
    store.set_pending("g", 0)
    assert store.update_stage_info("g", 0, "transcribing", 1, 2, now=5.0) is True
    assert store.update_stage_info("g", 0, "scoring", now=6.0) is True
    html = controller._render_back_entry(store.get("g", 0))
    assert "启动转写模型中" not in html
    assert html.count('class="av-stage-row done"') == 1
    assert '(1/2)' in html
    assert "打分中…" in html


def test_task_store_update_stage_info_no_spurious_change():
    """阶段与进度均未变化时返回 False，避免轮询无谓重绘。"""
    store = controller.TaskStore()
    store.set_pending("g", 0)
    store.update_stage_info("g", 0, "transcribing", 2, 3, now=1.0)
    assert store.update_stage_info("g", 0, "transcribing", 2, 3, now=1.1) is False


def test_apply_stage_probe_writes_timeline_and_progress():
    """TaskManager._apply_stage_probe 解析 done_chunks/total_chunks 并写入时间线。"""
    client = _TimelineClient([
        {"stage": "starting_model", "done_chunks": 0, "total_chunks": 3},
        {"stage": "transcribing", "done_chunks": 1, "total_chunks": 3},
        {"stage": "transcribing", "done_chunks": 2, "total_chunks": 3},
    ])
    tm = controller.TaskManager(client, run_async=False, id_factory=lambda: "rid-tl")
    store = tm.store
    store.set_pending("g", 0)
    tm._apply_stage_probe("g", 0, "rid-tl")
    tm._apply_stage_probe("g", 0, "rid-tl")
    tm._apply_stage_probe("g", 0, "rid-tl")
    entry = store.get("g", 0)
    assert [r["stage"] for r in entry["timeline"]] == ["starting_model", "transcribing"]
    assert entry["timeline"][-1]["done_chunks"] == 2
    assert '(2/3)' in controller._render_back_entry(entry)


def test_ready_result_replaces_loading_rows():
    """评分完成后整体切到「逐空判分」结果页，加载时间线不残留。"""
    store = controller.TaskStore()
    store.set_pending("g", 0)
    store.update_stage_info("g", 0, "starting_model", now=1.0)
    store.update_stage_info("g", 0, "transcribing", 2, 2, now=2.0)
    store.update_stage_info("g", 0, "scoring", now=3.0)
    store.set_ready("g", 0, {"summary": "答对 1/1 空", "suggested_button": "easy", "results": []})
    html = controller._render_back_entry(store.get("g", 0))
    assert 'data-state="result"' in html
    assert "逐空判分" in html
    assert "av-stage-row" not in html
    assert "av-spinner" not in html
