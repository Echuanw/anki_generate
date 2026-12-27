"""Anki 插件控制器（纯逻辑部分）。

职责：
  - DEFAULT_ADDON_CONFIG：与 config.json 一致的默认配置；
  - load_addon_config(path=None)：读取 config.json 并与默认配置合并，缺失/损坏时回退默认值；
  - extract_card_context(card)：读取当前卡字段（考点标题 / 正面内容 / 反面内容）；
  - register_hooks(gui_hooks_obj)：向 Anki gui_hooks 注册 4 个 hook（幂等）；
  - 正面状态机（T9）：idle(待机) → recording(录音中) → confirming(待确认) →
    submitted(已提交) / idle；handle_js_message 处理：
      av:front_toggle        idle 开始录音 / recording 停止（进入待确认）
      av:front_stop          仅 recording 有效：松开快捷键（长按 Alt）停止录音 → 待确认
      av:front_confirm_yes   待确认点「是」：提交本次录音去转写判分 → 已提交
      av:front_confirm_no    待确认点「否」：丢弃本次录音（不提交）→ 待机
    on_card_will_show 注入正面 UI；on_show_question 复位/恢复状态并推送；
    待确认/录音中翻面或切卡均按「否」处理（丢弃、不提交）。
  - 后台任务管理（T10 / F7）：TaskStore（以 (guid, ord) 为键缓存判分状态）、
    TaskManager（分阶段：start_recording 开启录音并暂存 → stop 停止 →
    submit_recording 确认提交转写判分 / discard 丢弃）。
  - 反面判分接线（T11 / F7）：模块级 TaskManager 单例（set_task_manager /
    get_task_manager，延迟构造）、on_show_answer(card) 注入/更新单一容器 #av-back-box。

约束：本模块顶层禁止 import aqt（测试环境无 aqt），需要 aqt 的逻辑一律延迟 import。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from pathlib import Path

from . import back_ui
from . import front_ui
from . import ui_style
from .client import ServiceError

log = logging.getLogger("anki_voice.controller")

# 与 anki_addon/config.json 保持一致的默认配置。
# auto_click_rating / save_history 默认关闭，对应「仅提示不代点」「结果不留存」决策。
DEFAULT_ADDON_CONFIG: dict = {
    "service_url": "http://127.0.0.1:18765",
    "hotkey": "Alt",
    "request_timeout": 420,
    "auto_click_rating": False,
    "max_record_seconds": 300,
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
# 当前正面正在处理的卡片键（guid:ord），用于判断后台回调是否属于当前卡
_front_card_key: str | None = None
# 当前是否已翻到反面（on_show_question=False / on_show_answer=True）。
# 后台任务完成时若仍在正面，绝不向正面注入反面判分盒（会剧透），只更新正面状态。
_showing_answer: bool = False


def reset_front_state() -> None:
    """复位正面状态为 idle（并清除当前卡键）。"""
    global _front_state, _front_card_key
    _front_state = "idle"
    _front_card_key = None


def get_front_state() -> str:
    """返回当前正面状态。"""
    return _front_state


def _card_key_of(card) -> str | None:
    """从卡片对象取缓存键 guid:ord；失败返回 None。"""
    if card is None:
        return None
    try:
        ctx = extract_card_context(card)
        return TaskStore._key(ctx["guid"], ctx["ord"])
    except Exception:  # noqa: BLE001
        return None


def _entry_for_card(card) -> dict | None:
    """读当前卡在 TaskStore 的条目；无 card / 无条目返回 None。"""
    key = _card_key_of(card)
    if key is None:
        return None
    try:
        raw_guid, _, raw_ord = key.rpartition(":")
        return get_task_manager().store.get(raw_guid, int(raw_ord))
    except Exception:  # noqa: BLE001
        return None


def _discard_by_key(key: str | None) -> bool:
    """作废 key 对应卡的录音/结果（丢弃，不提交）；key 为空返回 False。"""
    if not key:
        return False
    raw_guid, sep, raw_ord = key.rpartition(":")
    if not sep:
        return False
    try:
        ord_ = int(raw_ord)
    except ValueError:
        return False
    try:
        return bool(get_task_manager().discard(raw_guid, ord_))
    except Exception:  # noqa: BLE001
        log.debug("discard：作废录音失败（已忽略）")
        return False


def _discard_by_card(card) -> bool:
    """按卡片作废录音/结果；card 不可用时退回 _front_card_key。"""
    return _discard_by_key(_card_key_of(card) or _front_card_key)


# ---------------------------------------------------------------------------
# 回调实现
# ---------------------------------------------------------------------------

def on_card_will_show(html: str, card, context: str) -> str:
    """gui_hooks.card_will_show 过滤回调。

    - context == "reviewQuestion"：追加注入样式（ui_style）+ 正面录音条 + 正面脚本；
    - context == "reviewAnswer"：仅追加注入样式（反面判分盒由 on_show_answer 注入，
      样式需随反面 HTML 一起进入 WebView 才生效）；
    - 其它情况原样返回 html。
    """
    if not isinstance(html, str):
        return html
    if context == "reviewQuestion":
        hotkey = str(load_addon_config().get("hotkey", "Alt")).lower()
        return (
            html
            + ui_style.build_ui_style()
            + front_ui.build_front_markup(hotkey)
            + "<script>"
            + front_ui.build_front_script(hotkey)
            + "</script>"
        )
    if context == "reviewAnswer":
        return html + ui_style.build_ui_style()
    return html


def on_show_question(card) -> None:
    """reviewer_did_show_question 回调：处理上一张卡未确认的录音，复位并推送正面状态。

    - 上一状态是 recording / confirming（切卡）：按「否」处理（丢弃、不提交）；
    - 当前卡若此前已提交过（缓存 pending/ready）：正面显示已提交外观（灰按钮），
      否则恢复普通待机（按钮可点）；
    - aqt/mw 延迟 import；测试环境无 aqt 时安全跳过。
    """
    global _showing_answer, _front_state, _front_card_key
    _showing_answer = False
    prev_state = _front_state
    prev_key = _front_card_key
    if prev_state in ("recording", "confirming"):
        _discard_by_key(prev_key)
    reset_front_state()
    entry = _entry_for_card(card)
    if entry is not None and entry.get("status") in ("pending", "ready"):
        key = _card_key_of(card)
        if key is not None:
            _front_state = "submitted"
            _front_card_key = key
    _push_front_state(_front_state, 0.0)


def on_show_answer(card) -> None:
    """reviewer_did_show_answer 回调：向反面注入/更新判分盒子（T11）。

    - 若仍在 recording / confirming（未确认提交）：按「否」处理——丢弃录音、不提交，正面复位；
    - 读 TaskStore 缓存条目 → back_ui.resolve_display → render_box_html，
      通过 mw.reviewer.web.eval 幂等替换单一容器 #av-back-box（不存在则追加到
      #qa 容器，存在则替换其 outerHTML，绝不产生第二个盒子）。
    非 Anki 环境（无 aqt/mw）静默返回。
    """
    global _showing_answer
    _showing_answer = True
    if _front_state in ("recording", "confirming"):
        _discard_by_card(card)
        reset_front_state()
    try:
        from aqt import mw  # 延迟 import：仅 Anki 内可用

        if mw is None or getattr(mw, "reviewer", None) is None:
            return
        ctx = extract_card_context(card)
        tm = get_task_manager()
        entry = tm.store.get(ctx["guid"], ctx["ord"])
        # 翻面首屏：对 pending 条目实时探测一次真实阶段与分片进度，保证首行
        # 「启动转写模型中 / 转写中 (x/x)」与模型实际就绪状态一致；探测失败则沿用缓存。
        if isinstance(entry, dict) and entry.get("status") == "pending":
            apply_probe = getattr(tm, "_apply_stage_probe", None)
            if callable(apply_probe):
                with getattr(tm, "_ids_lock", threading.Lock()):
                    rid = getattr(tm, "_request_ids", {}).get(
                        TaskStore._key(ctx["guid"], ctx["ord"])
                    )
                if rid:
                    apply_probe(ctx["guid"], ctx["ord"], rid)
                    entry = tm.store.get(ctx["guid"], ctx["ord"])
        _eval_back_box(_render_back_entry(entry))
    except Exception:  # noqa: BLE001  非 Anki 环境 / reviewer 未就绪时忽略
        log.debug("on_show_answer：注入反面判分盒子失败（非 Anki 环境可忽略）")


def handle_js_message(handled, message, context):
    """gui_hooks.webview_did_receive_js_message 过滤回调：pycmd 消息路由。

    - message 非 str 或不以 "av:" 开头 → 原样返回 handled；
    - "av:front_toggle"：idle → 开始录音（状态 recording，并发起后台录音）；
      recording → 停止（状态 confirming 待确认，并通知服务立即停止录音）；
      confirming / submitted → 忽略（不改变状态）；
    - "av:front_stop"：仅 recording 有效——与 toggle 的停止分支相同（长按 Alt 松开时发送）；
      idle / confirming / submitted → 忽略，返回 ok=False；
    - "av:front_confirm_yes"：仅 confirming 有效——提交本次录音去转写判分 → submitted；
      提交不可用（无卡片/无录音）时丢弃并复位 idle，返回 ok=False；
    - "av:front_confirm_no"：仅 confirming 有效——丢弃本次录音（不提交、不转写）→ idle；
    - 其它 "av:xxx" → (True, {"ok": False, "error": f"unknown action: {message}"})。
    """
    global _front_state, _front_card_key
    if isinstance(message, str) and message.startswith("av:"):
        action = message[3:]
        card = getattr(context, "card", None) if context is not None else None
        if action == "front_toggle":
            if _front_state == "idle":
                _start_recording(card)
                _push_front_state(_front_state, 0.0)
                return (True, {"ok": True, "state": _front_state})
            if _front_state == "recording":
                _stop_recording(card)
                return (True, {"ok": True, "state": _front_state})
            # confirming / submitted：主按钮不可用，点击/快捷键不生效
            return (True, {"ok": True, "state": _front_state})
        if action == "front_stop":
            if _front_state != "recording":
                return (True, {"ok": False, "state": _front_state})
            _stop_recording(card)
            return (True, {"ok": True, "state": _front_state})
        if action == "front_confirm_yes":
            if _front_state != "confirming":
                return (True, {"ok": False, "state": _front_state})
            if not _submit_confirmed(card):
                _discard_by_card(card)
                reset_front_state()
                _push_front_state(_front_state, 0.0)
                return (True, {"ok": False, "state": _front_state})
            _front_state = front_ui.transition(_front_state, "yes")
            _push_front_state(_front_state, 0.0)
            return (True, {"ok": True, "state": _front_state})
        if action == "front_confirm_no":
            if _front_state != "confirming":
                return (True, {"ok": False, "state": _front_state})
            _front_state = front_ui.transition(_front_state, "no")
            _discard_by_card(card)
            _front_card_key = None
            _push_front_state(_front_state, 0.0)
            return (True, {"ok": True, "state": _front_state})
        return (True, {"ok": False, "error": f"unknown action: {message}"})
    return handled


def _stop_recording(card) -> None:
    """recording → confirming：停止录音并通知服务立即收尾（不提交）。"""
    global _front_state
    _front_state = front_ui.transition(_front_state, "stop")
    _push_front_state(_front_state, 0.0)
    if card is not None:
        try:
            _request_stop(card)  # 手动停止：后台通知服务立即结束录音
        except Exception:  # noqa: BLE001  通知失败不影响 UI
            log.debug("停止录音：通知服务失败（已忽略）")


def _start_recording(card) -> None:
    """idle → recording：记录当前卡键并在后台开启一轮录音（无 card 时仅推进 UI 状态）。"""
    global _front_state, _front_card_key
    _front_state = front_ui.transition(_front_state, "start")
    if card is None:
        return
    key = _card_key_of(card)
    if key is None:
        return
    _front_card_key = key
    try:
        ctx = extract_card_context(card)
        get_task_manager().start_recording(
            ctx["guid"],
            ctx["ord"],
            max_seconds=load_addon_config()["max_record_seconds"],
        )
    except Exception:  # noqa: BLE001  发起录音失败不影响 UI
        log.debug("start_recording：发起后台录音失败（已忽略）")


def _submit_confirmed(card) -> bool:
    """confirming 点「是」：提交本次录音去转写判分；受理返回 True。"""
    if card is None:
        return False
    try:
        ctx = extract_card_context(card)
        tm = get_task_manager()
        return bool(
            tm.submit_recording(ctx["guid"], ctx["ord"], ctx["front_html"], ctx["back_html"])
        )
    except Exception:  # noqa: BLE001
        log.debug("submit_confirmed：提交录音失败（已忽略）")
        return False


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


# 已注册过的 hooks 对象（按对象身份判重）。
# 真实 Anki 26.x 的 gui_hooks.card_will_show 等是 Filter 对象：只有 append/remove/count，
# 不可迭代也不支持 `fn in obj`，因此不能用成员判断做幂等。
_REGISTERED_HOOK_OBJECTS: list = []


def register_hooks(gui_hooks_obj) -> list:
    """向传入的 hooks 对象注册回调（Filter/列表式 hook，均用 .append 追加）。

    - hooks 对象缺少某属性则跳过该 hook，不报错；
    - 幂等：同一 hooks 对象只注册一次（按对象身份判重，兼容不可迭代的 Filter hook）；
    - 返回本次实际注册过的 hook 名称列表。
    """
    if any(obj is gui_hooks_obj for obj in _REGISTERED_HOOK_OBJECTS):
        return []
    _REGISTERED_HOOK_OBJECTS.append(gui_hooks_obj)

    registered: list = []
    for name, fn in _HOOK_BINDINGS:
        lst = getattr(gui_hooks_obj, name, None)
        if lst is None:
            log.debug("hooks 对象缺少 %s，跳过", name)
            continue
        lst.append(fn)
        registered.append(name)
    return registered


# ---------------------------------------------------------------------------
# 后台任务管理（T10 / F7）
# ---------------------------------------------------------------------------

class TaskStore:
    """以 (guid, ord) 为键缓存判分任务状态与结果。

    条目结构：
      pending → {"status": "pending"} 或
                {"status": "pending", "stage": "starting_model" | "transcribing" | "scoring"}
      ready   → {"status": "ready", "result": <判分 JSON dict>}
      failed  → {"status": "failed", "code": str, "message": str}

    真实运行还会写入逐行时间线 timeline（已完成阶段 + 当前进行中阶段，含耗时与分片进度）
    与 progress=[已完成分片, 总分片]，供反面「逐行 append」渲染；缺省时 back_ui
    回落单行渲染并默认 "starting_model"，兼容旧条目与既有测试契约。

    线程安全：内部用一把锁保护读写（后台线程写、主线程读）。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._data: dict = {}

    @staticmethod
    def _key(guid, ord_) -> str:
        return f"{guid}:{ord_}"

    def get(self, guid, ord_) -> dict | None:
        """返回条目副本；不存在返回 None。"""
        with self._lock:
            entry = self._data.get(self._key(guid, ord_))
            return dict(entry) if entry is not None else None

    def set_pending(self, guid, ord_, stage: str | None = None) -> None:
        entry: dict = {"status": "pending"}
        if stage in ("starting_model", "transcribing", "scoring"):
            entry["stage"] = stage
        with self._lock:
            self._data[self._key(guid, ord_)] = entry

    def set_stage(self, guid, ord_, stage: str) -> bool:
        """更新 pending 条目的真实阶段；仅当阶段确实变化且仍为 pending 时返回 True。"""
        if stage not in ("starting_model", "transcribing", "scoring"):
            return False
        with self._lock:
            entry = self._data.get(self._key(guid, ord_))
            if not isinstance(entry, dict) or entry.get("status") != "pending":
                return False
            if entry.get("stage") == stage:
                return False
            entry["stage"] = stage
            return True

    def update_stage_info(
        self,
        guid,
        ord_,
        stage: str,
        done_chunks=None,
        total_chunks=None,
        now: float | None = None,
    ) -> bool:
        """按真实阶段与分片进度推进 pending 条目的逐行时间线；返回是否发生变化。

        - 阶段变化时：把当前 active 行标记为 done 并结算耗时，追加新的 active 行；
        - 同阶段时：刷新 active 行耗时（data-elapsed 基准）与分片进度 (x/x)；
        - 仅在阶段切换 / 分片进度变化 / 首次建立时间线时返回 True，避免无谓重绘。
        """
        if stage not in ("starting_model", "transcribing", "scoring"):
            return False
        if now is None:
            now = time.monotonic()
        with self._lock:
            entry = self._data.get(self._key(guid, ord_))
            if not isinstance(entry, dict) or entry.get("status") != "pending":
                return False
            tl = [dict(r) for r in (entry.get("timeline") or []) if isinstance(r, dict)]
            changed = False
            if tl and not tl[-1].get("done") and tl[-1].get("stage") != stage:
                prev = tl[-1]
                start = prev.get("started_at", now)
                prev["done"] = True
                try:
                    prev["elapsed"] = max(0.0, now - float(start))
                except (TypeError, ValueError):
                    prev["elapsed"] = 0.0
                prev.pop("started_at", None)
                changed = True
            if not tl or tl[-1].get("stage") != stage or tl[-1].get("done"):
                tl.append({"stage": stage, "done": False, "started_at": now, "elapsed": 0.0})
                changed = True
            cur = tl[-1]
            start = cur.get("started_at", now)
            try:
                cur["elapsed"] = max(0.0, now - float(start))
            except (TypeError, ValueError):
                cur["elapsed"] = 0.0
            if stage == "transcribing" and done_chunks is not None and total_chunks is not None:
                try:
                    d, t = int(done_chunks), int(total_chunks)
                except (TypeError, ValueError):
                    d, t = None, None
                if d is not None and t is not None and (cur.get("done_chunks"), cur.get("total_chunks")) != (d, t):
                    cur["done_chunks"], cur["total_chunks"] = d, t
                    changed = True
            if entry.get("stage") != stage:
                entry["stage"] = stage
                changed = True
            entry["timeline"] = tl
            if stage == "transcribing" and cur.get("done_chunks") is not None:
                entry["progress"] = [cur["done_chunks"], cur["total_chunks"]]
            return changed

    def set_ready(self, guid, ord_, result: dict) -> None:
        with self._lock:
            self._data[self._key(guid, ord_)] = {"status": "ready", "result": result}

    def set_failed(self, guid, ord_, code: str, message: str) -> None:
        with self._lock:
            self._data[self._key(guid, ord_)] = {
                "status": "failed",
                "code": code,
                "message": message,
            }

    def is_active(self, guid, ord_) -> bool:
        """pending / ready 视为活跃（True）；failed / 不存在视为非活跃（False）。"""
        with self._lock:
            entry = self._data.get(self._key(guid, ord_))
        if entry is None:
            return False
        return entry.get("status") in ("pending", "ready")

    def remove(self, guid, ord_) -> bool:
        """删除条目；返回是否曾存在。"""
        with self._lock:
            return self._data.pop(self._key(guid, ord_), None) is not None

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class TaskManager:
    """分阶段管理后台录音与判分任务。

    流程：start_recording（录音并暂存）→ stop（手动停）→
          submit_recording（确认提交：转写+判分）或 discard（丢弃，不提交）。

    - start_recording(guid, ord_, max_seconds=None) -> True：
        生成 request_id 并记为该卡当前请求；异步调用 client.start_recording；
        录音结束（手动停/静音 30 秒/达上限）后回调 on_update(guid, ord_, "recorded", {"request_id": rid})；
        录音失败按 AUTH_FAILED / ServiceError / ERROR 记失败并回调；
    - stop(guid, ord_) -> bool：调用 client.stop_recording(rid)（失败吞掉返回 False）；
    - submit_recording(guid, ord_, front_html, back_html) -> bool：
        无当前请求或缓存已活跃（pending/ready）返回 False；否则置 pending 并异步调用
        client.submit_recording(rid, ...)：成功 set_ready + 回调 ready；
        AUTH_FAILED 额外触发 on_auth_failed 一次；其它失败记 failed + 回调 failed；
    - discard(guid, ord_) -> bool：
        作废本轮录音/结果——任务代号递增（使在途任务回调失效）+ 删缓存条目 +
        清 request_id 并通知 client.discard_recording(rid)（run_async 时在后台线程发送）；
        返回是否有缓存或在途请求被作废；
    - 每次 submit/discard 都会改变任务代号，旧任务晚到的结果一律丢弃，不会覆盖新结果。
    """

    def __init__(
        self,
        client,
        store: TaskStore | None = None,
        on_update=None,
        on_auth_failed=None,
        run_async: bool = True,
        max_seconds: float = 300,
        id_factory=None,
    ):
        self.client = client
        self.store = store if store is not None else TaskStore()
        self.on_update = on_update
        self.on_auth_failed = on_auth_failed
        self.run_async = run_async
        self.max_seconds = max_seconds
        # 每次录音生成一个 request_id，供录音/停止/提交/丢弃各接口关联同一次录音
        self.id_factory = id_factory or (lambda: uuid.uuid4().hex)
        self._request_ids: dict = {}
        # 每个卡键的「任务代号」：start_recording / discard 递增；
        # 在途任务完成时代号不匹配 → 丢弃结果（不写缓存、不回调）
        self._epochs: dict = {}
        self._ids_lock = threading.Lock()

    def _is_stale(self, key: str, epoch) -> bool:
        with self._ids_lock:
            return self._epochs.get(key) != epoch

    def start_recording(self, guid, ord_, max_seconds=None) -> bool:
        """开启一轮录音（只录音并暂存，不转写不判分）；返回 True。"""
        key = TaskStore._key(guid, ord_)
        with self._ids_lock:
            epoch = self._epochs.get(key, 0) + 1
            self._epochs[key] = epoch
            request_id = self.id_factory()
            self._request_ids[key] = request_id
        self.store.remove(guid, ord_)  # 新一轮录音：清掉该卡旧缓存
        ms = max_seconds if max_seconds is not None else self.max_seconds
        args = (guid, ord_, request_id, ms, epoch)
        if self.run_async:
            threading.Thread(target=self._run_start, args=args, daemon=True).start()
        else:
            self._run_start(*args)
        return True

    def stop(self, guid, ord_) -> bool:
        """通知服务立即停止该卡进行中的录音（无当前请求/调用失败返回 False）。"""
        key = TaskStore._key(guid, ord_)
        with self._ids_lock:
            request_id = self._request_ids.get(key)
        if not request_id:
            return False
        try:
            self.client.stop_recording(request_id)
            return True
        except Exception as exc:  # noqa: BLE001  停止录音失败不应抛出
            log.debug("停止录音请求失败（guid=%s, ord=%s）：%s", guid, ord_, exc)
            return False

    def _probe_stage_info(self, request_id: str) -> dict | None:
        """向服务端查询提交的真实阶段与分片进度；无能力或失败返回 None（降级）。

        返回 {"stage", "done_chunks", "total_chunks", "now"}；后两字段旧服务端
        可能缺失（为 None），此时仅按阶段推进时间线，不展示 (x/x)。
        """
        probe = getattr(self.client, "record_stage", None)
        if not callable(probe):
            return None
        try:
            data = probe(request_id)
        except Exception as exc:  # noqa: BLE001  阶段查询失败不应影响判分主流程
            log.debug("查询真实阶段失败（已忽略）：%s", exc)
            return None
        if isinstance(data, dict) and data.get("stage") in (
            "starting_model", "transcribing", "scoring"
        ):
            return {
                "stage": str(data["stage"]),
                "done_chunks": data.get("done_chunks"),
                "total_chunks": data.get("total_chunks"),
                "now": time.monotonic(),
            }
        return None

    def _probe_stage(self, request_id: str) -> str | None:
        """仅返回真实阶段字符串（兼容旧调用/测试契约）。"""
        info = self._probe_stage_info(request_id)
        return info["stage"] if info is not None else None

    def _apply_stage_probe(self, guid, ord_, request_id: str) -> dict | None:
        """探测一次服务端阶段与分片进度，并推进 TaskStore 的逐行时间线。"""
        info = self._probe_stage_info(request_id)
        if info is None:
            return None
        self.store.update_stage_info(
            guid,
            ord_,
            info["stage"],
            done_chunks=info.get("done_chunks"),
            total_chunks=info.get("total_chunks"),
            now=info["now"],
        )
        return info

    def _poll_stage(self, guid, ord_, request_id: str, epoch) -> None:
        """后台轮询真实阶段与分片进度：变化时更新缓存并回调 on_update("stage")。

        退出条件：任务代号失效（discard/新一轮录音）、条目不再是 pending、或超时兜底。
        """
        key = TaskStore._key(guid, ord_)
        deadline = time.monotonic() + 420.0
        while time.monotonic() < deadline:
            if self._is_stale(key, epoch):
                return
            entry = self.store.get(guid, ord_)
            if not isinstance(entry, dict) or entry.get("status") != "pending":
                return
            info = self._probe_stage_info(request_id)
            if info and self.store.update_stage_info(
                guid,
                ord_,
                info["stage"],
                done_chunks=info.get("done_chunks"),
                total_chunks=info.get("total_chunks"),
                now=info["now"],
            ):
                if self.on_update is not None:
                    self.on_update(guid, ord_, "stage", info)
            time.sleep(0.4)

    def submit_recording(self, guid, ord_, front_html: str, back_html: str) -> bool:
        """确认提交本次录音：对暂存录音转写 + 判分；已受理返回 True。"""
        key = TaskStore._key(guid, ord_)
        with self._ids_lock:
            request_id = self._request_ids.get(key)
            epoch = self._epochs.get(key)
        if not request_id or epoch is None:
            return False
        if self.store.is_active(guid, ord_):
            return False
        self.store.set_pending(guid, ord_)
        # 提交瞬间先探测一次真实阶段与分片进度，保证翻面首屏即与模型就绪状态一致
        self._apply_stage_probe(guid, ord_, request_id)
        args = (guid, ord_, request_id, front_html, back_html, epoch)
        if self.run_async:
            threading.Thread(target=self._run_submit, args=args, daemon=True).start()
            threading.Thread(
                target=self._poll_stage, args=(guid, ord_, request_id, epoch), daemon=True
            ).start()
        else:
            self._run_submit(*args)
        return True

    def discard(self, guid, ord_) -> bool:
        """作废该卡当前录音/结果（丢弃不提交）：删缓存 + 在途任务失效 + 通知服务丢弃音频。"""
        key = TaskStore._key(guid, ord_)
        with self._ids_lock:
            self._epochs[key] = self._epochs.get(key, 0) + 1
            request_id = self._request_ids.pop(key, None)
        removed = self.store.remove(guid, ord_)
        had = removed or request_id is not None
        if request_id:
            def _send() -> None:
                try:
                    self.client.discard_recording(request_id)
                except Exception as exc:  # noqa: BLE001  丢弃通知失败不影响本地状态
                    log.debug("丢弃录音请求失败（已忽略）：%s", exc)

            if self.run_async:
                threading.Thread(target=_send, daemon=True).start()
            else:
                _send()
        return had

    def _run_start(self, guid, ord_, request_id, max_seconds, epoch) -> None:
        """录音阶段执行体：调用 client.start_recording，结束后回调 recorded。"""
        key = TaskStore._key(guid, ord_)
        try:
            res = self.client.start_recording(request_id, max_seconds)
            if self._is_stale(key, epoch):
                return
            if isinstance(res, dict) and res.get("discarded"):
                return  # 服务端已丢弃（如被取消），不再进入待确认
            if self.on_update is not None:
                self.on_update(guid, ord_, "recorded", {"request_id": request_id})
        except ServiceError as exc:
            if self._is_stale(key, epoch):
                return
            self.store.set_failed(guid, ord_, exc.code, exc.message)
            if exc.code == "AUTH_FAILED" and self.on_auth_failed is not None:
                self.on_auth_failed(exc)
            if self.on_update is not None:
                self.on_update(guid, ord_, "failed", self.store.get(guid, ord_))
        except Exception as exc:  # noqa: BLE001  兜底：任何异常都记为失败，不抛出
            if self._is_stale(key, epoch):
                return
            log.warning("录音任务异常（guid=%s, ord=%s）：%s", guid, ord_, exc)
            self.store.set_failed(guid, ord_, "ERROR", str(exc))
            if self.on_update is not None:
                self.on_update(guid, ord_, "failed", self.store.get(guid, ord_))

    def _run_submit(self, guid, ord_, request_id, front_html, back_html, epoch) -> None:
        """确认提交执行体：调用 client.submit_recording，写缓存并回调 ready/failed。"""
        key = TaskStore._key(guid, ord_)
        try:
            result = self.client.submit_recording(request_id, front_html, back_html)
            if self._is_stale(key, epoch):
                return
            self.store.set_ready(guid, ord_, result)
            if self.on_update is not None:
                self.on_update(guid, ord_, "ready", result)
        except ServiceError as exc:
            if self._is_stale(key, epoch):
                return
            self.store.set_failed(guid, ord_, exc.code, exc.message)
            if exc.code == "AUTH_FAILED" and self.on_auth_failed is not None:
                self.on_auth_failed(exc)
            if self.on_update is not None:
                self.on_update(guid, ord_, "failed", self.store.get(guid, ord_))
        except Exception as exc:  # noqa: BLE001  兜底：任何异常都记为失败，不抛出
            if self._is_stale(key, epoch):
                return
            log.warning("判分任务异常（guid=%s, ord=%s）：%s", guid, ord_, exc)
            self.store.set_failed(guid, ord_, "ERROR", str(exc))
            if self.on_update is not None:
                self.on_update(guid, ord_, "failed", self.store.get(guid, ord_))
        finally:
            with self._ids_lock:
                if self._request_ids.get(key) == request_id:
                    self._request_ids.pop(key, None)


