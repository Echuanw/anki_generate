【任务编号】T13 修复 A（所属 Feature F9：联调与验收修复）
【问题】真实 Anki 26.09.4 启动时插件初始化失败（已吞异常但 hook 未注册）：
    File ".../anki_voice/controller.py", line 206, in register_hooks
        if fn not in lst:
    TypeError: argument of type '_CardWillShowFilter' is not iterable
  原因：真实 Anki 的 gui_hooks.card_will_show / webview_did_receive_js_message 等是「Filter 对象」，
        只提供 append/remove/count 方法，不支持 `in` 成员判断（也不可迭代）。
【要求】
1. 只修改 anki_addon/controller.py 的 register_hooks：
   - 不再对 hook 集合做 `fn in lst` 成员判断；
   - 幂等改为模块级身份注册表，例如 `_REGISTERED_HOOK_OBJECTS: list = []`：
       若 `any(obj is gui_hooks_obj for obj in _REGISTERED_HOOK_OBJECTS)` → 直接返回 []；
       否则先 append 该对象，再对 4 个 hook 名依次 `lst = getattr(gui_hooks_obj, name, None)`，缺属性跳过；存在则 `lst.append(fn)`；
   - 返回本次实际注册的 hook 名称列表；其余行为（签名、回调函数）不变。
2. 运行 run_test 依次验证：
   - voice_service/tests/test_t8_plugin.py（含新增的 test_register_hooks_with_non_iterable_hook_objects）
   - voice_service/tests/test_t9_front.py
   - voice_service/tests/test_t10_client.py
   - voice_service/tests/test_t11_back.py
   全部通过（预计 8+1=9、19、15、20）。
3. 不得修改任何测试文件及其它模块（scripts/、voice_service/ 都不要动）。
汇报：修改点 + 四个测试文件的通过数。
