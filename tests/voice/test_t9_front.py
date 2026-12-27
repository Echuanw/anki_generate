"""T9 用例：正面录音按钮与状态机（F6）。

被测模块：anki_addon/front_ui.py（纯逻辑）+ anki_addon/controller.py 的正面状态与消息处理
契约（front_ui）：
  - transition(state: str, event: str) -> str：
        ("idle","start") -> "recording"
        ("recording","stop") -> "confirming"
        ("recording","silence_stop") -> "confirming"
        ("recording","max_duration") -> "confirming"
        ("recording","cancel") -> "idle"
        ("confirming","yes") -> "submitted"
        ("confirming","no") -> "idle"
        ("submitted","reset") -> "idle"
        其它组合抛 ValueError。
  - render_state(state: str, elapsed: float = 0.0) -> dict，键：state / label / led / button / timer
        计时格式 mm:ss（elapsed 向下取整到秒）；
        idle:       label 含「语音作答」与「Alt」，led="gray"，button="record"，timer 为 "00:00"
        recording:  label 含「正在录音」和「点击停止」以及 mm:ss 计时，led="red"，button="stop"
        confirming: label == "确认提交本次录音？"，led="orange"，button="confirm"
        submitted:  label == "作答已记录，翻面查看判分"，led="green"，button="disabled"
        （任何状态均不得包含答案/对错信息：correct/partial/wrong/verdict/expected/标准答案/正确/错误）
  - should_trigger_hotkey(reviewer_state: str) -> bool：仅 "question" 返回 True，其它（"answer" 等）False。
  - build_front_markup() -> str：返回正面注入的 HTML 片段，必须包含 id="av-front-btn"、文案「语音作答」、data-state="idle"；
        以及确认按钮 id="av-front-yes"（「是」）、id="av-front-no"（「否」），默认样式 display:none。
  - build_front_script(hotkey: str = "v") -> str：返回注入的 JS 字符串；必须包含
        "av-front-btn"、"av:front_toggle"、"av:front_confirm_yes"、"av:front_confirm_no"、
        「正在录音」「确认提交本次录音？」「作答已记录」、keydown 监听、以及快捷键字母；
        且不含 expected/verdict 之类会剧透的字段名。
契约（controller.py 增补）：
  - reset_front_state() -> None；get_front_state() -> str（初始 "idle"）
  - handle_js_message((handled, message, context)) 中：
        "av:front_toggle"：idle → recording（事件 start）；recording → confirming（事件 stop）；
            confirming / submitted → 状态不变（按钮不可用）；
        "av:front_confirm_yes" / "av:front_confirm_no"：仅 confirming 有效；
            no → idle；yes → 提交本次录音，成功则 submitted（需卡片上下文，详见 T11）；
            非 confirming 态返回 ok=False 且状态不变；
        其它 "av:*" 消息返回 (True, 非空说明)，未知非 av: 消息返回原 handled。
"""
from __future__ import annotations

import json

import pytest

from anki_addon import controller, front_ui

FORBIDDEN = ["correct", "partial", "wrong", "verdict", "expected", "标准答案", "正确", "错误"]


# ------------------------------ 状态机 ----------------------------------- #
@pytest.mark.parametrize(
    "state,event,expected",
    [
        ("idle", "start", "recording"),
        ("recording", "stop", "confirming"),
        ("recording", "silence_stop", "confirming"),
        ("recording", "max_duration", "confirming"),
        ("recording", "cancel", "idle"),
        ("confirming", "yes", "submitted"),
        ("confirming", "no", "idle"),
        ("submitted", "reset", "idle"),
    ],
)
def test_transition_table(state, event, expected):
    assert front_ui.transition(state, event) == expected


def test_transition_invalid_raises():
    with pytest.raises(ValueError):
        front_ui.transition("idle", "stop")
    with pytest.raises(ValueError):
        front_ui.transition("recording", "reset")
    with pytest.raises(ValueError):
        front_ui.transition("confirming", "stop")
    with pytest.raises(ValueError):
        front_ui.transition("submitted", "start")


