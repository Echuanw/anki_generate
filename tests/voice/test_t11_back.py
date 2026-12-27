"""T11 用例：反面判分盒子与加载态（F7）。

被测模块：anki_addon/back_ui.py（纯 HTML/文本渲染，可脱离 Anki 单测）+ controller.py 的反面注入
契约（back_ui）：
  - 阶段状态集合：LOADING_STATES = ("checking", "starting_model", "transcribing", "scoring")
  - format_timer(elapsed: float) -> str：mm:ss（向下取整，负数按 0）
  - verdict_class(verdict: str) -> str：correct→"av-correct"，partial→"av-partial"，wrong→"av-wrong"，其它→"av-unknown"
  - verdict_label(verdict: str) -> str：correct→"正确"，partial→"部分正确"，wrong→"错误"
  - render_back_state(state: str, elapsed: float = 0.0, result: dict | None = None, error: str = "") -> dict
        键：state / text / spinner(bool) / led / html
        * checking：text "检查结果…"，spinner True，led "blue"
        * starting_model：text "启动转写模型中… {mm:ss}"，spinner True，led "blue"
        * transcribing：text "转写中… {mm:ss}"，spinner True，led "blue"
        * scoring：text "打分中… {mm:ss}"，spinner True，led "blue"
        * result：text "判分完成"，spinner False，led "green"
        * degraded：text "LLM 不可用，已降级"，spinner False
        * error：按错误来源区分主文案（error 可传 dict {"code","message"} 或 str 附注），spinner False，led "red"
            - code == "SERVICE_UNAVAILABLE" → 主文案「判分服务未启动，请先运行 scripts\\voice_start_service.bat」
            - code == "AUTH_FAILED"         → 主文案「evoice 口令失效，请检查本地口令配置」
            - code == "RECORD_FAILED"       → 主文案「录音失败，请检查麦克风设备」，message 非空时附在括号里
            - 其它 code / 未知 / 空           → 主文案「转写失败，请检查口令或服务」，message 非空时附在括号里
            - error 为裸字符串时保持旧行为：通用主文案后附括号注记
        * no_record：text "未录音，本次不判分"，spinner False，led "gray"（中性灰、不转圈）
        * html 为对应 `render_box_html(...)` 的返回值；result/degraded 需有 result dict。
        非法 state 抛 ValueError。
  - render_box_html(state, elapsed=0.0, result=None, error="") -> str
        * 单一盒子：必须恰好包含一次 'id="av-back-box"'，根元素为
          `<div id="av-back-box" class="av-box" data-state="{state}">...</div>`（加载态与结果态用同一容器，只换内部内容）；
        * 加载态内部含 class="av-spinner" 的转圈元素 + 阶段文案 + 计时；
        * 结果态内部含：
            - 标题「逐空判分」（class="av-head-title"）；不显示识别原文（无 av-transcript，不含 transcript）
            - 只展示判定非 correct 的空（class 含 "av-item" 与 verdict_class(verdict)）：第 n 空、标准答案、
              判定标签（verdict_label）、理由 reason；verdict == "correct" 的空整行不显示
            - 总体结论（class="av-summary"）显示 result["summary"]
            - 建议评分：含「建议评分」字样与 suggested_button（again→重来，good→良好，easy→容易）
            - degraded=True 时额外含「LLM 不可用，已降级」
            - 全部空都 correct 时：无 av-item 行，仅总体结论 + 建议评分
        * error 态内部显示与 render_back_state 相同的主文案（按 code 区分，见上）
        * no_record 态内部显示「未录音，本次不判分」：中性灰文案（color 为灰），不含 spinner/加载动画
        * 所有动态文本必须 HTML 转义（如 summary / expected / reason 含 `<script>` 不得出现原样标签）
        * 所有加载态 HTML 中必须含 class="av-spinner"
  - resolve_display(entry: dict | None) -> tuple[str, dict | None]：把 controller.TaskStore 的条目映射为 (state, result)
        * None → ("no_record", None)（未录音直接翻面：不调服务、中性提示、绝不无限转圈）
        * {"status": "pending"} → ("starting_model", None)
        * {"status": "ready", "result": r} → ("degraded", r) if r.get("degraded") else ("result", r)
        * {"status": "failed", "code": c, "message": m} → ("error", {"code": c 或 "ERROR", "message": m 或 ""})
          （保留失败原因供文案区分：服务未启动 / 口令失效 / 其它；不无限转圈）
controller.py（反面注入逻辑，Anki 内验证为主，测试只验证消息路由不变）：
  - on_show_answer(card) 若 aqt 可用：读 extract_card_context(card) 的 (guid, ord)，从 TaskManager 的 store
    取条目，调用 back_ui.resolve_display 得到 (state,result)，通过 mw.reviewer.web.eval 注入/更新 #av-back-box
    （幂等替换 innerHTML，绝不产生第二个盒子）；aqt 不可用时静默安全返回。
  - handle_js_message 保持 T9 行为（未知 av:* 仍返回 handled=True），可新增 "av:back_refresh" 返回当前盒子文案。
"""
from __future__ import annotations