# ---------------------------------------------------------------------------
# 反面判分接线（T11 / F7）
# ---------------------------------------------------------------------------

_task_manager: "TaskManager | None" = None


def set_task_manager(tm) -> None:
    """设置模块级 TaskManager 单例；传 None 复位（测试用）。"""
    global _task_manager
    _task_manager = tm


def get_task_manager():
    """返回模块级 TaskManager 单例；首次调用时按配置延迟构造。

    构造：VoiceServiceClient(service_url, timeout=request_timeout) +
    TaskManager(client, on_update=..., on_auth_failed=..., run_async=True,
    max_seconds=max_record_seconds)。
    """
    global _task_manager
    if _task_manager is None:
        from .client import VoiceServiceClient  # 延迟 import：避免测试期构造副作用

        cfg = load_addon_config()
        client = VoiceServiceClient(cfg["service_url"], timeout=cfg["request_timeout"])
        _task_manager = TaskManager(
            client,
            on_update=_on_task_update,
            on_auth_failed=_on_auth_failed,
            run_async=True,
            max_seconds=cfg["max_record_seconds"],
        )
    return _task_manager


def start_card_recording(card, task_manager=None) -> bool:
    """对当前卡开启一轮后台录音（只录音并暂存，确认「是」后才提交判分）。"""
    ctx = extract_card_context(card)
    tm = task_manager if task_manager is not None else get_task_manager()
    return tm.start_recording(
        ctx["guid"],
        ctx["ord"],
        max_seconds=load_addon_config()["max_record_seconds"],
    )


