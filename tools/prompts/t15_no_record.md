【任务编号】T15（反面判分盒子：未录音翻面态）
【背景】用户正面没有录音（直接翻面看答案）时：TaskStore 里没有该卡条目，resolve_display(None)
  目前返回 ("checking", None)，反面盒子显示「检查结果…」+ spinner 且永远转圈（没有任何任务会更新它）。
  要求改成中性静态提示：不调服务、不转圈，只显示一行中性灰字「未录音，本次不判分」。
  测试已更新，当前 voice_service/tests/test_t11_back.py 有 2 条失败、test_t14_ui_thread.py 有 1 条失败。
【要求】只修改 anki_addon/back_ui.py（controller.py 不需要改）：
  1. 新增状态 "no_record"，加入合法状态集合 _ALL_STATES（它不是加载态，不要放进 LOADING_STATES）。
  2. render_back_state(state, elapsed=0.0, result=None, error="") 支持 "no_record"：
       返回 {"state": "no_record", "text": "未录音，本次不判分", "spinner": False, "led": "gray",
             "html": render_box_html("no_record", elapsed, result, error)}
  3. render_box_html：state == "no_record" 时内部 HTML 为
        <div class="av-norecord" style="color:#888;">未录音，本次不判分</div>
     （中性灰、无 spinner、无 av-loading；仍需满足单一容器
      `<div id="av-back-box" class="av-box" data-state="no_record">…</div>`）
  4. resolve_display(entry)：entry 为 None 时返回 ("no_record", None)；
     其余映射保持不变（pending→starting_model、ready→result/degraded、failed→error）。
  5. 更新文件头部 docstring 里的状态说明（把 no_record 补进去，None 的映射改为 no_record）。
  不要改动测试文件；不要用 git 命令改文件；不要改 controller.py。
【自测】依次用 run_test 运行（全部必须通过）：
  - voice_service/tests/test_t11_back.py    （应为 21 passed）
  - voice_service/tests/test_t14_ui_thread.py（应为 6 passed）
【汇报】说明修改点 + 两个测试的通过数即可。
