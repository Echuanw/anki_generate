# 语音判题（README-voice）

> 在 Anki 复习时**开口作答**：正面点录音（或按 `V` 键）说话 → 本地语音识别转写 → 双层判分（确定性规则 + 本地大模型语义）→ 翻面在答题区显示逐空对错与建议评分。
> 存储与同步始终走 Anki 自己的复习流程；判分结果只展示，不自动改卡片、不自动评分。
> 卡片生成工具见另一份说明 [`README-anki-generate.md`](README-anki-generate.md)。

---

## 1. 一句话理解

这是一套**独立于卡片生成器**的本地服务 + Anki 插件：

```
你（正面） 点「语音作答」/ 按 V  → 录音
     │  Anki 插件（Junction 挂载到 addons21\anki_voice）
     ▼  翻面时把录音、题干、反面 span.ans 标准答案 发给判分服务
判分服务 127.0.0.1:18765（FastAPI）
     ├─ 转写：evoice 127.0.0.1:18000（/api/transcribe）
     ├─ 确定性层：文本归一 + 同音/口语宽容比对（不耗模型）
     └─ 语义层：本地大模型 127.0.0.1:8080（OpenAI 兼容；不可用时自动降级为确定性结果）
     ▼
你（反面） 答题区出现判分盒：识别文本 / 逐空对错 / 总评 / 建议评分
```