def _request_stop(card) -> None:
    """在后台线程通知服务立即停止该卡进行中的录音（避免阻塞 UI 主线程）。

    无进行中任务 / 非 Anki 环境 / 网络失败均静默忽略（不影响判分与 UI）。
    """
    try:
        ctx = extract_card_context(card)
        tm = get_task_manager()
    except Exception:  # noqa: BLE001
        log.debug("_request_stop：读取卡片上下文/任务管理器失败（已忽略）")
        return

    def _send() -> None:
        try:
            tm.stop(ctx["guid"], ctx["ord"])
        except Exception:  # noqa: BLE001
            log.debug("_request_stop：发送停止录音请求失败（已忽略）")

    threading.Thread(target=_send, daemon=True).start()


def _run_on_main(fn) -> bool:
    """把 fn 调度到 Anki 主线程执行（Qt WebView / GUI 仅允许主线程访问）。

    - aqt 可用且 mw.taskman.run_on_main 存在：调度执行，返回 True；
    - 非 Anki 环境（无 aqt / mw 为 None / 无 taskman）：静默返回 False，不抛异常。
    """
    try:
        from aqt import mw  # 延迟 import：仅 Anki 内可用

        if mw is None:
            return False
        runner = getattr(getattr(mw, "taskman", None), "run_on_main", None)
        if runner is None:
            log.debug("_run_on_main：当前 Anki 无 taskman.run_on_main，跳过")
            return False
        runner(fn)
        return True
    except Exception:  # noqa: BLE001  非 Anki 环境 / reviewer 未就绪时忽略
        log.debug("_run_on_main：调度到主线程失败（非 Anki 环境可忽略）")
        return False


