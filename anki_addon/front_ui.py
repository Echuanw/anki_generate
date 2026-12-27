"""正面录音 UI 的纯逻辑（不依赖 aqt）。

职责（T9 / F6）：
  - transition(state, event)：正面状态机（待机 / 录音中 / 已提交）；
  - render_state(state, elapsed)：渲染当前正面状态（零剧透，不含答案/对错信息）；
  - should_trigger_hotkey(reviewer_state)：快捷键仅在问题态生效；
  - build_front_markup()：注入正面的 HTML 片段（按钮 + 指示灯 + 计时）；
  - build_front_script(hotkey)：注入正面的 JS（点击 / 快捷键 / 状态推送接口）。

状态机（docs/语音判题/04_卡片交互模块.md 3.1）：
  idle --start--> recording
  recording --stop / silence_stop / max_duration--> submitted
  recording --cancel--> idle
  submitted --reset--> idle
  submitted --start--> recording
其它组合抛 ValueError。
"""
from __future__ import annotations

# (state, event) -> new_state
_TRANSITIONS: dict = {
    ("idle", "start"): "recording",
    ("recording", "stop"): "submitted",
    ("recording", "silence_stop"): "submitted",
    ("recording", "max_duration"): "submitted",
    ("recording", "cancel"): "idle",
    ("submitted", "reset"): "idle",
    ("submitted", "start"): "recording",
}


def transition(state: str, event: str) -> str:
    """按状态机推进一个事件，返回新状态；非法组合抛 ValueError。"""
    key = (state, event)
    if key not in _TRANSITIONS:
        raise ValueError(f"非法状态转移: state={state!r}, event={event!r}")
    return _TRANSITIONS[key]


def _format_timer(elapsed: float) -> str:
    """秒数格式化为 mm:ss（负数按 0 处理，向下取整到秒）。"""
    if elapsed < 0:
        elapsed = 0.0
    total = int(elapsed)
    return f"{total // 60:02d}:{total % 60:02d}"


def render_state(state: str, elapsed: float = 0.0) -> dict:
    """渲染正面状态，键严格为 state / label / led / button / timer。

    任何状态均不含剧透信息（correct/partial/wrong/verdict/expected/标准答案/正确/错误）。
    """
    timer = _format_timer(elapsed)
    if state == "idle":
        return {
            "state": "idle",
            "label": "语音作答 (V)",
            "led": "gray",
            "button": "record",
            "timer": "00:00",
        }
    if state == "recording":
        return {
            "state": "recording",
            "label": f"正在录音… {timer} 点击停止",
            "led": "red",
            "button": "stop",
            "timer": timer,
        }
    if state == "submitted":
        return {
            "state": "submitted",
            "label": "作答已记录，翻面查看判分",
            "led": "green",
            "button": "disabled",
            "timer": timer,
        }
    raise ValueError(f"未知正面状态: {state!r}")


def should_trigger_hotkey(reviewer_state: str) -> bool:
    """快捷键仅在问题态（"question"）触发。"""
    return reviewer_state == "question"


def build_front_markup() -> str:
    """返回注入正面的 HTML 片段（录音按钮 + 指示灯 + 计时）。"""
    return (
        '<div id="av-front" data-state="idle" style="margin-top:12px;text-align:center;">'
        '<span id="av-front-led" style="display:inline-block;width:10px;height:10px;'
        'border-radius:50%;background:gray;margin-right:6px;"></span>'
        '<button id="av-front-btn" type="button">语音作答</button>'
        '<span id="av-front-timer" style="margin-left:8px;">00:00</span>'
        "</div>"
    )


def build_front_script(hotkey: str = "v") -> str:
    """返回注入正面的 JS 字符串（自执行 IIFE，不含 aqt 依赖）。

    - 绑定 #av-front-btn 点击 → pycmd("av:front_toggle")；
    - document keydown：快捷键（默认 v）仅在问题态且焦点不在输入框时触发同一 pycmd；
    - window.__avFrontSetState(state, elapsed)：供控制器 web.eval 推送状态更新。
    """
    hotkey = str(hotkey or "v").lower()
    return """(function() {
  var HOTKEY = "__HOTKEY__";
  var LABELS = {
    idle: "语音作答",
    recording: "正在录音… 点击停止",
    submitted: "作答已记录，翻面查看判分"
  };
  var LED_COLORS = { idle: "gray", recording: "red", processing: "blue", submitted: "green" };

  function fmt(sec) {
    if (sec < 0) { sec = 0; }
    var t = Math.floor(sec);
    var m = Math.floor(t / 60);
    var s = t % 60;
    return (m < 10 ? "0" + m : "" + m) + ":" + (s < 10 ? "0" + s : "" + s);
  }

  function setState(state, elapsed) {
    var btn = document.getElementById("av-front-btn");
    var led = document.getElementById("av-front-led");
    var timer = document.getElementById("av-front-timer");
    var box = document.getElementById("av-front");
    if (box) { box.setAttribute("data-state", state); }
    if (btn) {
      if (state === "recording") {
        btn.textContent = "停止";
      } else {
        btn.textContent = LABELS.idle;
      }
      btn.disabled = (state === "submitted");
    }
    if (led) { led.style.background = LED_COLORS[state] || "gray"; }
    if (timer) {
      timer.textContent = (state === "idle") ? "00:00" : fmt(elapsed || 0);
      if (state === "recording") {
        timer.textContent = fmt(elapsed || 0);
      }
    }
  }
  window.__avFrontSetState = setState;

  function toggle() {
    if (typeof pycmd === "function") { pycmd("av:front_toggle"); }
  }

  var btn = document.getElementById("av-front-btn");
  if (btn) {
    btn.addEventListener("click", function(e) {
      e.preventDefault();
      toggle();
    });
  }

  document.addEventListener("keydown", function(e) {
    if (!e.key || e.key.toLowerCase() !== HOTKEY) { return; }
    if (document.getElementById("answer")) { return; }  // 答案态不触发
    var t = e.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable)) { return; }
    e.preventDefault();
    toggle();
  });
})();""".replace("__HOTKEY__", hotkey)