import threading

import pytest

from anki_addon import back_ui

RESULT = {
    "transcript": "包括整体规划还有整体空制",
    "results": [
        {"blank": 1, "expected": "整体规划", "verdict": "correct", "reason": "与标准答案一致"},
        {"blank": 2, "expected": "整体控制", "verdict": "partial", "reason": "仅覆盖部分"},
        {"blank": 3, "expected": "需求规格", "verdict": "wrong", "reason": "概念错误"},
    ],
    "summary": "答对 1/3 空，整体掌握不足。",
    "suggested_button": "again",
    "degraded": False,
}

RESULT_DEGRADED = dict(RESULT, degraded=True)


def _count_box(html: str) -> int:
    return html.count('id="av-back-box"')


def test_format_timer():
    assert back_ui.format_timer(0) == "00:00"
    assert back_ui.format_timer(7.9) == "00:07"
    assert back_ui.format_timer(65) == "01:05"
    assert back_ui.format_timer(-3) == "00:00"


def test_verdict_helpers():
    assert back_ui.verdict_class("correct") == "av-correct"
    assert back_ui.verdict_class("partial") == "av-partial"
    assert back_ui.verdict_class("wrong") == "av-wrong"
    assert back_ui.verdict_class("???") == "av-unknown"
    assert back_ui.verdict_label("correct") == "正确"
    assert back_ui.verdict_label("partial") == "部分正确"
    assert back_ui.verdict_label("wrong") == "错误"


@pytest.mark.parametrize(
    "state,elapsed,expect_text",
    [
        ("checking", 0, "检查结果…"),
        ("starting_model", 2.4, "启动转写模型中… 00:02"),
        ("transcribing", 4.9, "转写中… 00:04"),
        ("scoring", 1.0, "打分中… 00:01"),
    ],
)
def test_loading_states_text_and_spinner(state, elapsed, expect_text):
    r = back_ui.render_back_state(state, elapsed)
    assert r["state"] == state
    assert r["spinner"] is True
    assert r["led"] == "blue"
    assert expect_text in r["text"]
    assert 'id="av-back-box"' in r["html"]
    assert "av-spinner" in r["html"]
    assert expect_text.split("…")[0] in r["html"]
    assert _count_box(r["html"]) == 1


def test_loading_html_has_tick_span_for_timed_states():
    """非 checking 的加载态：计时放入独立 .av-stage-timer（带 data-elapsed），供 JS 每秒刷新。"""
    for state in ("starting_model", "transcribing", "scoring"):
        html = back_ui.render_box_html(state, 4.9)
        assert 'class="av-stage-timer"' in html, f"{state} 应包含可刷新的计时 span"
        assert 'data-elapsed="4.900"' in html
        assert ">00:04</span>" in html
    checking = back_ui.render_box_html("checking", 0)
    assert "av-stage-timer" not in checking, "checking 阶段不显示计时"


def test_back_tick_script_refreshes_timer_and_cleans_up():
    js = back_ui.build_back_tick_script()
    assert "av-stage-timer" in js
    assert "data-elapsed" in js
    assert "setInterval" in js and "clearInterval" in js
    assert "__avBackTimer" in js
    for state in ("starting_model", "transcribing", "scoring"):
        assert state in js