# ------------------------------ 渲染 ------------------------------------- #
def test_render_idle():
    r = front_ui.render_state("idle")
    assert r["state"] == "idle"
    assert "语音作答" in r["label"] and "Alt" in r["label"]
    assert r["led"] == "gray"
    assert r["button"] == "record"
    assert r["timer"] == "00:00"


def test_render_recording_with_timer():
    r = front_ui.render_state("recording", 7.9)
    assert r["state"] == "recording"
    assert "正在录音" in r["label"]
    assert "00:07" in r["label"]
    assert "点击停止" in r["label"]
    assert r["led"] == "red"
    assert r["button"] == "stop"
    assert r["timer"] == "00:07"


def test_render_confirming():
    r = front_ui.render_state("confirming", 3.2)
    assert r["state"] == "confirming"
    assert r["label"] == "确认提交本次录音？"
    assert r["led"] == "orange"
    assert r["button"] == "confirm"
    assert r["timer"] == "00:03"


def test_render_submitted_neutral():
    r = front_ui.render_state("submitted", 3.2)
    assert r["state"] == "submitted"
    assert r["label"] == "作答已记录，翻面查看判分"
    assert r["led"] == "green"
    assert r["button"] == "disabled"


@pytest.mark.parametrize("state", ["idle", "recording", "confirming", "submitted"])
def test_render_never_spoils(state):
    payload = json.dumps(front_ui.render_state(state, 5.0), ensure_ascii=False).lower()
    for word in FORBIDDEN:
        assert word.lower() not in payload, f"正面状态 {state} 渲染含剧透词: {word}"


# ------------------------------ 快捷键 ----------------------------------- #
def test_hotkey_only_in_question_state():
    assert front_ui.should_trigger_hotkey("question") is True
    assert front_ui.should_trigger_hotkey("answer") is False
    assert front_ui.should_trigger_hotkey("") is False


# ------------------------------ 注入串 ----------------------------------- #
def test_front_markup_contains_button():
    html = front_ui.build_front_markup()
    assert 'id="av-front-btn"' in html
    assert "语音作答" in html
    assert 'data-state="idle"' in html
    # 状态文案与计时元素（录音中显示「正在录音…」+ 实时计时）
    assert 'id="av-front-status"' in html
    assert 'id="av-front-timer"' in html


def test_front_markup_has_confirm_buttons_hidden_by_default():
    html = front_ui.build_front_markup()
    assert 'id="av-front-yes"' in html and "是" in html
    assert 'id="av-front-no"' in html and "否" in html
    for bid in ('id="av-front-yes"', 'id="av-front-no"'):
        tag_start = html.index(bid)
        tag_end = html.index(">", tag_start)
        assert "display:none" in html[tag_start:tag_end], f"{bid} 初始应隐藏"


def test_front_script_contains_required_bits():
    js = front_ui.build_front_script("v")
    assert "av-front-btn" in js
    assert "av:front_toggle" in js
    assert "av-front-yes" in js and "av:front_confirm_yes" in js
    assert "av-front-no" in js and "av:front_confirm_no" in js
    assert "正在录音" in js
    assert "确认提交本次录音？" in js
    assert "作答已记录" in js
    assert "keydown" in js
    assert '"v"' in js or "'v'" in js or "V" in js
    for word in ("expected", "verdict"):
        assert word not in js.lower(), f"正面脚本不应包含剧透字段 {word}"


def test_front_script_has_status_and_running_timer():
    """录音中必须显示「正在录音…」状态文案并自走计时（setInterval）。"""
    js = front_ui.build_front_script("v")
    assert "av-front-status" in js
    assert "av-front-timer" in js
    assert "setInterval" in js and "clearInterval" in js
    assert "停止" in js
    assert "正在录音…" in js
    assert "作答已记录，翻面查看判分" in js


