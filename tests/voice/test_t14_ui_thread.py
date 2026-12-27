"""T14 回归用例：后台线程回调不得直接触碰 Anki WebView / GUI。

背景（2026-12-27 真机崩溃 crash.log）：
  TaskManager._run 运行在 threading.Thread 后台线程，其回调 _on_task_update /
  _on_auth_failed 直接调用 mw.reviewer.web.eval(...) / showInfo(...)，
  Qt WebEngine 仅允许主线程访问，导致 Windows fatal exception 0x80000003，Anki 闪退。

契约：
  - 任何来自后台线程的 UI 更新（_on_task_update / _eval_back_box / _on_auth_failed）
    都必须经 mw.taskman.run_on_main(...) 调度到主线程执行；
  - 后台线程本身不得直接调用 reviewer.web.eval / showInfo；
  - 调度后的闭包在主线程执行时完成真正的 web.eval / showInfo；
  - 非 Anki 环境（无 aqt）下静默安全返回，不抛异常。
"""
from __future__ import annotations

import json
import sys
import threading
import types
from types import SimpleNamespace

import pytest


def _in_js(js: str, text: str) -> bool:
    """判断文案是否嵌入 JS 字符串（兼容 json.dumps 的 ensure_ascii 转义形式）。"""
    return text in js or json.dumps(text)[1:-1] in js

RESULT = {
    "transcript": "包括整体规划还有整体空制",
    "results": [
        {"blank": 1, "expected": "整体规划", "verdict": "correct", "reason": "与标准答案一致"},
        {"blank": 2, "expected": "整体控制", "verdict": "partial", "reason": "仅覆盖部分"},
    ],
    "summary": "答对 1/2 空。",
    "suggested_button": "good",
    "degraded": False,
}


class _FakeWeb:
    def __init__(self):
        self.eval_log: list = []

    def eval(self, js: str) -> None:
        self.eval_log.append((threading.get_ident(), js))


class _FakeReviewer:
    def __init__(self):
        self.web = _FakeWeb()


class _FakeTaskman:
    """模拟 aqt.taskman.TaskManager：run_on_main 把闭包排入队列，由主线程 drain 执行。"""

    def __init__(self):
        self.queue: list = []
        self.calls: int = 0

    def run_on_main(self, closure) -> None:
        self.calls += 1
        self.queue.append(closure)

    def drain(self) -> None:
        while self.queue:
            fn = self.queue.pop(0)
            fn()


class _FakeMw:
    def __init__(self):
        self.reviewer = _FakeReviewer()
        self.taskman = _FakeTaskman()


@pytest.fixture
def fake_aqt(monkeypatch):
    """注入假的 aqt 模块（mw + taskman + utils），返回 (mw, info_calls)。"""
    mw = _FakeMw()
    info_calls: list = []

    aqt_mod = types.ModuleType("aqt")
    aqt_mod.mw = mw

    utils_mod = types.ModuleType("aqt.utils")
    utils_mod.showInfo = lambda message: info_calls.append((threading.get_ident(), message))
    utils_mod.tooltip = lambda message: info_calls.append((threading.get_ident(), message))
    aqt_mod.utils = utils_mod

    monkeypatch.setitem(sys.modules, "aqt", aqt_mod)
    monkeypatch.setitem(sys.modules, "aqt.utils", utils_mod)
    return mw, info_calls


def _run_in_worker(fn):
    """在后台线程执行 fn，返回该后台线程的 ident（确认确实不是主线程）。"""
    seen = []

    def wrapper():
        seen.append(threading.get_ident())
        fn()

    t = threading.Thread(target=wrapper)
    t.start()
    t.join()
    return seen[0]