def test_result_state_contents():
    r = back_ui.render_back_state("result", 0, result=RESULT)
    assert r["state"] == "result"
    assert r["spinner"] is False
    assert r["led"] == "green"
    html = r["html"]
    assert _count_box(html) == 1
    assert "av-spinner" not in html, "结果态不应再显示 loading spinner"
    assert "逐空判分" in html
    # 不显示识别原文
    assert "包括整体规划还有整体空制" not in html, "不应显示识别原文"
    assert "av-transcript" not in html and "识别文本" not in html
    # 只显示部分正确 / 错误的空；正确的空整行不显示
    assert "整体控制" in html and "需求规格" in html
    assert "av-partial" in html and "av-wrong" in html
    assert "av-correct" not in html, "正确的空不应出现在判分盒里"
    assert "整体规划" not in html and "与标准答案一致" not in html
    assert "部分正确" in html and "错误" in html
    assert "答对 1/3 空" in html
    assert "建议评分" in html
    assert "LLM 不可用，已降级" not in html


def test_result_state_all_correct_shows_only_summary_and_suggested():
    all_ok = dict(
        RESULT,
        results=[
            {"blank": 1, "expected": "整体规划", "verdict": "correct", "reason": "一致"},
            {"blank": 2, "expected": "整体控制", "verdict": "correct", "reason": "一致"},
        ],
        summary="答对 2/2 空，全部正确。",
        suggested_button="easy",
    )
    html = back_ui.render_box_html("result", 0, result=all_ok)
    assert "av-item" not in html, "全部正确时不应有逐空行"
    assert "答对 2/2 空" in html
    assert "建议评分" in html and "容易" in html
    assert "逐空判分" in html


def test_degraded_state_has_marker():
    r = back_ui.render_back_state("degraded", 0, result=RESULT_DEGRADED)
    assert r["state"] == "degraded"
    assert r["spinner"] is False
    assert "LLM 不可用，已降级" in r["text"]
    assert "LLM 不可用，已降级" in r["html"]
    assert _count_box(r["html"]) == 1


def test_error_state_text():
    # 裸字符串 error 保持旧行为：通用主文案 + 括号附注
    r = back_ui.render_back_state("error", 0, error="连接超时")
    assert r["spinner"] is False
    assert r["led"] == "red"
    assert "转写失败，请检查口令或服务" in r["text"]
    assert "连接超时" in r["text"]
    assert "转写失败，请检查口令或服务" in r["html"]
    assert "av-spinner" not in r["html"]
    assert _count_box(r["html"]) == 1


def test_error_state_escapes_dynamic_message_html():
    """error 的 message 属于动态文本：注入 HTML 时必须转义。"""
    err = {"code": "TRANSCRIBE_FAILED", "message": '<script>alert("x")</script>'}
    r = back_ui.render_back_state("error", 0, error=err)
    assert "<script>alert" not in r["html"]
    assert "&lt;script&gt;" in r["html"]
    assert _count_box(r["html"]) == 1


def test_error_state_distinguishes_service_unavailable():
    err = {"code": "SERVICE_UNAVAILABLE", "message": "判分服务不可用: Connection refused"}
    r = back_ui.render_back_state("error", 0, error=err)
    assert r["state"] == "error" and r["spinner"] is False and r["led"] == "red"
    assert "判分服务未启动，请先运行 scripts\\voice_start_service.bat" in r["text"]
    assert "转写失败" not in r["text"]
    html = r["html"]
    assert "判分服务未启动，请先运行 scripts\\voice_start_service.bat" in html
    assert "av-spinner" not in html
    assert _count_box(html) == 1


def test_error_state_distinguishes_auth_failed():
    err = {"code": "AUTH_FAILED", "message": "口令错误"}
    r = back_ui.render_back_state("error", 0, error=err)
    assert "evoice 口令失效，请检查本地口令配置" in r["text"]
    assert "转写失败" not in r["text"]
    assert "evoice 口令失效，请检查本地口令配置" in r["html"]
    assert _count_box(r["html"]) == 1


