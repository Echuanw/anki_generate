"""正面录音 UI 的纯逻辑（不依赖 aqt）。

职责（T9 / F6）：
  - transition(state, event)：正面状态机（待机 / 录音中 / 待确认 / 已提交）；
  - render_state(state, elapsed)：渲染当前正面状态（零剧透，不含答案/对错信息）；
  - should_trigger_hotkey(reviewer_state)：快捷键仅在问题态生效；
  - build_front_markup()：注入正面的 HTML 片段（按钮 + 指示灯 + 计时 + 确认按钮）；
  - build_front_script(hotkey)：注入正面的 JS（点击 / 快捷键 / 状态推送接口）。

状态机（docs/语音判题/04_卡片交互模块.md 3.1）：
  idle --start--> recording
  recording --stop / silence_stop / max_duration--> confirming
  recording --cancel--> idle
  confirming --yes--> submitted      （点「是」：提交本次录音去转写+判分）
  confirming --no--> idle            （点「否」：丢弃本次录音，不提交）
  submitted --reset--> idle          （新卡/回到问题态复位）
其它组合抛 ValueError。

「待确认」态显示「确认提交本次录音？」与「是」「否」两个按钮；「已提交」态回到待机外观但
「语音作答」按钮禁用（灰）。
"""
from __future__ import annotations