def _push_front_state(state: str, elapsed: float = 0.0) -> None:
    """把正面状态推送到正面 WebView（指示灯 / 按钮 / 文案 / 计时）。

    经 _run_on_main 调度到主线程执行；非 Anki 环境静默跳过。
    """
    js = (
        "window.__avFrontSetState && window.__avFrontSetState("
        + json.dumps(str(state)) + ", " + repr(float(elapsed)) + ");"
    )

    def _do() -> None:
        try:
            from aqt import mw  # 延迟 import：仅 Anki 内可用

            if mw is not None and getattr(mw, "reviewer", None) is not None:
                mw.reviewer.web.eval(js)
        except Exception:  # noqa: BLE001  非 Anki 环境 / reviewer 未就绪时忽略
            log.debug("_push_front_state：推送正面状态失败（非 Anki 环境可忽略）")

    _run_on_main(_do)


def _eval_back_box_now(html: str) -> None:
    """主线程实际执行体：把判分盒子 HTML 幂等写入当前 WebView。

    必须在主线程调用（Qt WebEngine 跨线程访问会 fatal crash）；调用方需保证环境可用。
    """
    from aqt import mw  # 延迟 import：仅 Anki 内可用

    if mw is None or getattr(mw, "reviewer", None) is None:
        return
    js = (
        "(function(){var box=document.getElementById('av-back-box');"
        "var html=" + json.dumps(html) + ";"
        "if(box){box.outerHTML=html;return;}"
        "var qa=document.getElementById('qa')||document.body;"
        "qa.insertAdjacentHTML('beforeend',html);})();"
        + back_ui.build_back_tick_script()
    )
    mw.reviewer.web.eval(js)