def test_error_state_distinguishes_record_failed():
    err = {
        "code": "RECORD_FAILED",
        "message": "录音设备打开/读取失败: Stream is stopped [PaErrorCode -9983]",
    }
    r = back_ui.render_back_state("error", 0, error=err)
    assert "录音失败，请检查麦克风设备" in r["text"]
    assert "转写失败" not in r["text"]
    assert "Stream is stopped" in r["text"]
    assert "录音失败，请检查麦克风设备" in r["html"]
    assert _count_box(r["html"]) == 1

    r2 = back_ui.render_back_state("error", 0, error={"code": "RECORD_FAILED", "message": ""})
    assert r2["text"] == "录音失败，请检查麦克风设备"


@pytest.mark.parametrize(
    "err",
    [
        {"code": "TRANSCRIBE_FAILED", "message": "转写服务返回错误"},
        {"code": "ERROR", "message": "HTTP 500"},
        {"code": "WHATEVER", "message": ""},
        {},
    ],
)
def test_error_state_generic_code_keeps_generic_text(err):
    r = back_ui.render_back_state("error", 0, error=err)
    assert "转写失败，请检查口令或服务" in r["text"]
    assert "转写失败，请检查口令或服务" in r["html"]
    msg = err.get("message") or ""
    if msg:
        assert msg in r["text"]
    assert _count_box(r["html"]) == 1


def test_loading_and_result_use_same_single_container():
    loading_html = back_ui.render_back_state("transcribing", 3.0)["html"]
    result_html = back_ui.render_back_state("result", 0, result=RESULT)["html"]
    assert _count_box(loading_html) == 1
    assert _count_box(result_html) == 1
    assert 'data-state="transcribing"' in loading_html
    assert 'data-state="result"' in result_html


def test_html_escaping_prevents_injection():
    evil = dict(
        RESULT,
        transcript='<script>alert("x")</script>',
        summary='<img src=x onerror=alert(1)>',
        results=[
            {"blank": 1, "expected": "<b>答案</b>", "verdict": "wrong", "reason": "<i>r</i>"},
        ],
    )
    html = back_ui.render_box_html("result", 0, result=evil)
    assert "<script>alert" not in html
    assert "<img src=x" not in html
    assert "&lt;script&gt;" not in html, "识别原文不展示，不应出现在 HTML 中"
    assert "&lt;img src=x" in html
    assert "&lt;b&gt;答案&lt;/b&gt;" in html and "&lt;i&gt;r&lt;/i&gt;" in html


def test_invalid_state_raises():
    with pytest.raises(ValueError):
        back_ui.render_back_state("nonsense")


@pytest.mark.parametrize(
    "entry,expect_state",
    [
        (None, "no_record"),
        ({"status": "pending"}, "starting_model"),
        ({"status": "ready", "result": RESULT}, "result"),
        ({"status": "ready", "result": RESULT_DEGRADED}, "degraded"),
        ({"status": "failed", "code": "AUTH_FAILED", "message": "x"}, "error"),
        ({"status": "failed", "code": "SERVICE_UNAVAILABLE", "message": "x"}, "error"),
    ],
)
def test_resolve_display_mapping(entry, expect_state):
    state, res = back_ui.resolve_display(entry)
    assert state == expect_state
    if expect_state in ("result", "degraded"):
        assert res is entry["result"]
    elif expect_state == "error":
        assert isinstance(res, dict), "failed 条目必须保留 code/message 供文案区分"
        assert res.get("code") == (entry.get("code") or "ERROR")
        assert res.get("message") == (entry.get("message") or "")
    else:
        assert res is None


def test_resolve_display_failed_defaults_and_code_passthrough():
    state, res = back_ui.resolve_display({"status": "failed"})
    assert state == "error"
    assert res == {"code": "ERROR", "message": ""}
    state, res = back_ui.resolve_display(
        {"status": "failed", "code": "SERVICE_UNAVAILABLE", "message": "refused"}
    )
    assert state == "error"
    assert res == {"code": "SERVICE_UNAVAILABLE", "message": "refused"}