def test_on_task_update_ready_marshals_to_main_thread(fake_aqt):
    from anki_addon import controller

    mw, _ = fake_aqt
    main_ident = threading.get_ident()
    controller._showing_answer = True
    try:
        worker_ident = _run_in_worker(
            lambda: controller._on_task_update("guid-x", 0, "ready", RESULT)
        )
        assert worker_ident != main_ident

        # 关键断言：后台线程内不得直接调 web.eval（否则真机 0x80000003 崩溃）
        assert mw.reviewer.web.eval_log == [], "后台线程直接调用了 web.eval（会触发 Qt 跨线程崩溃）"
        assert mw.taskman.calls >= 1, "必须经 mw.taskman.run_on_main 调度到主线程"

        mw.taskman.drain()
        assert len(mw.reviewer.web.eval_log) == 1
        ident, js = mw.reviewer.web.eval_log[0]
        assert ident == main_ident, "eval 应在主线程执行"
        assert "av-back-box" in js
        assert _in_js(js, "答对 1/2 空")
    finally:
        controller._showing_answer = False


def test_on_task_update_failed_marshals_to_main_thread(fake_aqt):
    from anki_addon import controller

    mw, _ = fake_aqt
    main_ident = threading.get_ident()
    entry = {"status": "failed", "code": "SERVICE_UNAVAILABLE", "message": "判分服务不可用"}
    controller._showing_answer = True
    try:
        _run_in_worker(lambda: controller._on_task_update("guid-x", 0, "failed", entry))

        assert mw.reviewer.web.eval_log == []
        assert mw.taskman.calls >= 1
        mw.taskman.drain()
        assert len(mw.reviewer.web.eval_log) == 1
        ident, js = mw.reviewer.web.eval_log[0]
        assert ident == main_ident
        assert "av-back-box" in js
        assert _in_js(js, "判分服务未启动，请先运行 scripts\\voice_start_service.bat")
    finally:
        controller._showing_answer = False


def test_eval_back_box_from_worker_thread_marshals_to_main_thread(fake_aqt):
    from anki_addon import controller

    mw, _ = fake_aqt
    main_ident = threading.get_ident()
    html = '<div id="av-back-box" class="av-box" data-state="checking">x</div>'

    _run_in_worker(lambda: controller._eval_back_box(html))

    assert mw.reviewer.web.eval_log == []
    assert mw.taskman.calls == 1
    mw.taskman.drain()
    assert len(mw.reviewer.web.eval_log) == 1
    ident, js = mw.reviewer.web.eval_log[0]
    assert ident == main_ident
    assert "av-back-box" in js


def test_on_auth_failed_marshals_showinfo_to_main_thread(fake_aqt):
    from anki_addon import controller

    mw, info_calls = fake_aqt
    main_ident = threading.get_ident()
    err = SimpleNamespace(message="HTTP 401")

    _run_in_worker(lambda: controller._on_auth_failed(err))

    assert info_calls == [], "后台线程不得直接调用 showInfo/tooltip"
    assert mw.taskman.calls >= 1, "showInfo 必须经 run_on_main 调度到主线程"
    mw.taskman.drain()
    assert len(info_calls) == 1
    ident, message = info_calls[0]
    assert ident == main_ident
    assert "口令" in message


def test_on_show_answer_without_recording_shows_neutral_hint_without_service_call(fake_aqt):
    """未录音直接翻面：不发任何服务请求，反面注入中性灰提示（不转圈），且经主线程 eval。"""
    from anki_addon import controller

    mw, _ = fake_aqt
    main_ident = threading.get_ident()

    class _Note(dict):
        guid = "guid-no-record"

    class _Card:
        ord = 0

        def note(self):
            return _Note(
                {
                    "考点标题": "范围管理",
                    "正面内容": '<p>包括<span class="blank"></span></p>',
                    "反面内容": '<p>包括<span class="ans">整体规划</span></p>',
                }
            )

    class _BoomClient:
        def start_recording(self, *args, **kwargs):
            raise AssertionError("未录音翻面不应调用录音/判分服务")

        def record_and_evaluate(self, *args, **kwargs):
            raise AssertionError("未录音翻面不应调用判分服务")

        def submit_recording(self, *args, **kwargs):
            raise AssertionError("未录音翻面不应调用判分服务")

    controller.reset_front_state()
    controller.set_task_manager(
        controller.TaskManager(_BoomClient(), store=controller.TaskStore(), run_async=False)
    )
    controller._showing_answer = False
    try:
        controller.on_show_answer(_Card())
        assert controller._showing_answer is True
    finally:
        controller.set_task_manager(None)
        controller._showing_answer = False
        controller.reset_front_state()

    # on_show_answer 本身允许在主线程直接 eval 或经 run_on_main；这里禁止在其它线程执行
    mw.taskman.drain()
    assert len(mw.reviewer.web.eval_log) == 1
    ident, js = mw.reviewer.web.eval_log[0]
    assert ident == main_ident
    assert "av-back-box" in js
    assert _in_js(js, "未录音，本次不判分")
    assert "av-spinner" not in js


