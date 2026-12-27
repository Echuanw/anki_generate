"""T8 用例：插件骨架与注入框架（F6）。

被测目录：anki_addon/
  - config.json：插件默认配置
  - __init__.py：Anki 插件入口；脱离 Anki 环境也能 import（不能因缺 aqt 而抛错）
  - controller.py（纯逻辑部分，禁止在模块顶层 import aqt）：
      * DEFAULT_ADDON_CONFIG: dict
      * load_addon_config(path=None) -> dict：读 config.json 并与 DEFAULT_ADDON_CONFIG 合并；文件缺失返回默认值不崩溃
      * extract_card_context(card) -> dict：读当前卡字段，返回
            {"guid": str, "ord": int, "title": str, "front_html": str, "back_html": str}
            数据来源：note = card.note()；note.guid；card.ord；note["考点标题"]；note["正面内容"]；note["反面内容"]
      * register_hooks(gui_hooks_obj) -> list[str]：
            向传入的 hooks 对象注册（用 .append 追加到对应列表属性，重复注册同一函数不重复追加，幂等）：
              card_will_show（主题注入）、webview_did_receive_js_message（pycmd 路由）、
              reviewer_did_show_question、reviewer_did_show_answer；
            返回本次实际注册到的 hook 名称列表（如 ["card_will_show", ...]）；
            hooks 对象若缺少某个属性则跳过该 hook，不报错。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ADDON = ROOT / "src" / "anki_addon"


def _import_controller():
    from anki_addon import controller

    return controller


def test_config_json_exists_and_defaults():
    p = ADDON / "config.json"
    assert p.is_file(), "anki_addon/config.json 必须存在"
    cfg = json.loads(p.read_text(encoding="utf-8"))
    assert cfg["service_url"] == "http://127.0.0.1:18765"
    assert str(cfg["hotkey"]).lower() == "alt", "默认热键为长按 Alt（V 与 Anki 重放录音快捷键冲突）"
    assert cfg["auto_click_rating"] is False, "评分按钮自动代点默认必须关闭"
    assert cfg["save_history"] is False, "结果留存默认必须关闭"
    assert int(cfg["request_timeout"]) == 420, "等待录音+转写合并+判分，请求超时须放宽到 420 秒"
    assert int(cfg["max_record_seconds"]) == 300, "录音时长上限为 5 分钟（300 秒）"


def test_default_addon_config_and_merge(tmp_path):
    controller = _import_controller()
    d = controller.DEFAULT_ADDON_CONFIG
    assert d["service_url"] == "http://127.0.0.1:18765"
    assert d["request_timeout"] == 420
    assert d["max_record_seconds"] == 300
    assert d["auto_click_rating"] is False
    assert d["save_history"] is False

    partial = tmp_path / "cfg.json"
    partial.write_text(json.dumps({"hotkey": "K"}), encoding="utf-8")
    merged = controller.load_addon_config(partial)
    assert merged["hotkey"] == "K"
    assert merged["service_url"] == "http://127.0.0.1:18765"


def test_load_addon_config_missing_file_returns_defaults(tmp_path):
    controller = _import_controller()
    cfg = controller.load_addon_config(tmp_path / "not_exist.json")
    assert cfg == controller.DEFAULT_ADDON_CONFIG or cfg["service_url"] == "http://127.0.0.1:18765"


class FakeNote(dict):
    def __init__(self, data, guid="g-abc"):
        super().__init__(data)
        self.guid = guid


class FakeCard:
    def __init__(self, note, ord_=0):
        self._note = note
        self.ord = ord_

    def note(self):
        return self._note


def test_extract_card_context_reads_fields():
    controller = _import_controller()
    note = FakeNote(
        {
            "考点标题": "项目范围管理",
            "正面内容": '<p>包括<span class="blank"></span></p>',
            "反面内容": '<p>包括<span class="ans">整体规划</span></p>',
            "考点所属章节": "第六章",
        },
        guid="guid-001",
    )
    card = FakeCard(note, ord_=1)
    ctx = controller.extract_card_context(card)
    assert ctx["guid"] == "guid-001"
    assert ctx["ord"] == 1
    assert ctx["title"] == "项目范围管理"
    assert ctx["front_html"] == '<p>包括<span class="blank"></span></p>'
    assert ctx["back_html"] == '<p>包括<span class="ans">整体规划</span></p>'


class FakeHooks:
    def __init__(self):
        self.card_will_show = []
        self.webview_did_receive_js_message = []
        self.reviewer_did_show_question = []
        self.reviewer_did_show_answer = []


def test_register_hooks_appends_and_is_idempotent():
    controller = _import_controller()
    hooks = FakeHooks()
    names = controller.register_hooks(hooks)
    assert set(names) >= {
        "card_will_show",
        "webview_did_receive_js_message",
        "reviewer_did_show_question",
        "reviewer_did_show_answer",
    }
    for name in (
        "card_will_show",
        "webview_did_receive_js_message",
        "reviewer_did_show_question",
        "reviewer_did_show_answer",
    ):
        lst = getattr(hooks, name)
        assert len(lst) == 1, f"{name} 应注册 1 个回调"
        assert callable(lst[0])
    # 再次注册不得重复追加
    controller.register_hooks(hooks)
    for name in (
        "card_will_show",
        "webview_did_receive_js_message",
        "reviewer_did_show_question",
        "reviewer_did_show_answer",
    ):
        assert len(getattr(hooks, name)) == 1


def test_register_hooks_tolerates_missing_attributes():
    controller = _import_controller()

    class PartialHooks:
        def __init__(self):
            self.card_will_show = []

    hooks = PartialHooks()
    names = controller.register_hooks(hooks)
    assert "card_will_show" in names
    assert len(hooks.card_will_show) == 1


def test_register_hooks_with_non_iterable_hook_objects():
    """真实 Anki 26.x 的 gui_hooks.card_will_show 是 _CardWillShowFilter 对象：
    只有 append/remove/count，不支持 `fn in obj`（会 TypeError）。必须兼容。"""

    class AppendOnlyHook:
        """忠实模拟 Anki 26.x 的 _CardWillShowFilter：只有 append/remove/count，不可迭代、无 __contains__。"""

        def __init__(self):
            self._fns = []

        def append(self, fn):
            self._fns.append(fn)

        def remove(self, fn):
            self._fns.remove(fn)

        def count(self, fn):
            return self._fns.count(fn)

        def callbacks(self):
            return list(self._fns)

    class NonIterableHooks:
        def __init__(self):
            for name in (
                "card_will_show",
                "webview_did_receive_js_message",
                "reviewer_did_show_question",
                "reviewer_did_show_answer",
            ):
                setattr(self, name, AppendOnlyHook())

    controller = _import_controller()
    hooks = NonIterableHooks()
    names = controller.register_hooks(hooks)
    assert "card_will_show" in names
    assert len(hooks.card_will_show.callbacks()) == 1, "非可迭代 hook 对象也应成功注册"
    controller.register_hooks(hooks)
    assert len(hooks.card_will_show.callbacks()) == 1, "重复注册仍需幂等"


def test_addon_package_imports_without_aqt():
    import importlib

    mod = importlib.import_module("anki_addon")
    assert mod is not None
    # controller 顶层不得 import aqt（否则此处已失败）
    controller = _import_controller()
    assert hasattr(controller, "register_hooks")


def test_js_message_handler_ignores_unknown_and_accepts_pycmd():
    controller = _import_controller()
    result = controller.handle_js_message((False, None), "some-other-addon:cmd", None)
    assert result == (False, None), "非本插件前缀的消息必须原样放行"
    result2 = controller.handle_js_message((False, None), "av:unknown_action", None)
    assert result2[0] is True, "本插件前缀 av: 的消息应由插件消费"
