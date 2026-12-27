【任务编号】T14 修复（所属 Feature F9：联调与验收修复）
【问题】真机点击正面「语音作答」后 Anki 卡死并闪退，crash.log：
    Windows fatal exception: code 0x80000003
    Current thread ...:
      aqt\webview.py  eval
      anki_voice\controller.py  _eval_back_box
      anki_voice\controller.py  _on_task_update
      anki_voice\controller.py  _run   ← threading.Thread 后台线程
  根因：TaskManager._run 在后台线程执行，其回调 _on_task_update / _eval_back_box /
  _on_auth_failed 直接调用 mw.reviewer.web.eval(...) 与 showInfo(...)。Qt WebEngine / GUI
  只允许主线程访问，跨线程直接调用会崩溃。
  新增测试 voice_service/tests/test_t14_ui_thread.py 已复现该问题（当前 5 failed）。

【要求】只修改 anki_addon/controller.py：
  1. 新增函数 `_run_on_main(fn) -> bool`（放在 _eval_back_box 之前）：
       - 延迟 `from aqt import mw`；aqt 不可用 / mw 为 None / 无 mw.taskman.run_on_main 时返回 False；
       - 否则调用 `mw.taskman.run_on_main(fn)`（直接传 fn 或 lambda: fn() 均可），返回 True；
       - 整个过程 try/except Exception 兜底返回 False，不得抛异常。
  2. `_eval_back_box(html)` 改成「调度入口」：不再直接调 web.eval，而是
       `_run_on_main(lambda: _eval_back_box_now(html))`
     并把原来真正的 eval 逻辑移入新函数 `_eval_back_box_now(html)`（内部同样先
     `from aqt import mw`，判断 mw / reviewer 存在后再 mw.reviewer.web.eval(js)）。
     注意：必须在主线程执行体里再 import mw，不要在后台线程里取 mw.reviewer。
  3. `_on_task_update` 保持现有逻辑（它只调 back_ui 渲染 + `_eval_back_box(html)`，
     后者已负责调度；不要把 web.eval 直接写回 _on_task_update）。
  4. `_on_auth_failed(err)`：把 showInfo/tooltip 弹提示部分包成一个内部函数，
     通过 `_run_on_main(内部函数)` 调度到主线程再调用；消息文案保持不变
     （含「evoice 口令可能失效」「请检查本地口令配置」）。
  5. `on_show_answer` / `handle_js_message` 等其它函数不改行为；不要引入顶层 import aqt。
     不要改动测试文件，不要用 git 命令改文件。

【自测】依次用 run_test 运行（全部必须通过）：
  - voice_service/tests/test_t14_ui_thread.py   （应为 5 passed）
  - voice_service/tests/test_t8_plugin.py        （应为 9 passed）
  - voice_service/tests/test_t9_front.py         （应为 19 passed）
  - voice_service/tests/test_t10_client.py       （应为 15 passed）
  - voice_service/tests/test_t11_back.py         （应为 20 passed）
【汇报】说明修改点 + 各测试通过数即可。
