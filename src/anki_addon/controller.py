"""Anki 插件控制器（纯逻辑部分）。

职责：
  - DEFAULT_ADDON_CONFIG：与 config.json 一致的默认配置；
  - load_addon_config(path=None)：读取 config.json 并与默认配置合并，缺失/损坏时回退默认值；
  - extract_card_context(card)：读取当前卡字段（考点标题 / 正面内容 / 反面内容）；
  - register_hooks(gui_hooks_obj)：向 Anki gui_hooks 注册 4 个 hook（幂等）；
  - 正面状态机（T9）：_front_state / reset_front_state / get_front_state，
    handle_js_message 处理 "av:front_toggle"，on_card_will_show 注入正面 UI，
    on_show_question 复位状态并推送 idle。
  - 后台判分任务管理（T10 / F7）：TaskStore（以 (guid, ord) 为键缓存判分状态）、
    TaskManager（提交判分任务，支持后台线程异步执行、结果缓存与失败回调）。
  - 反面判分接线（T11 / F7）：模块级 TaskManager 单例（set_task_manager /
    get_task_manager，延迟构造）、start_card_evaluation(card)、on_show_answer(card)
    注入/更新单一容器 #av-back-box；正面开始录音时自动发起后台判分。

约束：本模块顶层禁止 import aqt（测试环境无 aqt），需要 aqt 的逻辑一律延迟 import。
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from pathlib import Path

from . import back_ui
from . import front_ui
from .client import ServiceError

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
# 当前正面正在录音/展示的卡片键（guid:ord），用于判断后台任务回调是否属于当前卡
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
    """reviewer_did_show_question 回调：复位正面状态并推送 idle（当前处于正面）。

    aqt/mw 延迟 import；测试环境无 aqt 时安全跳过。
    """
    global _showing_answer
    _showing_answer = False
    reset_front_state()
    _push_front_state("idle", 0.0)


def on_show_answer(card) -> None:
    """reviewer_did_show_answer 回调：向反面注入/更新判分盒子（T11）。

    读 TaskStore 缓存条目 → back_ui.resolve_display → render_box_html，
    通过 mw.reviewer.web.eval 幂等替换单一容器 #av-back-box（不存在则追加到
    #qa 容器，存在则替换其 outerHTML，绝不产生第二个盒子）。
    非 Anki 环境（无 aqt/mw）静默返回。
    """
    global _showing_answer
    _showing_answer = True
    try:
        from aqt import mw  # 延迟 import：仅 Anki 内可用

        if mw is None or getattr(mw, "reviewer", None) is None:
            return
        ctx = extract_card_context(card)
        entry = get_task_manager().store.get(ctx["guid"], ctx["ord"])
        state, result = back_ui.resolve_display(entry)
        if state == "error":
            html = back_ui.render_box_html(state, 0.0, None, result)
        else:
            html = back_ui.render_box_html(state, 0.0, result)
        _eval_back_box(html)
    except Exception:  # noqa: BLE001  非 Anki 环境 / reviewer 未就绪时忽略
        log.debug("on_show_answer：注入反面判分盒子失败（非 Anki 环境可忽略）")


def handle_js_message(handled, message, context):
    """gui_hooks.webview_did_receive_js_message 过滤回调：pycmd 消息路由。

    - message 非 str 或不以 "av:" 开头 → 原样返回 handled；
    - "av:front_toggle"：idle/submitted → start（进入录音）；recording → stop（提交）；
      更新 _front_state，并把新状态推送到正面 WebView（指示灯/按钮/「正在录音…」计时）；
      若本次进入 recording 且 context 携带 card，则发起后台判分任务（并记录当前卡键）；
      若是 recording → stop（再次点击/按 V），则在后台通知服务立即停止录音；
    - 其它 "av:xxx" → (True, {"ok": False, "error": f"unknown action: {message}"})。
    """
    global _front_state, _front_card_key
    if isinstance(message, str) and message.startswith("av:"):
        action = message[3:]
        if action == "front_toggle":
            event = "start" if _front_state in ("idle", "submitted") else "stop"
            _front_state = front_ui.transition(_front_state, event)
            card = getattr(context, "card", None) if context is not None else None
            if _front_state == "recording":
                if card is not None:
                    try:
                        ctx = extract_card_context(card)
                        _front_card_key = TaskStore._key(ctx["guid"], ctx["ord"])
                    except Exception:  # noqa: BLE001  读卡失败不影响 UI
                        log.debug("front_toggle：读取卡片上下文失败（已忽略）")
                    try:
                        start_card_evaluation(card)  # 返回 False（缓存命中）不算错误
                    except Exception:  # noqa: BLE001  判分发起失败不影响 UI
                        log.debug("front_toggle：发起后台判分失败（已忽略）")
            elif event == "stop" and card is not None:
                try:
                    _request_stop(card)  # 再次点击＝手动停止录音，通知服务立即收尾
                except Exception:  # noqa: BLE001  通知失败不影响 UI
                    log.debug("front_toggle：通知停止录音失败（已忽略）")
            _push_front_state(_front_state, 0.0)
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
# 后台判分任务管理（T10 / F7）
# ---------------------------------------------------------------------------

class TaskStore:
    """以 (guid, ord) 为键缓存判分任务状态与结果。

    条目结构：
      pending → {"status": "pending"}
      ready   → {"status": "ready", "result": <判分 JSON dict>}
      failed  → {"status": "failed", "code": str, "message": str}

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

    def set_pending(self, guid, ord_) -> None:
        with self._lock:
            self._data[self._key(guid, ord_)] = {"status": "pending"}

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

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class TaskManager:
    """提交并管理后台判分任务。

    - submit() 命中活跃缓存（pending/ready）时直接返回 False，不重复请求；
    - 否则 set_pending 并执行判分：run_async=True 用后台守护线程，False 同步执行；
    - 成功 → set_ready + on_update(guid, ord_, "ready", result)；
    - ServiceError → set_failed；AUTH_FAILED 额外触发 on_auth_failed(err) 恰好一次
      （不重试）；on_update(guid, ord_, "failed", 条目)；
    - 其它异常 → 按 code="ERROR" 记失败，不向外抛出。
    """

    def __init__(
        self,
        client,
        store: TaskStore | None = None,
        on_update=None,
        on_auth_failed=None,
        run_async: bool = True,
        max_seconds: float = 60,
        id_factory=None,
    ):
        self.client = client
        self.store = store if store is not None else TaskStore()
        self.on_update = on_update
        self.on_auth_failed = on_auth_failed
        self.run_async = run_async
        self.max_seconds = max_seconds
        # 每次提交生成一个 request_id，供服务端把「停止录音」请求对应到具体录音
        self.id_factory = id_factory or (lambda: uuid.uuid4().hex)
        self._request_ids: dict = {}
        self._ids_lock = threading.Lock()

    def submit(self, guid, ord_, front_html: str, back_html: str, max_seconds=None) -> bool:
        """提交一次判分任务。

        返回 True 表示已受理（新任务）；False 表示缓存命中（pending/ready），未重复请求。
        """
        if self.store.is_active(guid, ord_):
            return False
        self.store.set_pending(guid, ord_)
        request_id = self.id_factory()
        with self._ids_lock:
            self._request_ids[TaskStore._key(guid, ord_)] = request_id
        if self.run_async:
            threading.Thread(
                target=self._run,
                args=(guid, ord_, front_html, back_html, max_seconds, request_id),
                daemon=True,
            ).start()
        else:
            self._run(guid, ord_, front_html, back_html, max_seconds, request_id)
        return True

    def stop(self, guid, ord_) -> bool:
        """通知服务立即停止该卡进行中的录音。

        - 无进行中任务 → 返回 False；
        - 有 → 调用 client.stop_recording(request_id)，成功返回 True；
          调用异常吞掉并返回 False（停止失败不影响后续判分流程）。
        """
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

    def _run(
        self, guid, ord_, front_html: str, back_html: str, max_seconds=None, request_id=None
    ) -> None:
        """执行体：调用服务判分并更新缓存与回调；任何异常不外泄。"""
        ms = max_seconds if max_seconds is not None else self.max_seconds
        try:
            result = self.client.record_and_evaluate(
                front_html, back_html, ms, request_id=request_id
            )
            self.store.set_ready(guid, ord_, result)
            if self.on_update is not None:
                self.on_update(guid, ord_, "ready", result)
        except ServiceError as exc:
            self.store.set_failed(guid, ord_, exc.code, exc.message)
            if exc.code == "AUTH_FAILED" and self.on_auth_failed is not None:
                self.on_auth_failed(exc)
            if self.on_update is not None:
                self.on_update(guid, ord_, "failed", self.store.get(guid, ord_))
        except Exception as exc:  # noqa: BLE001  兜底：任何异常都记为失败，不抛出
            log.warning("判分任务异常（guid=%s, ord=%s）：%s", guid, ord_, exc)
            self.store.set_failed(guid, ord_, "ERROR", str(exc))
            if self.on_update is not None:
                self.on_update(guid, ord_, "failed", self.store.get(guid, ord_))
        finally:
            key = TaskStore._key(guid, ord_)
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