def test_no_record_state_is_neutral_static_hint():
    """未录音直接翻面：中性灰提示，不转圈、不显示 spinner、单容器。"""
    import re

    r = back_ui.render_back_state("no_record", 0)
    assert r["state"] == "no_record"
    assert r["spinner"] is False
    assert r["led"] == "gray"
    assert "未录音" in r["text"] and "不判分" in r["text"]
    html = r["html"]
    assert _count_box(html) == 1
    assert "av-spinner" not in html, "未录音态不得出现转圈动画"
    assert "av-loading" not in html
    assert "未录音，本次不判分" in html
    assert re.search(r"color\s*:\s*(#888|#999|#666|#777|gray|grey)", html, re.I), "应为中性灰文案"


# ------------------------- controller 接线（T10/T11 衔接） ------------------------- #
class _FakeClient:
    def __init__(self, result=None, start_exc=None, submit_exc=None):
        self.result = result or RESULT
        self.start_exc = start_exc
        self.submit_exc = submit_exc
        self.start_calls = []
        self.submit_calls = []
        self.stop_calls = []
        self.discard_calls = []

    def start_recording(self, request_id, max_seconds=None):
        self.start_calls.append((request_id, max_seconds))
        if self.start_exc is not None:
            raise self.start_exc
        return {"ok": True, "discarded": False}

    def stop_recording(self, request_id):
        self.stop_calls.append(request_id)
        return {"ok": True, "stopped": True}

    def submit_recording(self, request_id, front_html, back_html):
        self.submit_calls.append((request_id, front_html, back_html))
        if self.submit_exc is not None:
            raise self.submit_exc
        return self.result

    def discard_recording(self, request_id):
        self.discard_calls.append(request_id)
        return {"ok": True, "discarded": True}


class _FakeNote(dict):
    def __init__(self, data, guid="guid-x"):
        super().__init__(data)
        self.guid = guid


class _FakeCard:
    def __init__(self, note, ord_=0):
        self._note = note
        self.ord = ord_

    def note(self):
        return self._note


def _fake_card(guid="guid-x"):
    return _FakeCard(
        _FakeNote(
            {
                "考点标题": "范围管理",
                "正面内容": '<p>包括<span class="blank"></span></p>',
                "反面内容": '<p>包括<span class="ans">整体规划</span></p>',
                "考点所属章节": "第六章",
            },
            guid=guid,
        ),
        ord_=0,
    )


class _FakeTM:
    """记录调用的 TaskManager 替身（供控制器接线测试）。"""

    def __init__(self, submit_ok=True):
        from anki_addon import controller

        self.store = controller.TaskStore()
        self.start_records = []
        self.stops = []
        self.submits = []
        self.discards = []
        self.submit_ok = submit_ok
        self.stop_ev = threading.Event()

    def start_recording(self, guid, ord_, max_seconds=None):
        self.start_records.append((guid, ord_, max_seconds))
        return True

    def stop(self, guid, ord_):
        self.stops.append((guid, ord_))
        self.stop_ev.set()
        return True

    def submit_recording(self, guid, ord_, front_html, back_html):
        self.submits.append((guid, ord_, front_html, back_html))
        if not self.submit_ok:
            return False
        self.store.set_pending(guid, ord_)
        return True

    def discard(self, guid, ord_):
        self.discards.append((guid, ord_))
        return True


class _Ctx:
    def __init__(self, card=None):
        self.card = card


def _reset(controller):
    controller.reset_front_state()
    controller.set_task_manager(None)


def test_start_card_recording_starts_recording_via_task_manager():
    from anki_addon import controller

    store = controller.TaskStore()
    fake = _FakeClient()
    tm = controller.TaskManager(fake, store=store, run_async=False, id_factory=lambda: "rid-x")
    card = _fake_card()
    ok = controller.start_card_recording(card, task_manager=tm)
    assert ok is True
    assert fake.start_calls == [("rid-x", 300)], "开启录音应带 request_id 与默认最长时长"
    assert store.get("guid-x", 0) is None, "仅录音不提交时不应写入判分缓存"
    assert fake.submit_calls == [], "未确认前不得调用提交接口"
    controller.set_task_manager(None)