- **不录音也能翻面**：不调服务、不转圈，反面只显示一行中性灰字「未录音，本次不判分」。
- **零卡片改动**：不修改卡片生成器（`build.py`、`config/config-anki-generate.yaml`、`src\anki_generate\`、`templates\`、`.state\`），标准答案只从运行时反面的 `span.ans` 读取。

---

## 2. 三个批处理脚本（`scripts\`）

| 脚本 | 做什么 | 何时用 | 幂等 |
|---|---|---|---|
| `install_addon.bat` | ① 校验本地运行环境：检查 `uv` 是否可用、`.venv-voice` 是否存在（缺则 `uv venv --python 3.12` 创建）、`src\voice_service\requirements.txt` 依赖是否齐全（缺则 `uv pip install` 安装并复验），失败给出明确报错；② 在 `%APPDATA%\Anki2\addons21\anki_voice` 建 **Junction（目录联接）**指向项目的 `src\anki_addon`（不是复制文件，改代码后重启 Anki 即生效；目标已存在则跳过）。 | **首次部署 / 换机部署 / 项目目录搬家后**跑一次（已装环境时重复运行也安全）。 | 是 |
| `start_service.bat` | ① 缺 `config\config-voice.json` 时从 `config-voice.example.json` 复制并提示填写后退出；② 探测 evoice（18000）与本地模型（8080）是否在线并提示；③ 最小化窗口启动 `python -m voice_service.server`，轮询 `/health`（最多 10 次）。 | **每次用语音判题前**双击，看到「服务已就绪: http://127.0.0.1:18765」即可。 | 是（已启动时端口占用会由新进程报错，先停旧的） |
| `stop_service.bat` | 按端口 18765 找 LISTENING 的 PID，`Stop-Process -Force` 终止；找不到则提示未运行并正常退出。 | 不想去任务栏找服务窗口、或**脚本化/验收**需要确保服务已停止时。 | 是 |

**日常关服务**：`start_service.bat` 会另起一个标题为 `voice_service` 的**最小化黑窗口**，里面就是服务进程；直接点它的 `×` 关掉即等于停止服务（端口立即释放），一般不需要用 `stop_service.bat`。
注意：`start_service.bat` 自己的窗口在启动成功后会自动关闭；关它并不会停服务，要关的是最小化的 `voice_service` 窗口。

> 两个小坑：
> - 本机若设置了 `HTTP_PROXY/HTTPS_PROXY`，访问 `127.0.0.1` 需绕过代理（脚本里 curl 已带 `--noproxy "*"`，服务与插件代码里已设 `Session.trust_env=False`）。
> - `.bat` 文件必须是 **GBK 编码 + CRLF 行尾**，`echo` 中的 `->` 要写成 `-^>`（不要用 UTF-8 + `chcp 65001`：cmd 在脚本中途切代码页会按旧代码页算字节偏移，中文注释可能被截断成命令执行）。`tools/tools.py` 的沙箱 `write_file`/`edit_file` 写 `.bat` 时会自动转 GBK+CRLF。

---

## 3. 日常使用步骤（SOP）

1. **首次部署**：双击 `scripts\install_addon.bat`（自动校验并补齐 `uv` / `.venv-voice` / 依赖包，再建 Junction，提示「已在 addons21 生效」）。
2. **确认依赖在线**（可缺，缺了有降级/提示）：
   - evoice 语音识别服务 `127.0.0.1:18000`（必须，否则转写失败）；
   - 本地大模型 `127.0.0.1:8080`（可选，不在线时自动降级，只用确定性层判分）。
3. **启动判分服务**：双击 `scripts\start_service.bat`，等待出现「服务已就绪: http://127.0.0.1:18765」。
4. **打开/重启 Anki**（首次挂载或改过插件代码后必须重启），开始复习：
   - **正面**：点「语音作答」或按 `V` 开始录音（红灯亮、「正在录音…」计时），**再点一次/再按 `V` 立即停止录音**（插件经 `POST /record_stop` 通知服务立刻收尾，不用等静音 2 秒或 60 秒上限）；静音 2 秒或超 60 秒也会自动停止。停止后进入**待确认**（不直接提交）：
     - 点「**是**」→ 才提交本次录音去转写判分，回到待机外观但「语音作答」按钮变灰禁用（已提交），翻面看判分；
     - 点「**否**」→ 直接丢弃本次录音（不转写、不判分），回到可再次录音的待机状态；
     - 待确认时直接翻面或切到下一张卡，等同于点「否」（丢弃，不提交）；翻面时未提交的反面按未作答显示灰字「未录音，本次不判分」。
     正面**不给任何对错/答案提示**。
   - **翻面**：看答题区判分盒：
     | 反面状态 | 显示 |
     |---|---|
     | `checking` → `starting_model` → `transcribing` → `scoring` | 转圈 + 阶段文案（检查结果… / 启动转写模型中… / 转写中… / 打分中…） |
     | `result` | 识别文本、逐空「第N空 / 标准答案 / 正确·部分正确·错误 / 原因」、总评、建议评分（重来/良好/容易） |
     | `degraded` | 同上，并标注「LLM 不可用，已降级」（只用确定性层结果） |
     | `no_record` | 灰字「未录音，本次不判分」（未录音直接翻面；**不调服务、不转圈**） |
     | `error` | 按错误来源区分的失败文案（见第 5 节） |
5. **用完关闭**：直接关掉最小化的 `voice_service` 窗口（或运行 `scripts\stop_service.bat`）；Anki 关掉即可。

---

## 4. 安装与配置

### 4.1 目录与运行环境

```
config\              项目配置目录
  config-voice.example.json  语音服务配置模板（入库）
  config-voice.json          语音服务本地真实配置（gitignore，不入库；含 evoice 口令 与 llm_api_key）
  config-anki-generate.yaml  卡片生成配置（入库）