def start_card_evaluation(card, task_manager=None) -> bool:
    """对当前卡发起一次后台判分任务。

    返回 True 表示已受理；False 表示缓存命中（pending/ready），不视为错误。
    """
    ctx = extract_card_context(card)
    tm = task_manager if task_manager is not None else get_task_manager()
    return tm.submit(
        ctx["guid"],
        ctx["ord"],
        ctx["front_html"],
        ctx["back_html"],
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
    """把正面状态推送到正面 WebView（指示灯 / 按钮 / 「正在录音…」文案 / 计时）。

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
    )
    mw.reviewer.web.eval(js)


def _eval_back_box(html: str) -> None:
    """把判分盒子 HTML 幂等注入当前 WebView（单一容器，绝不出现第二个盒子）。

    后台线程也可安全调用：实际 web.eval 经 _run_on_main 调度到主线程执行。
    """
    _run_on_main(lambda: _eval_back_box_now(html))


def _on_task_update(guid, ord_, status: str, payload) -> None:
    """TaskManager.on_update 真实实现：根据当前所处页面更新正面状态 / 反面盒子。

    - 仅当已翻到反面（_showing_answer=True）才向 WebView 注入反面判分盒，
      避免用户还在正面时把结果直接显示在正面（剧透）；
    - 若仍在正面且该卡仍在录音（如静音自动停/达上限）：ready → 推 submitted，
      failed → 复位 idle（可重录），计时随状态推送停止；
    - aqt 不可用（测试环境）时静默跳过，不报错。
    """
    global _front_state
    try:
        if status == "ready":
            entry = {"status": "ready", "result": payload}
        else:
            entry = payload if isinstance(payload, dict) else {"status": "failed"}

        # 正面状态收尾（当前卡且仍在 recording 时才动正面）
        if status in ("ready", "failed") and _front_state == "recording" \
                and _front_card_key == TaskStore._key(guid, ord_):
            if status == "failed":
                reset_front_state()
                _push_front_state("idle", 0.0)
            else:
                _front_state = "submitted"
                _push_front_state("submitted", 0.0)

        if not _showing_answer:
            return

        state, result = back_ui.resolve_display(entry)
        if state == "error":
            html = back_ui.render_box_html(state, 0.0, None, result)
        else:
            html = back_ui.render_box_html(state, 0.0, result)
        _eval_back_box(html)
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