# ------------------------------ 控制器 ----------------------------------- #
def test_controller_front_state_machine_via_pycmd():
    controller.reset_front_state()
    assert controller.get_front_state() == "idle"

    handled, res = controller.handle_js_message((False, None), "av:front_toggle", None)
    assert handled is True
    assert controller.get_front_state() == "recording"

    # 再次点击＝停止录音 → 进入待确认（不是直接已提交）
    handled, res2 = controller.handle_js_message((False, None), "av:front_toggle", None)
    assert handled is True
    assert controller.get_front_state() == "confirming"

    # 待确认态下 front_toggle 不生效（主按钮此时不可用）
    handled, _ = controller.handle_js_message((False, None), "av:front_toggle", None)
    assert handled is True
    assert controller.get_front_state() == "confirming"

    # 点「否」→ 丢弃回待机
    handled, _ = controller.handle_js_message((False, None), "av:front_confirm_no", None)
    assert handled is True
    assert controller.get_front_state() == "idle"

    # 没带卡片的「是」无法提交：丢弃并回待机（ok=False）
    controller.handle_js_message((False, None), "av:front_toggle", None)
    controller.handle_js_message((False, None), "av:front_toggle", None)
    handled, res3 = controller.handle_js_message((False, None), "av:front_confirm_yes", None)
    assert handled is True
    assert res3.get("ok") is False
    assert controller.get_front_state() == "idle"
    controller.reset_front_state()


def test_controller_confirm_actions_only_valid_in_confirming():
    controller.reset_front_state()
    for action in ("av:front_confirm_yes", "av:front_confirm_no"):
        handled, res = controller.handle_js_message((False, None), action, None)
        assert handled is True
        assert controller.get_front_state() == "idle", f"{action} 在待机态不应生效"
        assert res.get("ok") is False
    controller.handle_js_message((False, None), "av:front_toggle", None)
    assert controller.get_front_state() == "recording"
    for action in ("av:front_confirm_yes", "av:front_confirm_no"):
        handled, res = controller.handle_js_message((False, None), action, None)
        assert res.get("ok") is False
        assert controller.get_front_state() == "recording", f"{action} 在录音中不应生效"
    controller.reset_front_state()


def test_controller_unknown_av_message_consumed_but_state_unchanged():
    controller.reset_front_state()
    handled, res = controller.handle_js_message((False, None), "av:no_such_action", None)
    assert handled is True
    assert controller.get_front_state() == "idle"


# ------------------------------ 长按 Alt 热键 ------------------------------ #
def test_front_markup_default_hotkey_is_alt_hold():
    html = front_ui.build_front_markup()
    assert "语音作答 (Alt)" in html
    assert "按住 Alt 说话" in html, "按钮 title 应提示长按 Alt 说话"


def test_front_script_alt_uses_hold_keydown_and_keyup():
    js = front_ui.build_front_script("alt")
    assert "av:front_stop" in js
    assert "keyup" in js and "keydown" in js
    assert "alt" in js.lower()
    assert "__avFrontKeydown" in js, "应清理上一张卡注册的旧监听，避免重复触发"
    assert "blur" in js, "窗口失焦要兜底停止录音"


def test_controller_front_stop_only_valid_in_recording():
    controller.reset_front_state()
    handled, res = controller.handle_js_message((False, None), "av:front_stop", None)
    assert handled is True and res.get("ok") is False
    assert controller.get_front_state() == "idle"

    controller.handle_js_message((False, None), "av:front_toggle", None)
    assert controller.get_front_state() == "recording"
    handled, res = controller.handle_js_message((False, None), "av:front_stop", None)
    assert handled is True and res.get("ok") is True
    assert controller.get_front_state() == "confirming"

    # 待确认态再发 front_stop 不生效
    handled, res = controller.handle_js_message((False, None), "av:front_stop", None)
    assert handled is True and res.get("ok") is False
    assert controller.get_front_state() == "confirming"
    controller.reset_front_state()