src\voice_service\   判分服务（FastAPI，127.0.0.1:18765）
src\anki_addon\      Anki 插件源码（经 Junction 挂到 addons21\anki_voice）
tests\voice\         pytest 测试集（test_t1 .. test_t14）
scripts\             install_addon.bat / start_service.bat / stop_service.bat
tools\               执行宿主与验收脚本（acceptance_t13.py 等）
.venv-voice\         服务专用虚拟环境（Python 3.12，不入库）
```

- 虚拟环境用 `uv venv --python 3.12 .venv-voice` 创建，依赖见 `src\voice_service\requirements.txt`；`scripts\install_addon.bat` 会自动完成这两步（需本机已装 `uv`，并可用 Python 3.12）。
- 本次语音判题的完整需求/设计/开发计划见 `docs\语音判题\` 目录（架构设计、01–06 文档）。

### 4.2 `config\config-voice.json` 的关键项

| 字段 | 说明 |
|---|---|
| `evoice_url` / `evoice_password` | evoice 地址（默认 `http://127.0.0.1:18000`）与登录口令（须与 evoice 本地配置一致） |
| `listen_host` / `listen_port` | 判分服务监听地址，默认 `127.0.0.1:18765` |
| `microphone_device` / `max_record_seconds` / `silence_stop_seconds` | 录音设备（`null` 用默认）、最长录音 300s、静音 2s 自动停止 |
| `llm_base_url` / `llm_model` / `llm_timeout` / `llm_api_key` | 本地大模型（OpenAI 兼容，默认 `http://127.0.0.1:8080/v1`）与调用密钥 |

> 改完配置需**重启服务**（重跑 `start_service.bat`，先关旧窗口或跑 `stop_service.bat`）才生效。

---

## 5. 故障速查

| 现象 / 反面文案 | 含义 | 处理 |
|---|---|---|
| 「判分服务未启动，请先运行 scripts\start_service.bat」 | 插件连不上 `127.0.0.1:18765`（错误码 `SERVICE_UNAVAILABLE`） | 运行 `scripts\start_service.bat`，确认 `/health` 就绪后再试 |
| 「evoice 口令失效，请检查本地口令配置」 | evoice 登录返回 401（`AUTH_FAILED`） | 核对 `config\config-voice.json` 的 `evoice_password` 与 evoice 本地配置，重启服务 |
| 「转写失败，请检查口令或服务（具体信息）」 | evoice 未启动/网络错误等其它失败 | 确认 evoice 监听 18000；看 `voice_service` 窗口日志 |
| 「录音失败，请检查麦克风设备（录音设备打开/读取失败: …）」 | 打开/读取麦克风失败（错误码 `RECORD_FAILED`） | 检查麦克风是否被其它程序占用、系统输入设备是否可用，在 `config\config-voice.json` 指定 `microphone_device` 后重启服务 |
| 反面显示「LLM 不可用，已降级」 | 本地模型 8080 不在线或超时 | 可继续使用（确定性层已判分）；需要语义层时启动 8080 后重试 |
| 点录音 Anki 卡住/闪退 | 历史问题：后台线程直调 UI 已修（主线程调度）；服务没起会立刻触发错误回调 | 确认已启动判分服务；异常见 Anki 的 `crash.log` |
| 反面一直转圈 | 历史问题：未录音翻面已改为「未录音，本次不判分」；录音后一直转看服务日志 | 确认服务在线；看 `voice_service` 窗口输出 |

---

## 6. 开发、测试与验收

```bat
rem 全量单元/集成测试（221 个用例）
.venv-voice\Scripts\python.exe -m pytest tests\voice -q

rem 验收矩阵（服务/真实 evoice 401/LLM 离线降级/零卡片改动，需按脚本内前置条件准备）
.venv-voice\Scripts\python.exe tools\acceptance_t13.py
```

- 协作流程与测试分工见 `docs\语音判题\05_开发测试协作规范.md`、`docs\语音判题\06_开发测试执行计划.md`。
- 硬约束：不改 `build.py`、`config/config-anki-generate.yaml`、`src\anki_generate\`、`templates\`、`.state\`；标准答案只从运行时 `反面内容` 的 `span.ans` 提取。
- 协议与输出结构以 `docs\语音判题\语音判题-架构设计.md` 第 6.4 / 8 节为准；交互细则见 `04_卡片交互模块.md`。

---

> 设计文档：
> - `docs\语音判题\语音判题-架构设计.md`
> - `docs\语音判题\01_语音判题-可行性研究.md`
> - `docs\语音判题\02_语音识别模块.md`
> - `docs\语音判题\03_大模型打分模块.md`
> - `docs\语音判题\04_卡片交互模块.md`