def test_front_toggle_records_then_stop_enters_confirming_not_submitted():
    """点语音作答→录音；点停止→待确认（不提交）；点否→丢弃并回待机。"""
    from anki_addon import controller

    _reset(controller)
    tm = _FakeTM()
    controller.set_task_manager(tm)
    try:
        handled, res = controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card()))
        assert handled is True and controller.get_front_state() == "recording"
        assert tm.start_records == [("guid-x", 0, 300)]
        assert tm.submits == [], "开始录音不应提交判分"

        handled, res = controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card()))
        assert handled is True and res["state"] == "confirming"
        assert controller.get_front_state() == "confirming"
        assert tm.stop_ev.wait(3.0), "停止点击应在后台通知服务停止录音"
        assert tm.stops == [("guid-x", 0)]
        assert tm.submits == [], "停止后只进入待确认，尚未提交"

        # 点「否」：丢弃本次录音，不提交
        handled, res = controller.handle_js_message((False, None), "av:front_confirm_no", _Ctx(_fake_card()))
        assert handled is True and res["state"] == "idle"
        assert controller.get_front_state() == "idle"
        assert tm.discards == [("guid-x", 0)], "点否必须通知任务管理器丢弃录音"
        assert tm.submits == []
        state, _ = back_ui.resolve_display(tm.store.get("guid-x", 0))
        assert state == "no_record", "点否后翻面应与未作答一致（未录音，本次不判分）"
    finally:
        _reset(controller)


def test_confirm_yes_submits_and_enters_submitted_with_gray_button():
    from anki_addon import controller

    _reset(controller)
    tm = _FakeTM()
    controller.set_task_manager(tm)
    try:
        controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card()))
        controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card()))
        handled, res = controller.handle_js_message((False, None), "av:front_confirm_yes", _Ctx(_fake_card()))
        assert handled is True and res["state"] == "submitted"
        assert controller.get_front_state() == "submitted"
        assert tm.submits == [
            (
                "guid-x",
                0,
                '<p>包括<span class="blank"></span></p>',
                '<p>包括<span class="ans">整体规划</span></p>',
            )
        ], "点是才提交本次录音（带卡面 HTML 去判分）"
        assert tm.discards == [], "点是不得丢弃录音"
        assert tm.store.get("guid-x", 0)["status"] == "pending"

        # 已提交态：点主按钮/按 V 均不生效
        handled, res = controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card()))
        assert handled is True and controller.get_front_state() == "submitted"
    finally:
        _reset(controller)


def test_confirm_yes_when_submission_unavailable_discards_and_resets_idle():
    from anki_addon import controller

    _reset(controller)
    tm = _FakeTM(submit_ok=False)
    controller.set_task_manager(tm)
    try:
        controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card()))
        controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card()))
        handled, res = controller.handle_js_message((False, None), "av:front_confirm_yes", _Ctx(_fake_card()))
        assert handled is True and res["ok"] is False
        assert controller.get_front_state() == "idle"
        assert tm.discards == [("guid-x", 0)]
    finally:
        _reset(controller)


def test_recorded_update_moves_recording_to_confirming():
    """静音自动停/达上限：后台录音结束回调 recorded → 正面进入待确认。"""
    from anki_addon import controller

    _reset(controller)
    controller._front_state = "recording"
    controller._front_card_key = controller.TaskStore._key("guid-x", 0)
    try:
        controller._on_task_update("guid-x", 0, "recorded", {"request_id": "rid"})
        assert controller.get_front_state() == "confirming"
        # 属于上一张卡的 recorded 不影响当前卡
        controller._front_state = "recording"
        controller._on_task_update("guid-old", 0, "recorded", {"request_id": "rid"})
        assert controller.get_front_state() == "recording"
    finally:
        _reset(controller)


def test_flip_to_answer_while_confirming_discards_without_submit():
    """待确认态直接翻面：按「否」处理——丢弃录音、不提交。"""
    from anki_addon import controller

    _reset(controller)
    tm = _FakeTM()
    controller.set_task_manager(tm)
    try:
        controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card()))
        controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card()))
        assert controller.get_front_state() == "confirming"
        controller.on_show_answer(_fake_card())
        assert controller.get_front_state() == "idle"
        assert tm.discards == [("guid-x", 0)], "待确认态翻面必须丢弃录音"
        assert tm.submits == [], "待确认态翻面不得提交"
    finally:
        _reset(controller)


