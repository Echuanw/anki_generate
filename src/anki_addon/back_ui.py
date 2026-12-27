"""反面判分盒子的纯逻辑（不依赖 aqt）。

职责（T11 / F7）：
   - LOADING_STATES：加载阶段状态集合；
   - format_timer(elapsed)：秒数格式化为 mm:ss（向下取整，负数按 0）；
   - verdict_class / verdict_label：逐空判定 → CSS 类名 / 中文标签；
   - render_back_state(state, elapsed, result, error)：渲染反面状态 dict
     （state / text / spinner / led / html），非法 state 抛 ValueError；
   - render_box_html(...)：渲染单一容器 #av-back-box 的 HTML（加载态与结果态
     共用同一容器，只替换内部内容；所有动态文本 html.escape 转义）；
   - resolve_display(entry)：把 controller.TaskStore 条目映射为 (state, result)。

状态文案（docs/语音判题/04_卡片交互模块.md 3.2）：
   checking        → 「检查结果…」            spinner，led blue
   starting_model  → 「启动转写模型中… mm:ss」 spinner，led blue
   transcribing    → 「转写中… mm:ss」        spinner，led blue
   scoring         → 「打分中… mm:ss」        spinner，led blue
   result          → 「判分完成」             无 spinner，led green
   degraded        → 「LLM 不可用，已降级」   无 spinner
   error           → 「转写失败，请检查口令或服务」 无 spinner，led red
   no_record       → 「未录音，本次不判分」   中性灰静态提示，无 spinner，led gray
                     （未录音直接翻面：不调服务，绝不无限转圈）
"""
from __future__ import annotations

from html import escape

# 加载阶段状态（按后台管线顺序）。
LOADING_STATES = ("checking", "starting_model", "transcribing", "scoring")

# 全部合法状态。
_ALL_STATES = LOADING_STATES + ("result", "degraded", "error", "no_record")

# 未录音直接翻面时的中性提示文案（静态、不转圈）。
_NO_RECORD_TEXT = "未录音，本次不判分"

# 加载态文案（不含计时；计时由 .av-stage-timer 单独展示并每秒刷新）。
_LOADING_LABELS = {
    "checking": "检查结果…",
    "starting_model": "启动转写模型中…",
    "transcribing": "转写中…",
    "scoring": "打分中…",
}

# 建议评分按钮名（suggested_button → 中文按钮名）。
_BUTTON_LABELS = {"again": "重来", "good": "良好", "easy": "容易"}

_VERDICT_CLASSES = {"correct": "av-correct", "partial": "av-partial", "wrong": "av-wrong"}
_VERDICT_LABELS = {"correct": "正确", "partial": "部分正确", "wrong": "错误"}


def format_timer(elapsed: float) -> str:
    """秒数格式化为 mm:ss（向下取整到秒，负数按 0）。"""
    if elapsed < 0:
        elapsed = 0.0
    total = int(elapsed)
    return f"{total // 60:02d}:{total % 60:02d}"


def verdict_class(verdict: str) -> str:
    """逐空判定 → CSS 类名；未知判定统一 av-unknown。"""
    return _VERDICT_CLASSES.get(verdict, "av-unknown")


def verdict_label(verdict: str) -> str:
    """逐空判定 → 中文标签；未知判定为「未知」。"""
    return _VERDICT_LABELS.get(verdict, "未知")


def _check_state(state: str) -> str:
    if state not in _ALL_STATES:
        raise ValueError(f"未知反面状态: {state!r}")
    return state