# (state, event) -> new_state
_TRANSITIONS: dict = {
    ("idle", "start"): "recording",
    ("recording", "stop"): "confirming",
    ("recording", "silence_stop"): "confirming",
    ("recording", "max_duration"): "confirming",
    ("recording", "cancel"): "idle",
    ("confirming", "yes"): "submitted",
    ("confirming", "no"): "idle",
    ("submitted", "reset"): "idle",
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
    if state == "confirming":
        return {
            "state": "confirming",
            "label": "确认提交本次录音？",
            "led": "orange",
            "button": "confirm",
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
    """返回注入正面的 HTML 片段（录音按钮 + 指示灯 + 确认按钮 + 状态文案 + 计时）。

    「是」「否」两个确认按钮默认隐藏（display:none），仅在待确认态由 JS 显示。
    """
    return (
        '<div id="av-front" data-state="idle" style="margin-top:12px;text-align:center;">'
        '<span id="av-front-led" style="display:inline-block;width:10px;height:10px;'
        'border-radius:50%;background:gray;margin-right:6px;"></span>'
        '<button id="av-front-btn" type="button">语音作答</button>'
        '<button id="av-front-yes" type="button" style="display:none;margin-left:8px;">是</button>'
        '<button id="av-front-no" type="button" style="display:none;margin-left:8px;">否</button>'
        '<span id="av-front-status" style="margin-left:8px;"></span>'
        '<span id="av-front-timer" style="margin-left:8px;">00:00</span>'
        "</div>"
    )


def build_front_script(hotkey: str = "v") -> str:
    """返回注入正面的 JS 字符串（自执行 IIFE，不含 aqt 依赖）。

    - #av-front-btn 点击 → pycmd("av:front_toggle")（仅 idle 开始录音 / recording 停止）；
    - #av-front-yes / #av-front-no 点击（仅 confirming 显示）→
      pycmd("av:front_confirm_yes") / pycmd("av:front_confirm_no")；
    - document keydown：快捷键（默认 v）仅在问题态且焦点不在输入框时触发 toggle；
    - window.__avFrontSetState(state, elapsed)：供控制器 web.eval 推送状态更新：
        idle       → 灰灯、主按钮「语音作答」可点、隐藏是/否、清空文案、计时归零；
        recording  → 红灯、主按钮「停止」、隐藏是/否、文案「正在录音…」，每 0.2s 刷新计时；
        confirming → 橙灯、隐藏主按钮、显示「是」「否」、文案「确认提交本次录音？」、计时冻结；
        submitted  → 绿灯、主按钮「语音作答」灰色禁用（可见）、隐藏是/否、
                     文案「作答已记录，翻面查看判分」、计时冻结。
    """
    hotkey = str(hotkey or "v").lower()
    return """(function() {
  var HOTKEY = "__HOTKEY__";
  var LED_COLORS = { idle: "gray", recording: "red", confirming: "orange", submitted: "green" };
  var STATUS_TEXT = {
    idle: "",
    recording: "正在录音…",
    confirming: "确认提交本次录音？",
    submitted: "作答已记录，翻面查看判分"
  };
  var _timerHandle = null;
  var _startTs = null;
  var _state = "idle";

  function fmt(sec) {
    if (sec < 0) { sec = 0; }
    var t = Math.floor(sec);
    var m = Math.floor(t / 60);
    var s = t % 60;
    return (m < 10 ? "0" + m : "" + m) + ":" + (s < 10 ? "0" + s : "" + s);
  }

  function elapsedNow() {
    if (_startTs === null) { return 0; }
    return Math.max(0, (Date.now() - _startTs) / 1000);
  }

  function stopTicker() {
    if (_timerHandle !== null) { clearInterval(_timerHandle); _timerHandle = null; }
  }

  function startTicker() {
    stopTicker();
    _startTs = Date.now();
    var timer = document.getElementById("av-front-timer");
    if (timer) { timer.textContent = fmt(0); }
    _timerHandle = setInterval(function() {
      var el = document.getElementById("av-front-timer");
      if (el) { el.textContent = fmt(elapsedNow()); }
    }, 200);
  }

  function showEl(el, visible) {
    if (el) { el.style.display = visible ? "inline-block" : "none"; }
  }

  function setState(state, elapsed) {
    var btn = document.getElementById("av-front-btn");
    var led = document.getElementById("av-front-led");
    var timer = document.getElementById("av-front-timer");
    var status = document.getElementById("av-front-status");
    var box = document.getElementById("av-front");
    var yesBtn = document.getElementById("av-front-yes");
    var noBtn = document.getElementById("av-front-no");
    _state = state;
    if (box) { box.setAttribute("data-state", state); }

    if (state === "recording") {
      startTicker();
    } else {
      stopTicker();
      var finalElapsed = (typeof elapsed === "number" && elapsed > 0) ? elapsed : elapsedNow();
      if (timer) {
        timer.textContent = (state === "confirming" || state === "submitted")
          ? fmt(finalElapsed) : "00:00";
      }
      _startTs = null;
    }

    if (btn) {
      if (state === "recording") {
        btn.textContent = "停止";
        btn.disabled = false;
        btn.style.display = "inline-block";
      } else if (state === "confirming") {
        // 待确认态只显示「是」「否」两个选择
        btn.textContent = "语音作答";
        btn.disabled = true;
        btn.style.display = "none";
      } else if (state === "submitted") {
        // 已提交态回到待机外观，但按钮灰色禁用
        btn.textContent = "语音作答";
        btn.disabled = true;
        btn.style.display = "inline-block";
      } else {
        btn.textContent = "语音作答";
        btn.disabled = false;
        btn.style.display = "inline-block";
      }
    }
    showEl(yesBtn, state === "confirming");
    showEl(noBtn, state === "confirming");
    if (led) { led.style.background = LED_COLORS[state] || "gray"; }
    if (status) { status.textContent = (state in STATUS_TEXT) ? STATUS_TEXT[state] : ""; }
  }
  window.__avFrontSetState = setState;

  function send(cmd) {
    if (typeof pycmd === "function") { pycmd(cmd); }
  }

  function toggle() {
    if (_state === "idle" || _state === "recording") { send("av:front_toggle"); }
  }

  var btn = document.getElementById("av-front-btn");
  if (btn) {
    btn.addEventListener("click", function(e) {
      e.preventDefault();
      toggle();
    });
  }

  var yesBtn = document.getElementById("av-front-yes");
  if (yesBtn) {
    yesBtn.addEventListener("click", function(e) {
      e.preventDefault();
      if (_state === "confirming") { send("av:front_confirm_yes"); }
    });
  }

  var noBtn = document.getElementById("av-front-no");
  if (noBtn) {
    noBtn.addEventListener("click", function(e) {
      e.preventDefault();
      if (_state === "confirming") { send("av:front_confirm_no"); }
    });
  }

  document.addEventListener("keydown", function(e) {
    if (!e.key || e.key.toLowerCase() !== HOTKEY) { return; }
    if (document.getElementById("answer")) { return; }  // 答案态不触发
    var t = e.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable)) { return; }
    if (_state === "idle" || _state === "recording") {
      e.preventDefault();
      toggle();
    }
  });
})();""".replace("__HOTKEY__", hotkey)
