# 语音判题（README-voice）

> 在 Anki 复习时**开口作答**：正面点录音（或按住 `Alt` 键）说话 → 语音识别转写（evoice，本地或远程可配）→ 双层判分（确定性规则 + 大模型语义，本地或远程可配）→ 翻面在答题区显示逐空对错与建议评分。
> 存储与同步始终走 Anki 自己的复习流程；判分结果只展示，不自动改卡片、不自动评分。
> 卡片生成工具见另一份说明 [`README-anki-generate.md`](README-anki-generate.md)。

---

## 1. 一句话理解

这是一套**独立于卡片生成器**的本地服务 + Anki 插件：

```
你（正面） 点「语音作答」/ 长按 Alt  → 录音（松开 Alt 进入待确认）
     │  Anki 插件（Junction 挂载到 addons21\anki_voice）
     ▼  翻面时把录音、题干、反面 span.ans 标准答案 发给判分服务
判分服务 127.0.0.1:18765（FastAPI）
     ├─ 转写：evoice（/api/transcribe；默认本地 127.0.0.1:18000，当前配置远程 https://voice.952137.xyz）
     ├─ 确定性层：文本归一 + 同音/口语宽容比对（不耗模型）
     └─ 语义层：大模型（OpenAI 兼容；默认本地 127.0.0.1:8080，当前配置远程 https://strata.952137.xyz/v1；不可用时自动降级为确定性结果）
     ▼
你（反面） 答题区出现判分盒：识别文本 / 逐空对错 / 总评 / 建议评分
```

- **不录音也能翻面**：不调服务、不转圈，反面只显示一行中性灰字「未录音，本次不判分」。
- **零卡片改动**：不修改卡片生成器（`build.py`、`config/config-anki-generate.yaml`、`src\anki_generate\`、`templates\`、`.state\`），标准答案只从运行时反面的 `span.ans` 读取。

---

## 2. 批处理脚本（`scripts\`）

项目根目录的 `scripts\` 下共 4 个批处理脚本（`.bat`，纯 ASCII、UTF-8 无 BOM + CRLF，双击即可运行）：

| 脚本位置 | 用来干嘛 | 何时用 | 幂等 |
|---|---|---|---|
| `scripts\voice_install_addon.bat` | 部署环境 + 挂载 Anki 插件：校验 `uv` / `.venv` / 依赖，并把 `src\anki_addon` 以 Junction 挂到 `addons21\anki_voice` | 首次部署 / 换机 / 项目目录搬家后 | 是 |
| `scripts\voice_start_service.bat` | 启动判分服务（`127.0.0.1:18765`）并等待 `/health` 就绪 | **每次用语音判题前** | 是（服务已启动时端口占用会报错，先停旧的） |
| `scripts\voice_stop_service.bat` | 按端口 18765 找到并终止服务进程 | 脚本化/验收需要确保服务已停止，或不想去任务栏找窗口时 | 是 |
| `scripts\anki_generate.bat` | 卡片生成一键入口（生成 apkg + 提交快照 + 打开报告），详见 [`README-anki-generate.md`](README-anki-generate.md) 第 4 节 | 需要重新生成卡片包时 | 是 |

### 2.1 `scripts\voice_install_addon.bat` — 部署与挂载插件

- **位置/名称**：`scripts\voice_install_addon.bat`
- **用途**：把本地运行环境和 Anki 插件一次性准备好；重复运行安全（已就绪的步骤自动跳过）。
- **执行步骤**：
  1. 定位项目根：取脚本所在目录的上一级（`%~dp0..`）。
  2. 查找 `uv`：先 `where uv`，找不到再依次检查常见安装路径（`%USERPROFILE%\.local\bin`、`%LOCALAPPDATA%\Programs\Python\Python312\Scripts`、`%USERPROFILE%\.cargo\bin`）；仍找不到则报 `[ERROR] uv not found ...` 并退出（退出码 1）。
  3. 检查 `.venv`：存在则跳过；不存在则执行 `uv venv --python 3.12 .venv`，失败或找不到解释器则报错退出。
  4. 检查依赖：按 `src\voice_service\requirements.txt` 逐个检查能否 import；缺包则 `uv pip install -r` 安装并复验，仍缺则报错退出；随后再 `uv sync --project <项目根> --python .venv\Scripts\python.exe` 同步 `pyproject.toml` 里的锁定依赖（失败只打 `[WARN]`，不中断）。
  5. 挂载插件：确保 `%APPDATA%\Anki2\addons21` 存在；若 `addons21\anki_voice` 已存在则跳过；否则 `mklink /J` 建 **Junction（目录联接）** 指向 `src\anki_addon`（不是复制文件，改代码后重启 Anki 即生效）。
  6. 打印 `Restart Anki to apply.` 并退出 0。

### 2.2 `scripts\voice_start_service.bat` — 启动判分服务

- **位置/名称**：`scripts\voice_start_service.bat`
- **用途**：启动本地判分服务 `voice_service.server`（监听 `127.0.0.1:18765`），启动前后做依赖探测与健康检查。
- **执行步骤**：
  1. 定位项目根并 `cd` 到项目根。
  2. 检查 `config\config-voice.json`：不存在则从 `config\config-voice.example.json` 复制一份，提示填写 evoice 口令后重跑本脚本并退出（退出码 1）；示例文件也缺失则报错退出。
  3. 读取配置：用 `.venv\Scripts\python.exe` 从配置里取出 `evoice_url`、`llm_base_url`、`llm_api_key`。
  4. 探测 evoice：先 `curl --noproxy "*" -f -s -m 2 http://127.0.0.1:18000/`；无响应再探配置里的 `<evoice_url>/`（超时 10 秒）；两者都失败只打 `[WARN] evoice not responding ...`，不阻止启动。
  5. 探测大模型：先探 `http://127.0.0.1:8080/`；无响应再带 `Authorization: Bearer <llm_api_key>` 探 `<llm_base_url>/models`（超时 10 秒）；两者都失败只打 `[WARN] LLM not responding ...`。
  6. 后台启动服务：`start "voice_service" /min .venv\Scripts\python.exe -m voice_service.server`（`PYTHONPATH=<项目根>\src`），出现一个标题为 `voice_service` 的最小化窗口。
  7. 轮询健康检查：请求 `http://127.0.0.1:18765/health`，最多 10 次、每次间隔约 1 秒、单次超时 8 秒（`/health` 内部要探测远程依赖）；成功打印 `Service ready: http://127.0.0.1:18765` 并退出 0；10 次都失败打印 `[ERROR] service not ready ...` 并退出 1。