def render_back_state(
    state: str,
    elapsed: float = 0.0,
    result: dict | None = None,
    error: str = "",
) -> dict:
    """渲染反面状态，键严格为 state / text / spinner / led / html。

    result / degraded 需要 result dict；非法 state 抛 ValueError。
    """
    state = _check_state(state)
    timer = format_timer(elapsed)

    if state == "checking":
        text = "检查结果…"
        return {"state": state, "text": text, "spinner": True, "led": "blue",
                "html": render_box_html(state, elapsed, result, error)}
    if state == "starting_model":
        text = f"启动转写模型中… {timer}"
        return {"state": state, "text": text, "spinner": True, "led": "blue",
                "html": render_box_html(state, elapsed, result, error)}
    if state == "transcribing":
        text = f"转写中… {timer}"
        return {"state": state, "text": text, "spinner": True, "led": "blue",
                "html": render_box_html(state, elapsed, result, error)}
    if state == "scoring":
        text = f"打分中… {timer}"
        return {"state": state, "text": text, "spinner": True, "led": "blue",
                "html": render_box_html(state, elapsed, result, error)}
    if state == "result":
        return {"state": state, "text": "判分完成", "spinner": False, "led": "green",
                "html": render_box_html(state, elapsed, result, error)}
    if state == "degraded":
        return {"state": state, "text": "LLM 不可用，已降级", "spinner": False, "led": "green",
                "html": render_box_html(state, elapsed, result, error)}
    if state == "no_record":
        return {"state": state, "text": _NO_RECORD_TEXT, "spinner": False, "led": "gray",
                "html": render_box_html(state, elapsed, result, error)}
    # error
    text = _error_text(error)
    return {"state": state, "text": text, "spinner": False, "led": "red",
            "html": render_box_html(state, elapsed, result, error)}


def _loading_inner_html(state: str, elapsed: float) -> str:
    """加载态内部 HTML：spinner + 阶段文案（+ 计时 span，checking 不显示计时）。

    计时放进独立的 `.av-stage-timer`（带 data-elapsed 起始秒数），由注入的
    `build_back_tick_script()` 每 250ms 刷新 mm:ss；避免整段文案无法单独更新。
    """
    label = _LOADING_LABELS[state]
    timer_html = ""
    if state != "checking":
        sec = max(float(elapsed), 0.0)
        timer_html = (
            ' <span class="av-stage-timer" data-elapsed="'
            + f'{sec:.3f}">{escape(format_timer(sec))}</span>'
        )
    return (
        '<div class="av-loading">'
        '<div class="av-spinner" aria-hidden="true"></div>'
        f'<span class="av-stage-text">{escape(label)}{timer_html}</span>'
        "</div>"
    )


def build_back_tick_script() -> str:
    """反面加载态计时器 JS（自执行）：每 250ms 刷新 .av-stage-timer 的 mm:ss。

    - 先清除上一次注册的 window.__avBackTimer，避免定时器叠加；
    - 仅当 #av-back-box 的 data-state 属于加载态且存在 .av-stage-timer 时启动；
    - 起始秒数取计时 span 的 data-elapsed（Python 端传入），按真实时间递增；
    - 盒子被移除或替换为非加载态（结果/错误/未录音）时自动停止并清理。
    """
    return """(function() {
  if (window.__avBackTimer) { clearInterval(window.__avBackTimer); window.__avBackTimer = null; }
  var box = document.getElementById("av-back-box");
  if (!box) { return; }
  var st = box.getAttribute("data-state") || "";
  if (["checking", "starting_model", "transcribing", "scoring"].indexOf(st) < 0) { return; }
  var el = box.querySelector(".av-stage-timer");
  if (!el) { return; }
  var base = parseFloat(el.getAttribute("data-elapsed") || "0");
  if (!isFinite(base) || base < 0) { base = 0; }
  var startTs = Date.now() - base * 1000;
  function fmt(sec) {
    if (sec < 0) { sec = 0; }
    var t = Math.floor(sec);
    var m = Math.floor(t / 60);
    var s = t % 60;
    return (m < 10 ? "0" + m : "" + m) + ":" + (s < 10 ? "0" + s : "" + s);
  }
  function tick() {
    var curBox = document.getElementById("av-back-box");
    var cur = curBox ? curBox.querySelector(".av-stage-timer") : null;
    if (!cur) { clearInterval(window.__avBackTimer); window.__avBackTimer = null; return; }
    cur.textContent = fmt((Date.now() - startTs) / 1000);
  }
  tick();
  window.__avBackTimer = setInterval(tick, 250);
})();"""