def test_on_show_answer_pending_injects_back_timer_script(fake_aqt):
    """已提交（pending）翻面：注入加载态盒子并附带计时刷新脚本（mm:ss 每秒递增）。"""
    from anki_addon import controller

    mw, _ = fake_aqt
    main_ident = threading.get_ident()

    class _Note(dict):
        guid = "guid-pending"

    class _Card:
        ord = 0

        def note(self):
            return _Note(
                {
                    "考点标题": "范围管理",
                    "正面内容": '<p>包括<span class="blank"></span></p>',
                    "反面内容": '<p>包括<span class="ans">整体规划</span></p>',
                }
            )

    store = controller.TaskStore()
    store.set_pending("guid-pending", 0)
    controller.reset_front_state()
    controller.set_task_manager(
        controller.TaskManager(object(), store=store, run_async=False)
    )
    controller._showing_answer = False
    try:
        controller.on_show_answer(_Card())
    finally:
        controller.set_task_manager(None)
        controller._showing_answer = False
        controller.reset_front_state()

    mw.taskman.drain()
    assert len(mw.reviewer.web.eval_log) == 1
    ident, js = mw.reviewer.web.eval_log[0]
    assert ident == main_ident
    assert "av-back-box" in js
    assert "av-stage-timer" in js
    assert "__avBackTimer" in js
    assert _in_js(js, "启动转写模型中…")


def test_on_task_update_recorded_while_on_question_moves_to_confirming_no_back_box(fake_aqt):
    """后台录音结束时若用户仍在正面：只把正面推到 confirming（待确认），绝不注入判分盒。"""
    from anki_addon import controller

    mw, _ = fake_aqt
    controller._showing_answer = False
    controller.reset_front_state()
    controller._front_state = "recording"
    controller._front_card_key = controller.TaskStore._key("guid-x", 0)
    try:
        _run_in_worker(
            lambda: controller._on_task_update("guid-x", 0, "recorded", {"request_id": "rid"})
        )
        mw.taskman.drain()
        assert controller.get_front_state() == "confirming"
        evals = mw.reviewer.web.eval_log
        assert len(evals) == 1, "在正面时只应推送一次正面状态"
        ident, js = evals[0]
        assert ident == threading.get_ident(), "正面状态推送应在主线程执行"
        assert "__avFrontSetState" in js and "confirming" in js
        assert "av-back-box" not in js, "仍在正面时不得注入反面判分盒（会剧透）"
        assert "识别文本" not in js and "标准答案" not in js
    finally:
        controller.reset_front_state()


def test_on_task_update_ready_while_on_question_does_not_inject_back_box(fake_aqt):
    """用户尚未翻面时「是」提交后的判分结果就绪：正面保持已提交外观，不注入反面盒（防剧透）。"""
    from anki_addon import controller

    mw, _ = fake_aqt
    controller._showing_answer = False
    controller.reset_front_state()
    controller._front_state = "submitted"
    controller._front_card_key = controller.TaskStore._key("guid-x", 0)
    try:
        _run_in_worker(lambda: controller._on_task_update("guid-x", 0, "ready", RESULT))
        mw.taskman.drain()
        assert controller.get_front_state() == "submitted"
        assert mw.reviewer.web.eval_log == [], "仍在正面时不得推送任何内容（尤其判分盒）"
    finally:
        controller.reset_front_state()