### 2.3 `scripts\voice_stop_service.bat` — 停止判分服务

- **位置/名称**：`scripts\voice_stop_service.bat`
- **用途**：不依赖窗口操作，按端口精确停掉判分服务。
- **执行步骤**：
  1. 用 `netstat -aon` 查找 `:18765` 且处于 `LISTENING` 的行，取第 5 列 PID。
  2. 没找到：打印 `[INFO] nothing is listening on port 18765 ...` 并正常退出（退出码 0）。
  3. 找到：打印 `Stopping process PID=<pid> ...`，执行 `powershell -NoProfile -Command "Stop-Process -Id <pid> -Force"` 仅终止该 PID；失败打印 `[ERROR] failed to stop process ...` 并退出 1，成功打印 `Service stopped.` 并退出 0。

### 2.4 `scripts\anki_generate.bat` — 卡片生成一键入口

- **位置/名称**：`scripts\anki_generate.bat`（原根目录 `run_daily.bat`，2026-12-27 移入 `scripts\` 并改名）。
- **用途**：双击一键生成卡片包（等价 `uv run python build.py`），自动提交快照并打开汇总报告；不自动打开 apkg。
- **执行步骤**：见 [`README-anki-generate.md`](README-anki-generate.md) 第 4 节。

**日常关服务**：`voice_start_service.bat` 会另起一个标题为 `voice_service` 的**最小化黑窗口**，里面就是服务进程；直接点它的 `×` 关掉即等于停止服务（端口立即释放），一般不需要用 `voice_stop_service.bat`。
注意：`voice_start_service.bat` 自己的窗口在启动成功后会自动关闭；关它并不会停服务，要关的是最小化的 `voice_service` 窗口。

> 两个小坑：
> - 本机若设置了 `HTTP_PROXY/HTTPS_PROXY`，访问 `127.0.0.1` 需绕过代理（脚本里 curl 已带 `--noproxy "*"`，服务与插件代码里已设 `Session.trust_env=False`）。
> - `.bat` 文件统一 **UTF-8（无 BOM）+ CRLF 行尾**，开头 `chcp 65001 >nul 2>&1` + `set "PYTHONIOENCODING=utf-8"`；脚本内容为**纯 ASCII**（注释与 `echo` 提示均为英文，避免 cmd 在 UTF-8 代码页下截断多字节行）；`echo` 中的 `->` 要写成 `-^>`。

---

## 3. 日常使用步骤（SOP）

1. **首次部署**：双击 `scripts\voice_install_addon.bat`（自动校验并补齐 `uv` / `.venv` / 依赖包，再建 Junction，提示 `Restart Anki to apply.`）。
2. **确认依赖在线**（可缺，缺了有降级/提示；地址均以 `config\config-voice.json` 为准）：
   - evoice 语音识别服务：默认本地 `127.0.0.1:18000`，当前配置远程 `https://voice.952137.xyz`（必须，否则转写失败）；
   - 大模型：默认本地 `127.0.0.1:8080`，当前配置远程 `https://strata.952137.xyz/v1`（可选，不在线时自动降级，只用确定性层判分）。