def _result_inner_html(result: dict | None, degraded: bool) -> str:
    """结果态内部 HTML：标题 + 逐空判分（仅部分正确/错误）+ 总体结论 + 建议评分（+ 降级标注）。

    不显示识别原文（transcript）；判定为 correct 的空整行不显示，只保留需要关注的空。
    """
    result = result if isinstance(result, dict) else {}
    parts: list = ['<div class="av-head"><span class="av-head-title">逐空判分</span></div>']

    for item in result.get("results") or []:
        if not isinstance(item, dict):
            continue
        verdict = str(item.get("verdict", "") or "")
        if verdict == "correct":
            continue  # 正确的空不展示，避免刷屏；总体结论里已含答对数量
        blank = item.get("blank")
        expected = str(item.get("expected", "") or "")
        reason = str(item.get("reason", "") or "")
        cls = verdict_class(verdict)
        label = verdict_label(verdict)
        parts.append(
            f'<div class="av-item {cls}">'
            f'<span class="av-item-blank">第{escape(str(blank))}空</span>'
            f'<span class="av-item-expected">标准答案：{escape(expected)}</span>'
            f'<span class="av-item-verdict">{escape(label)}</span>'
            f'<span class="av-item-reason">{escape(reason)}</span>'
            "</div>"
        )

    summary = str(result.get("summary", "") or "")
    parts.append(f'<div class="av-summary">{escape(summary)}</div>')

    suggested = str(result.get("suggested_button", "") or "")
    btn_label = _BUTTON_LABELS.get(suggested, suggested)
    if btn_label:
        parts.append(
            f'<div class="av-suggested">建议评分：{escape(btn_label)}</div>'
        )

    if degraded:
        parts.append('<div class="av-degraded">LLM 不可用，已降级</div>')

    return "".join(parts)


def _error_text(error) -> str:
    """按错误来源区分失败文案。

    - error 为 dict：code == "SERVICE_UNAVAILABLE" / "AUTH_FAILED" / "RECORD_FAILED" 用专属文案；
      其余用通用文案，message 非空时附（message）。
    - error 为普通字符串：通用文案 + 非空时附（字符串）。
    - error 为空：通用文案。
    """
    generic = "转写失败，请检查口令或服务"
    if isinstance(error, dict):
        code = str(error.get("code") or "")
        message = str(error.get("message") or "")
        if code == "SERVICE_UNAVAILABLE":
            return "判分服务未启动，请先运行 scripts\\voice_start_service.bat"
        if code == "AUTH_FAILED":
            return "evoice 口令失效，请检查本地口令配置"
        if code == "RECORD_FAILED":
            base = "录音失败，请检查麦克风设备"
            return f"{base}（{message}）" if message else base
        if message:
            return f"{generic}（{message}）"
        return generic
    if error:
        return f"{generic}（{error}）"
    return generic


def _error_inner_html(error) -> str:
    """异常态内部 HTML。"""
    text = _error_text(error)
    return f'<div class="av-error">{escape(text)}</div>'


def render_box_html(
    state: str,
    elapsed: float = 0.0,
    result: dict | None = None,
    error: str = "",
) -> str:
    """渲染单一容器 #av-back-box 的完整 HTML。

    根元素唯一：`<div id="av-back-box" class="av-box" data-state="{state}">…</div>`；
    加载态与结果态共用同一容器，只替换内部内容；所有动态文本 html.escape 转义。
    """
    state = _check_state(state)

    if state in LOADING_STATES:
        inner = _loading_inner_html(state, elapsed)
    elif state in ("result", "degraded"):
        inner = _result_inner_html(result, degraded=(state == "degraded"))
    elif state == "no_record":
        inner = f'<div class="av-norecord" style="color:#888;">{escape(_NO_RECORD_TEXT)}</div>'
    else:  # error
        inner = _error_inner_html(error)

    return (
        f'<div id="av-back-box" class="av-box" data-state="{state}">{inner}</div>'
    )


def resolve_display(entry: dict | None) -> tuple:
    """把 TaskStore 条目映射为 (state, result)。

    - None                          → ("no_record", None)（未录音：中性提示，不转圈）
    - {"status": "pending"}         → ("starting_model", None)
    - {"status": "ready", "result"} → ("degraded", r) 若 r.get("degraded")，否则 ("result", r)
    - {"status": "failed", ...}     → ("error", None)（任何失败码都落到该文案）
    """
    if entry is None:
        return ("no_record", None)
    status = entry.get("status")
    if status == "pending":
        return ("starting_model", None)
    if status == "ready":
        result = entry.get("result")
        if isinstance(result, dict) and result.get("degraded"):
            return ("degraded", result)
        return ("result", result)
    # failed 或未知状态：保留 code/message 供渲染层区分文案，避免无限转圈。
    return ("error", {"code": str(entry.get("code") or "ERROR"),
                      "message": str(entry.get("message") or "")})