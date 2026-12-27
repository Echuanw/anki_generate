【任务编号】T13 修复 A（所属 Feature F9：联调与验收修复）
【问题】真实 Anki 26.09.4 启动时插件初始化抛：
    File ".../anki_voice/controller.py", line 206, in register_hooks
        if fn not in lst:
    TypeError: argument of type '_CardWillShowFilter' is not iterable
  真实 Anki 的 gui_hooks 各 hook 是 Filter 对象，只有 append/remove/count，不可迭代也不支持 in 判断。
  测试 voice_service/tests/test_t8_plugin.py 已更新（test_register_hooks_with_non_iterable_hook_objects 现在会以同样 TypeError 失败）。
【要求】只修改 anki_addon/controller.py 中 register_hooks 函数：
  - 删除 `fn not in lst` 这类成员判断；
  - 幂等改成模块级身份注册表（按对象身份判断，不用 in）：
        _REGISTERED_HOOK_OBJECTS = []
        def register_hooks(gui_hooks_obj):
            if any(obj is gui_hooks_obj for obj in _REGISTERED_HOOK_OBJECTS):
                return []
            _REGISTERED_HOOK_OBJECTS.append(gui_hooks_obj)
            registered = []
            for name, fn in _HOOK_BINDINGS:
                lst = getattr(gui_hooks_obj, name, None)
                if lst is None:
                    continue
                lst.append(fn)
                registered.append(name)
            return registered
    （保留原有日志/文档字符串风格即可，行为以上述为准：缺属性跳过、append 注册、返回本次注册的 hook 名列表。）
  - 不要改动 controller.py 其它任何函数；不要用 git 命令改文件。
【自测】依次用 run_test 运行：
  voice_service/tests/test_t8_plugin.py（应 9 passed）
  voice_service/tests/test_t9_front.py（19）
  voice_service/tests/test_t10_client.py（15）
  voice_service/tests/test_t11_back.py（20）
【禁止】不得修改测试文件；不得改动其它模块。汇报修改点 + 各测试通过数即可。