def test_on_task_update_failed_on_question_resets_front_to_idle(fake_aqt):
    from anki_addon import controller

    mw, _ = fake_aqt
    controller._showing_answer = False
    controller.reset_front_state()
    controller._front_state = "recording"
    controller._front_card_key = controller.TaskStore._key("guid-x", 0)
    try:
        entry = {"status": "failed", "code": "RECORD_FAILED", "message": "录音失败"}
        controller._on_task_update("guid-x", 0, "failed", entry)
        mw.taskman.drain()
        assert controller.get_front_state() == "idle"
        evals = mw.reviewer.web.eval_log
        assert len(evals) == 1
        _, js = evals[0]
        assert "__avFrontSetState" in js and "idle" in js
        assert "av-back-box" not in js
    finally:
        controller.reset_front_state()


def test_on_task_update_ignores_stale_card_on_question(fake_aqt):
    """属于上一张卡的后台回调不应改动当前新卡的正面状态。"""
    from anki_addon import controller

    mw, _ = fake_aqt
    controller._showing_answer = False
    controller.reset_front_state()
    controller._front_state = "recording"
    controller._front_card_key = controller.TaskStore._key("guid-new", 0)
    try:
        controller._on_task_update("guid-old", 0, "recorded", {"request_id": "rid"})
        controller._on_task_update("guid-old", 0, "failed", {"status": "failed"})
        mw.taskman.drain()
        assert controller.get_front_state() == "recording"
        assert mw.reviewer.web.eval_log == []
    finally:
        controller.reset_front_state()


def test_front_toggle_pushes_state_to_webview(fake_aqt):
    """正面操作：录音/停止（待确认）/点是提交 都必须把新状态推送到正面 WebView。"""
    from anki_addon import controller

    mw, _ = fake_aqt
    controller.reset_front_state()
    controller._showing_answer = False

    class _Note(dict):
        guid = "guid-front"

    class _Card:
        ord = 0

        def note(self):
            return _Note(
                {
                    "考点标题": "范围管理",
                    "正面内容": '<p>包括<span class="blank"></span></p>',
                    "反面内容": '<p>包括<span class="ans">整体规划</span></p>',
                }
            )

    class _Ctx:
        card = _Card()

    class _FakeTM:
        def __init__(self):
            self.start_records = []
            self.stops = []
            self.submits = []
            self.discards = []

        def start_recording(self, guid, ord_, max_seconds=None):
            self.start_records.append((guid, ord_))
            return True

        def stop(self, guid, ord_):
            self.stops.append((guid, ord_))
            return True

        def submit_recording(self, guid, ord_, front_html, back_html):
            self.submits.append((guid, ord_))
            return True

        def discard(self, guid, ord_):
            self.discards.append((guid, ord_))
            return True

    tm = _FakeTM()
    controller.set_task_manager(tm)
    try:
        handled, _ = controller.handle_js_message((False, None), "av:front_toggle", _Ctx())
        assert handled is True and controller.get_front_state() == "recording"
        mw.taskman.drain()
        assert len(mw.reviewer.web.eval_log) == 1
        _, js = mw.reviewer.web.eval_log[0]
        assert "__avFrontSetState" in js and "recording" in js

        handled, _ = controller.handle_js_message((False, None), "av:front_toggle", _Ctx())
        assert handled is True and controller.get_front_state() == "confirming"
        mw.taskman.drain()
        assert len(mw.reviewer.web.eval_log) == 2
        _, js2 = mw.reviewer.web.eval_log[1]
        assert "__avFrontSetState" in js2 and "confirming" in js2

        handled, _ = controller.handle_js_message((False, None), "av:front_confirm_yes", _Ctx())
        assert handled is True and controller.get_front_state() == "submitted"
        mw.taskman.drain()
        assert len(mw.reviewer.web.eval_log) == 3
        _, js3 = mw.reviewer.web.eval_log[2]
        assert "__avFrontSetState" in js3 and "submitted" in js3
        assert tm.submits == [("guid-front", 0)]
        assert tm.discards == []
    finally:
        controller.reset_front_state()
        controller.set_task_manager(None)


def test_run_on_main_returns_false_without_aqt(monkeypatch):
    """非 Anki 环境（aqt 缺失/导入失败）：安静返回 False，不抛异常。"""
    from anki_addon import controller

    monkeypatch.setitem(sys.modules, "aqt", None)
    called = []
    assert controller._run_on_main(lambda: called.append(1)) is False
    assert called == []