3. **启动判分服务**：双击 `scripts\voice_start_service.bat`，等待出现 `Service ready: http://127.0.0.1:18765`。
4. **打开/重启 Anki**（首次挂载或改过插件代码后必须重启），开始复习：
   - **正面**：点「语音作答」或**按住 `Alt` 键**开始录音（红灯亮、「正在录音…」计时），**松开 `Alt` 键（或再点一次按钮）立即停止录音**（插件经 `POST /record_stop` 通知服务立刻收尾，不用等静音 2 秒或 60 秒上限）；静音 2 秒或超 60 秒也会自动停止。停止后进入**待确认**（不直接提交）：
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
5. **用完关闭**：直接关掉最小化的 `voice_service` 窗口（或运行 `scripts\voice_stop_service.bat`）；Anki 关掉即可。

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
scripts\             voice_install_addon.bat / voice_start_service.bat / voice_stop_service.bat / anki_generate.bat
tools\               执行宿主与验收脚本（acceptance_t13.py 等）
.venv\              统一虚拟环境（卡片生成 + 语音判题，Python 3.12，不入库）
```

- 虚拟环境用 `uv venv --python 3.12 .venv` 创建（全项目统一一个 `.venv`，不再有 `.venv-voice`）；依赖见 `pyproject.toml`（已含语音判题依赖，`src\voice_service\requirements.txt` 保留为语音依赖清单）；`scripts\voice_install_addon.bat` 会自动完成这两步（需本机已装 `uv`，并可用 Python 3.12）。
- 本次语音判题的完整需求/设计/开发计划见 `docs\语音判题\` 目录（架构设计、01–06 文档）。

### 4.2 `config\config-voice.json` 的关键项

| 字段 | 说明 |
|---|---|
| `evoice_url` / `evoice_password` | evoice 地址与登录口令（须与 evoice 端配置一致）。默认本地 `http://127.0.0.1:18000`；当前远程 Cloudflare：`https://voice.952137.xyz` |
| `listen_host` / `listen_port` | 判分服务监听地址，默认 `127.0.0.1:18765` |
| `microphone_device` / `max_record_seconds` / `silence_stop_seconds` | 录音设备（`null` 用默认）、最长录音 300s、静音 2s 自动停止 |
| `llm_base_url` / `llm_model` / `llm_timeout` / `llm_api_key` | 大模型（OpenAI 兼容）地址、模型名、超时与调用密钥。默认本地 `http://127.0.0.1:8080/v1`；当前远程 Cloudflare：`https://strata.952137.xyz/v1` |

> 改完配置需**重启服务**（重跑 `voice_start_service.bat`，先关旧窗口或跑 `voice_stop_service.bat`）才生效。
> 配置文件必须是**严格 JSON**，不能写 `//` 注释或尾逗号（服务加载器直接用 `json.loads`，带注释会在启动时报「配置文件 JSON 解析失败」）。
> 旧地址与新远程地址对照：evoice `http://127.0.0.1:18000` → `https://voice.952137.xyz`；大模型 `http://127.0.0.1:8080/v1` → `https://strata.952137.xyz/v1`。

---

## 5. 故障速查

| 现象 / 反面文案 | 含义 | 处理 |
|---|---|---|
| 「判分服务未启动，请先运行 scripts\voice_start_service.bat」 | 插件连不上 `127.0.0.1:18765`（错误码 `SERVICE_UNAVAILABLE`） | 运行 `scripts\voice_start_service.bat`，确认 `/health` 就绪后再试 |
| 「evoice 口令失效，请检查本地口令配置」 | evoice 登录返回 401（`AUTH_FAILED`） | 核对 `config\config-voice.json` 的 `evoice_password` 与 evoice 端配置（本地或远程），重启服务 |
| 「转写失败，请检查口令或服务（具体信息）」 | evoice 不可用/网络错误等其它失败 | 确认 evoice 地址在线（本地 18000 或配置的 `evoice_url`，当前远程 `https://voice.952137.xyz`）；看 `voice_service` 窗口日志 |
| 「录音失败，请检查麦克风设备（录音设备打开/读取失败: …）」 | 打开/读取麦克风失败（错误码 `RECORD_FAILED`） | 检查麦克风是否被其它程序占用、系统输入设备是否可用，在 `config\config-voice.json` 指定 `microphone_device` 后重启服务 |
| 反面显示「LLM 不可用，已降级」 | 大模型不在线或超时（本地 8080 或配置的 `llm_base_url`，当前远程 `https://strata.952137.xyz/v1`） | 可继续使用（确定性层已判分）；恢复模型服务或网络后重试 |
| 启动服务报「配置文件 JSON 解析失败」 | `config\config-voice.json` 里写了 `//` 注释或尾逗号 | 删除注释/尾逗号，保证严格 JSON 后重跑 `voice_start_service.bat` |
| 点录音 Anki 卡住/闪退 | 历史问题：后台线程直调 UI 已修（主线程调度）；服务没起会立刻触发错误回调 | 确认已启动判分服务；异常见 Anki 的 `crash.log` |
| 反面一直转圈 | 历史问题：未录音翻面已改为「未录音，本次不判分」；录音后一直转看服务日志 | 确认服务在线；看 `voice_service` 窗口输出 |

---

## 6. 开发、测试与验收

```bat
rem 全量单元/集成测试（262 个用例）
.venv\Scripts\python.exe -m pytest tests\voice -q

rem 验收矩阵（服务/真实 evoice 401/LLM 离线降级/零卡片改动，需按脚本内前置条件准备）
.venv\Scripts\python.exe tools\acceptance_t13.py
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
