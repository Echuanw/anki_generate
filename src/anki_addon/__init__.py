"""anki_voice — Anki 语音判题插件入口。

在 Anki 内（aqt 可用）：注册 gui_hooks（card_will_show / webview_did_receive_js_message /
reviewer_did_show_question / reviewer_did_show_answer）。
脱离 Anki（测试环境无 aqt）：安全跳过，import 本包不抛异常。
"""
from __future__ import annotations

import logging

from . import controller

log = logging.getLogger("anki_voice")

try:
    from aqt import gui_hooks  # noqa: F401  （仅在 Anki 内可用）

    _registered = controller.register_hooks(gui_hooks)
    log.info("anki_voice 插件已加载，注册 hooks: %s", _registered)
except ImportError:
    # 测试环境无 aqt：跳过 hook 注册，保证 import 不失败。
    log.debug("aqt 不可用，跳过 hook 注册（非 Anki 环境）")
except Exception:  # noqa: BLE001  插件异常不拖垮 Anki 启动
    log.exception("anki_voice 插件初始化失败（已吞掉异常）")