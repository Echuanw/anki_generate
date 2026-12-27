"""Anki 插件控制器（纯逻辑部分）。

职责：
  - DEFAULT_ADDON_CONFIG：与 config.json 一致的默认配置；
  - load_addon_config(path=None)：读取 config.json 并与默认配置合并，缺失/损坏时回退默认值；
  - extract_card_context(card)：读取当前卡字段（考点标题 / 正面内容 / 反面内容）；
  - register_hooks(gui_hooks_obj)：向 Anki gui_hooks 注册 4 个 hook（幂等）；
  - 正面状态机（T9）：_front_state / reset_front_state / get_front_state，
    handle_js_message 处理 "av:front_toggle"，on_card_will_show 注入正面 UI，
    on_show_question 复位状态并推送 idle。

约束：本模块顶层禁止 import aqt（测试环境无 aqt），需要 aqt 的逻辑一律延迟 import。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from . import front_ui

log = logging.getLogger("anki_voice.controller")

# 与 anki_addon/config.json 保持一致的默认配置。
# auto_click_rating / save_history 默认关闭，对应「仅提示不代点」「结果不留存」决策。
DEFAULT_ADDON_CONFIG: dict = {
    "service_url": "http://127.0.0.1:18765",
    "hotkey": "V",
    "request_timeout": 120,
    "auto_click_rating": False,
    "max_record_seconds": 60,
    "save_history": False,
}


def load_addon_config(path=None) -> dict:
    """加载插件配置。

    path 为 None 时读本包目录下的 config.json；文件缺失或解析失败时返回
    DEFAULT_ADDON_CONFIG 的副本（不崩溃）；否则与默认配置合并后返回。
    """
    cfg_path = Path(path) if path is not None else Path(__file__).resolve().parent / "config.json"
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("config.json 顶层必须是 JSON 对象")
    except (OSError, ValueError) as exc:
        log.warning("读取插件配置失败（%s），使用默认配置：%s", cfg_path, exc)
        return dict(DEFAULT_ADDON_CONFIG)
    merged = dict(DEFAULT_ADDON_CONFIG)
    merged.update(raw)
    return merged


def extract_card_context(card) -> dict:
    """读取当前卡的关键字段，返回统一上下文 dict。

    数据来源：note = card.note()；note.guid；card.ord；
    note["考点标题"] / note["正面内容"] / note["反面内容"]。
    """
    note = card.note()
    return {
        "guid": note.guid,
        "ord": int(getattr(card, "ord", 0)),
        "title": note["考点标题"],
        "front_html": note["正面内容"],
        "back_html": note["反面内容"],
    }


# ---------------------------------------------------------------------------
# 正面状态机（T9）
# ---------------------------------------------------------------------------

_front_state: str = "idle"


def reset_front_state() -> None:
    """复位正面状态为 idle。"""
    global _front_state
    _front_state = "idle"


def get_front_state() -> str:
    """返回当前正面状态。"""
    return _front_state


# ---------------------------------------------------------------------------
# 回调实现
# ---------------------------------------------------------------------------

def on_card_will_show(html: str, card, context: str) -> str:
    """gui_hooks.card_will_show 过滤回调。

    仅当 context == "reviewQuestion" 且 html 为 str 时，在正面注入录音按钮 UI；
    其它情况原样返回 html。
    """
    if context == "reviewQuestion" and isinstance(html, str):
        hotkey = str(load_addon_config().get("hotkey", "V")).lower()
        return html + front_ui.build_front_markup() + "<script>" + front_ui.build_front_script(hotkey) + "</script>"
    return html


def on_show_question(card) -> None:
    """reviewer_did_show_question 回调：复位正面状态并推送 idle。

    aqt/mw 延迟 import；测试环境无 aqt 时安全跳过。
    """
    reset_front_state()
    try:
        from aqt import mw  # 延迟 import：仅 Anki 内可用

        if mw is not None and getattr(mw, "reviewer", None) is not None:
            mw.reviewer.web.eval(
                'window.__avFrontSetState && window.__avFrontSetState("idle", 0);'
            )
    except Exception:  # noqa: BLE001  非 Anki 环境 / reviewer 未就绪时忽略
        log.debug("on_show_question：推送 idle 状态失败（非 Anki 环境可忽略）")


def on_show_answer(card) -> None:
    """reviewer_did_show_answer 回调：反面逻辑属 T11，此处安全空操作。"""
    pass


def handle_js_message(handled, message, context):
    """gui_hooks.webview_did_receive_js_message 过滤回调：pycmd 消息路由。

    - message 非 str 或不以 "av:" 开头 → 原样返回 handled；
    - "av:front_toggle"：idle/submitted → start（进入录音）；recording → stop（提交）；
      更新 _front_state 并返回 (True, {"ok": True, "state": 新状态})；
    - 其它 "av:xxx" → (True, {"ok": False, "error": f"unknown action: {message}"})。
    """
    global _front_state
    if isinstance(message, str) and message.startswith("av:"):
        action = message[3:]
        if action == "front_toggle":
            event = "start" if _front_state in ("idle", "submitted") else "stop"
            _front_state = front_ui.transition(_front_state, event)
            return (True, {"ok": True, "state": _front_state})
        return (True, {"ok": False, "error": f"unknown action: {message}"})
    return handled


# ---------------------------------------------------------------------------
# hook 注册
# ---------------------------------------------------------------------------

# (hook 属性名, 回调函数) 按注册顺序排列。
_HOOK_BINDINGS = (
    ("card_will_show", on_card_will_show),
    ("webview_did_receive_js_message", handle_js_message),
    ("reviewer_did_show_question", on_show_question),
    ("reviewer_did_show_answer", on_show_answer),
)


def register_hooks(gui_hooks_obj) -> list:
    """向传入的 hooks 对象注册回调（列表式 hook，用 .append 追加）。

    - hooks 对象缺少某属性则跳过该 hook，不报错；
    - 幂等：回调已在列表中（fn in lst）则不重复 append；
    - 返回本次实际处理过的 hook 名称列表。
    """
    registered: list = []
    for name, fn in _HOOK_BINDINGS:
        lst = getattr(gui_hooks_obj, name, None)
        if lst is None:
            log.debug("hooks 对象缺少 %s，跳过", name)
            continue
        if fn not in lst:
            lst.append(fn)
        registered.append(name)
    return registered