def _eval_back_box(html: str) -> None:
    """把判分盒子 HTML 幂等注入当前 WebView（单一容器，绝不出现第二个盒子）。

    后台线程也可安全调用：实际 web.eval 经 _run_on_main 调度到主线程执行。
    """
    _run_on_main(lambda: _eval_back_box_now(html))


def _render_back_entry(entry) -> str:
    """把 TaskStore 条目渲染为反面盒子 HTML（含逐行时间线与分片进度）。

    pending 条目带 timeline / progress 时逐行 append 渲染；缺省回落实体单行，
    兼容旧条目与既有测试契约。结果/错误态忽略 timeline。
    """
    state, result = back_ui.resolve_display(entry)
    rows = None
    progress = None
    if isinstance(entry, dict) and entry.get("status") == "pending":
        rows = entry.get("timeline")
        prog = entry.get("progress")
        if isinstance(prog, (list, tuple)) and len(prog) == 2:
            progress = (prog[0], prog[1])
    if state == "error":
        return back_ui.render_box_html(state, 0.0, None, result,
                                       rows=rows, progress=progress)
    return back_ui.render_box_html(state, 0.0, result,
                                   rows=rows, progress=progress)


def _on_task_update(guid, ord_, status: str, payload) -> None:
    """TaskManager.on_update 真实实现：根据阶段更新正面状态 / 反面判分盒。

    - status == "recorded"：录音结束（手动停/连续静音 30 秒/达上限）；若正面仍在
      recording 且属于当前卡 → 进入 confirming（待确认）；其它情况忽略；
    - status == "ready"：确认提交后的判分结果；仅在已翻到反面才注入判分盒
      （仍在正面绝不注入，防剧透；正面保持已提交外观）；
    - status == "failed"：若仍在 recording / confirming 且属于当前卡 → 复位 idle（可重录）；
      已翻到反面则渲染错误盒子；
    - aqt 不可用（测试环境）时静默跳过，不报错。
    """
    global _front_state
    try:
        if status == "recorded":
            if _front_state == "recording" and _front_card_key == TaskStore._key(guid, ord_):
                _front_state = front_ui.transition(_front_state, "silence_stop")
                _push_front_state(_front_state, 0.0)
            return

        if status == "stage":
            # 真实阶段/分片进度更新：仅在已翻到反面时渲染逐行时间线，正面绝不注入（防剧透）
            if not _showing_answer:
                return
            entry = get_task_manager().store.get(guid, ord_)
            if not isinstance(entry, dict) or entry.get("status") != "pending":
                return
            _eval_back_box(_render_back_entry(entry))
            return

        if status == "ready":
            entry = {"status": "ready", "result": payload}
        else:
            entry = payload if isinstance(payload, dict) else {"status": "failed"}

        if status == "failed" and _front_state in ("recording", "confirming") \
                and _front_card_key == TaskStore._key(guid, ord_):
            reset_front_state()
            _push_front_state("idle", 0.0)

        if not _showing_answer:
            return

        _eval_back_box(_render_back_entry(entry))
    except Exception:  # noqa: BLE001  非 Anki 环境 / reviewer 未就绪时忽略
        log.debug("on_task_update：推送反面更新失败（非 Anki 环境可忽略）")


def _on_auth_failed(err) -> None:
    """TaskManager.on_auth_failed 真实实现：弹提示请用户检查本地口令配置。

    该回调在后台判分线程触发，弹窗（showInfo/tooltip）经 _run_on_main 调度到主线程；
    非 Anki 环境（测试环境）静默跳过，不报错。
    """
    message = f"evoice 口令可能失效：{getattr(err, 'message', err)}，请检查本地口令配置。"

    def _notify_on_main() -> None:
        try:
            from aqt import mw  # 延迟 import：仅 Anki 内可用

            if mw is None:
                return
            try:
                from aqt.utils import showInfo  # 延迟 import

                showInfo(message)
                return
            except Exception:  # noqa: BLE001
                pass
            try:
                from aqt.utils import tooltip

                tooltip(message)
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001  非 Anki 环境时忽略
            log.debug("on_auth_failed：弹提示失败（非 Anki 环境可忽略）")

    if not _run_on_main(_notify_on_main):
        log.debug("on_auth_failed：非 Anki 环境或无线程调度能力，跳过提示")