def test_flip_to_answer_while_recording_discards_without_submit():
    from anki_addon import controller

    _reset(controller)
    tm = _FakeTM()
    controller.set_task_manager(tm)
    try:
        controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card()))
        assert controller.get_front_state() == "recording"
        controller.on_show_answer(_fake_card())
        assert controller.get_front_state() == "idle"
        assert tm.discards == [("guid-x", 0)]
        assert tm.submits == []
    finally:
        _reset(controller)


def test_show_question_discards_previous_confirming_and_restores_submitted_look():
    from anki_addon import controller

    _reset(controller)
    tm = _FakeTM()
    controller.set_task_manager(tm)
    try:
        # 卡 A 进入待确认后切到卡 B：按「否」丢弃 A 的录音
        controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card("guid-a")))
        controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card("guid-a")))
        assert controller.get_front_state() == "confirming"
        controller.on_show_question(_fake_card("guid-b"))
        assert controller.get_front_state() == "idle"
        assert tm.discards == [("guid-a", 0)]
        assert tm.submits == []

        # 已提交过的卡再次显示问题：正面保持「已提交」外观（灰按钮），不再丢弃
        tm.store.set_ready("guid-c", 0, RESULT)
        controller.on_show_question(_fake_card("guid-c"))
        assert controller.get_front_state() == "submitted"
        assert tm.discards == [("guid-a", 0)], "已提交的卡不应被丢弃"
    finally:
        _reset(controller)


def test_confirming_submit_then_ready_update_shows_result_on_answer():
    """点是 → 提交 pending；后台 ready 后在反面渲染判分盒。"""
    from anki_addon import controller

    _reset(controller)
    tm = _FakeTM()
    controller.set_task_manager(tm)
    try:
        controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card()))
        controller.handle_js_message((False, None), "av:front_toggle", _Ctx(_fake_card()))
        controller.handle_js_message((False, None), "av:front_confirm_yes", _Ctx(_fake_card()))
        assert controller.get_front_state() == "submitted"
        controller.on_show_answer(_fake_card())
        controller._on_task_update("guid-x", 0, "ready", RESULT)
        # 无 aqt 环境时 _on_task_update 静默跳过；此处只验证状态与不抛异常
        assert controller.get_front_state() == "submitted"
    finally:
        _reset(controller)


# ------------------------- 注入样式（ui_style / card_will_show） ------------------------- #
def test_card_will_show_injects_style_on_question_and_answer():
    """正面与反面都要注入 av-* 样式；只有正面额外注入录音条与脚本。"""
    from anki_addon import controller, ui_style

    style = ui_style.build_ui_style()
    assert style.startswith('<style id="av-ui-style">') and style.endswith("</style>")
    for sel in ("#av-front", ".av-btn", "#av-back-box", ".av-spinner", ".av-item",
                ".av-summary", ".nightMode #av-back-box"):
        assert sel in style, f"样式缺少选择器 {sel}"

    # 宽度与模板 .ag-card 对齐（760 + 20*2 padding + 1*2 border = 802px 外宽），居中
    assert style.count("width: 100%; max-width: 802px; margin: 14px auto 0;") == 2

    q = controller.on_card_will_show("<p>Q</p>", None, "reviewQuestion")
    assert '<style id="av-ui-style">' in q
    assert 'id="av-front"' in q and 'id="av-front-btn"' in q
    assert "__avFrontSetState" in q

    a = controller.on_card_will_show("<p>A</p>", None, "reviewAnswer")
    assert '<style id="av-ui-style">' in a and "#av-back-box" in a
    assert 'id="av-front"' not in a, "反面不应再注入正面录音条"

    assert controller.on_card_will_show("<p>X</p>", None, "browserQuestion") == "<p>X</p>"
    assert controller.on_card_will_show(None, None, "reviewQuestion") is None


def test_ui_style_background_matches_card_background():
    """正反面容器底色与卡片一致（#FFF9E6；夜间 #2A2418），并含计时数字样式。"""
    from anki_addon import ui_style

    style = ui_style.build_ui_style()
    assert style.count("background: #FFF9E6;") == 2
    assert "background: #2A2418;" in style
    assert "#F1EFE8" not in style
    assert "#3B3428" not in style
    assert ".av-stage-timer" in style
