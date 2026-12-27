# anki_generate — 业务处理流程说明

> 把《软考高项客观题考点》各章 Markdown 的「二、考点集锦」转成 Anki 填空卡片。
> 一个文档 = 一章 = 一个 `.apkg` 包；MD 更新后默认全量出包，尽量不破坏已刷卡的复习进度。
> 技术路线：纯本地单向构建器，`MD → 解析 → 渲染 → 快照差分 → genanki 打包 → 人工导入 Anki`。
> 不装 AnkiConnect、不读 Anki 数据库、不自动导入、不自动删卡。
>
> 仓库里的另一套独立服务「语音判题」（正面录音作答、反面自动判分）请看 [`README-voice.md`](README-voice.md)。

---

## 1. 端到端业务流程总览

**一句话理解这个工具**：每章考点笔记是一个 Markdown 文件，工具把每个文件转成 Anki 卡片包（`.apkg`），你手动导入 Anki 即可。笔记更新后重新运行，只会处理有变化的章节。

整个流程回答三个问题：

- **哪些章节需要重新生成？** → ② 内容指纹判定：拿当前文件与上次记录的"指纹"（大小 + 校验和）比对，没变就跳过。
- **包里装什么、和上次比有什么变化？** → ③④⑤⑥：解析 → 渲染 → 与快照差分 → 打包。
- **怎么记录"这次已经生成过了"？** → ⑦ 提交快照 + ⑨ 写报告。

```
[MD 源文件]   一章一个文件；目录与命名规则在 config/config-anki-generate.yaml 配置。
              例：D:\Notes\...\高项\01.客观题考点 - 第六章 项目管理概论.md
     │
     ▼ ① 配置加载与发现 —— 「工具处理哪些文件？」
     │    config/config-anki-generate.yaml 里一个科目（卡片源）一个节点：源目录、文件名模式、牌组/标签命名规则。
     │    工具按模式扫描目录找到章节文件，并从文件名派生 章号/章名/牌组名 等。
     │    model_id / id_salt / scope 等标识在科目之间不得重复，重复即报错，防止 Anki 卡片串线。
     ▼ ② 内容指纹判定 —— 「这章改过没有？改过的才处理，没改的整体跳过。」
     │    快照（snapshot.json.sources）里存着每个源文件的大小和 sha256 校验和（即文件"指纹"）。
     │    处理每个文件前，工具重算当前指纹并与记录比对：
     │      · 大小与校验和都相同 → 内容一个字没变 → 该章整体跳过（不解析/不渲染/不出包）
     │      · 不同、或没有记录 → 重新处理
     │    为什么用指纹而不比较修改时间：多机同步（git/网盘）后修改时间必变、内容常没变，
     │    比指纹才不会白跑全量重算。
     ▼ ③ 解析 —— 「把一章切分成一个个考点。」
     │    只读「## 二、考点集锦」一节；每个整行 **考点 标题** 是一个考点，对应一张卡。
     │    正文里的 **加粗片段** 被标记为挖空（复习时要填出的部分）。
     │    同章标题重复视为错误：仅该文档失败（退出码 2），其余章节照常。
     ▼ ④ 渲染 —— 「把每个考点变成卡片的正反面内容。」
     │    一考点一卡：正面是挖掉空位的文字，反面是全文并高亮挖空处。
     │    图片与 mermaid 图：```mermaid 代码块在构建期渲染成 SVG 图片
     │    （用系统自带 Edge 浏览器 + 内置 templates/mermaid.min.js，无需安装 Node），
     │    只放在反面；渲染结果缓存到 .state/mermaid_cache/，避免重复渲染。
     │    每个考点同时算出 content_hash（四个字段的 sha256），供 ⑤ 判定变更。
     ▼ ⑤ 快照差分 —— 「和上次比，哪些是新的 / 变了的 / 没了的？」
     │    拿本章考点集合与 snapshot.json 中该章的记录比对：
     │      · 标题新出现 → 新增；标题在但 content_hash 变了 → 内容变更
     │      · 上次有、这次没了 → 应删除（输出候选删除清单，供人工核对）
     │    一「删除」加一「新增」文字相近时，会提示可能是改名。
     ▼ ⑥ 打包 —— 「把卡片写成 .apkg。」
     │    默认全量打包本章全部考点（含未变更的）；--incremental 只装 新增 + 变更。
     │    卡片使用固定 model_id 与稳定 guid：导入时 Anki 按 guid 匹配已有笔记原地更新，
     │    复习进度保留、不会变成重复卡。本章引用的图片一并打进包里。
     │    打包成功后，把本章渲染结果 + 源文件指纹记为一条「待提交条目」。
     ▼ ⑦ 提交快照 —— 「记下『这章已经按这份内容生成过了』。」
     │    本次收集的所有待提交条目合并进 snapshot.json 一次性落盘。
     │    下次运行就以它为基线做差分与指纹判定。--dry-run 试运行不提交。
     ▼ ⑧ 清理孤儿 mermaid 缓存 —— 「删掉不再被引用的缓存图。」
     │    mermaid 源码改动后旧缓存文件成为孤儿，按快照记账（mermaid_caches）删除。
     │    其它章节的文件不碰；缓存可再生，误删最多下次重渲染一次。
     ▼ ⑨ 报告与清单落盘 —— 「告诉你这次生成了什么、要人工清理什么。」
     │    output/report_all.txt（总汇总）、output/generated_packages.txt（本次生成的包清单）、
     │    delete_list_NN.txt（候选删除的旧卡，有删除项时才写）。
     ▼
[你（人工）]  ⑩ 到 output/ 分批导入 apkg 到 Anki（分几次导入，避免多章同时导入报错）
          ⑪ 按删除清单核对后删除旧卡（清单只是候选，核对后再删）
          ⑫ 同步 AnkiWeb
```

---

## 2. 各阶段职责详解

### ① 配置加载与发现（config.py）
- `config/config-anki-generate.yaml` 的 `sources` 是卡片源列表，一个节点 = 一个科目（独立源目录 / 命名规则 / 笔记类型 / 牌组 / 标签 / 命名空间 `scope`）。
- 新增章节：按命名规则放入源目录即可；新增科目：复制一个配置节点即可。
- `scope` 命名空间统一作用于 ① note guid ② 第一字段 ③ 快照键 ④ 输出子目录；高项 `scope` 为空。
- 禁用源 / 目录不存在的源只警告跳过，退出码 0。

### ② 内容指纹判定（source.py）
- 判定视图 = `snapshot.json.sources`；快照在生成后直接提交。
- 比对 `size + sha256`（多机同步友好）。四种状态：`new` / `unchanged`（跳过）/ `updated`（size 或 hash 变化）/ `forced`。

### ③ 解析（parser.py）
- 考点边界：整行 `**考点 标题**`；正文为该标题行至下一个标题行之间。
- 加粗标记：`_mark_bold` 把 `**...**` 替换为带序号的 slot 占位，收集原文与行号。
- D3 唯一性：同章重复标题即抛 `DuplicateTitleError`，该文档不写 apkg / 不提交快照，退出码 2。

### ④ 渲染（renderer.py + mermaid.py + templates/）
- 四字段笔记类型 `高项·考点填空卡`：`考点标题`（第一字段，`第六章::标题`）、`正面内容`、`反面内容`、`考点所属章节`。
- 正面：加粗片段 → 固定 6em 的 `<span class="blank">`（无文字无编号，避免泄题）；不含任何 `<img>`。
- 反面：全文展示，仅实际挖空片段用 `<span class="ans">` 高亮；保留图片（basename 形式）。
- 模板：暖黄配色，正反面均有 `.ag-head` 标题胶囊（不显示章节名）；背面不含 `{{FrontSide}}`、不重复题干；适配 `.nightMode`。
- mermaid：```mermaid 代码块构建期渲染成 SVG（headless Edge + 内置 `templates/mermaid.min.js`，**无 Node 依赖**），走图片管线嵌入**反面**；正面不显示（D8）；渲染失败保留代码块并 warning。缓存 `.state/mermaid_cache/{包名前缀}_{键}.svg`（纳入 git 多机同步；同图不同章各存一份、同章重复共享）；快照章节节点 `mermaid_caches` 记账，快照提交后按章清理孤儿。

### ⑤ 快照差分（builder.py + snapshot.py）
- 快照只表示「上次已确认导入的状态」，**不是 Anki 真实状态**；手工删卡/换设备/重装都会漂移，故删除清单只作候选，必须人工核对。
- 主键三件套：逻辑主键 = 考点标题；稳定 guid = `guid_for(*guid_prefix, 标题)`（不含内容 hash）；内容指纹 = sha256(...) 仅用于判定变更。

### ⑥ 包模式与打包（cli.py + builder.py）
- `full = not args.incremental or diff.snapshot_missing`；`points = 全部考点 if full else added + changed`。
- 默认全量：本章全部考点（含未变更）；`--incremental` 时只含 added + changed。
- 无新增/变更且非全量 → 不生成 apkg（报告标注「无新增/变更笔记，未生成 apkg」）。
- genanki 字段 HTML 不被转义，模板/表格/图片可安全写入。

### ⑦ 快照直接提交（snapshot.py + cli.py）
- 生成包后收集本次处理章节的 notes + 源文件指纹，阶段 2 通过 `commit()` 一次性写入 `snapshot.json`。
- 无 `snapshot.pending.json`、无 `snapshot.bak.json`；`--dry-run` 不提交。

### ⑧ 清理孤儿 mermaid 缓存（cli.py）
- 提交后按已提交章节的 `mermaid_caches` 记账，枚举 `.state/mermaid_cache/` 下该章包名前缀的实际文件，删除多出的孤儿。
- 未更新、出错或其它章节的文件一律不碰；缓存可再生，误删最多导致下次重渲染一次；`--dry-run` 跳过。

### ⑨ 报告落盘（builder.py）
- 只要不是「全部文档失败」，就按各文档 `out_subdir` 在有删除项时写 `delete_list_NN.txt`，根目录写 `report_all.txt` 与 `generated_packages.txt`。全部失败时不创建任何 output 产物。
- 排序：逐文档章节条目按（卡片源、章号）升序；删除项按标题升序；`generated_packages.txt` 按路径升序。

---

## 3. 快照状态机

```
[空快照/首次运行] ──生成 apkg──► [snapshot.json 已提交]
      │                              │
      │     MD 未更新 ──► 直接跳过    │
      │     MD 更新   ──► 再次生成（基于快照差分，提交覆盖该章条目）
      └──快照丢失/换设备──► [全量包（默认）]
```

---

## 4. 批处理脚本 `scripts\anki_generate.bat`

- **位置/名称**：`scripts\anki_generate.bat`（原根目录 `run_daily.bat`，2026-12-27 移入 `scripts\` 并改名；纯 ASCII、UTF-8 无 BOM + CRLF，双击运行）。
- **用途**：一键生成卡片包（等价于在项目根目录执行 `uv run python build.py`）：为有更新的章节出包 + 直接提交快照 + 打开 `output\report_all.txt`；**不自动打开 apkg**，不弹任何交互确认。
- **执行步骤**：
  1. 定位项目根：取脚本所在目录的上一级（`%~dp0..`）并 `cd` 进去；设置 `PYTHONIOENCODING=utf-8`，以及 `REPORT=output\report_all.txt`、`PKGLIST=output\generated_packages.txt`。
  2. 检查 `uv`：PATH 里找不到则报 `[ERROR] uv not found ...`，退出码记 1 并跳到收尾。
  3. 删除上一次的 `output\generated_packages.txt`，避免残留旧清单。
  4. 执行 `uv run python build.py %*`（所有参数原样透传），记录退出码。
  5. 按退出码打印结果说明：`0` 正常（未更新章节已跳过）；`2` 至少一个文档失败（看报告「错误明细」）；其它 运行未成功，并列出常见原因。
  6. 检查 `output\report_all.txt`：不存在（全部文档失败时不会生成）则提示并跳到收尾。
  7. 递归查找 `output\delete_list_*.txt`：存在则打印 `[NOTE]` 提示并列出文件名，提醒手动导入 apkg 后按清单核对删旧卡。
  8. 若环境变量 `ANKI_AUTO=1`：打印 `[AUTO] skipped opening the report and exiting now.`，直接以 build 的退出码退出（供计划任务使用）。
  9. 否则用系统默认程序打开 `output\report_all.txt`，并提示 apkg 在 `output\` 目录需手动分批导入。
  10. 收尾：打印「快照已在生成后直接提交；导入 apkg 后按删除清单删旧卡，再同步 AnkiWeb」，等待 2 秒（`ping -n 3 127.0.0.1` 纯延时）后自动关窗；双击启动时用 `EXIT` 关闭窗口，在已有终端里用 `EXIT /B` 只退出脚本、不关终端。
- **参数透传**：`scripts\anki_generate.bat --dry-run`、`scripts\anki_generate.bat --full --chapter 第六章` 等（参数含义见第 6 节）。
- **何时用**：笔记更新后需要重新出包时；首次使用前确认已安装 `uv`、`config\config-anki-generate.yaml` 的 `sources` 配置正确。

---

## 5. 日常操作 SOP（人工）

1. **双击 `scripts\anki_generate.bat`**（等价 `uv run python build.py`，脚本步骤见第 4 节）：为有更新的章节生成全量 apkg + 直接提交快照 + 打开 `output\report_all.txt` 即止，不自动打开 apkg。
2. **到 `output/` 手动逐个导入 apkg**（分批，避免多章同时导入报错），在 Anki 导入对话框点「导入」并保持默认选项。
3. **按 `report_all.txt` / `delete_list_NN.txt` 的搜索式**核对并删除旧卡。
4. **同步 AnkiWeb**。

> Anki 导入时按 note guid 匹配更新已有笔记、保留复习进度；相同内容不会重复建卡。快照已在生成后直接提交，无需任何手动确认步骤。

---

## 6. 命令行参数

| 参数 | 作用 |
|---|---|
| `--chapter` | 只处理指定章节（`第六章` / `06` / 章名）；默认全部 |
| `--source` | 只处理指定卡片源（name 子串） |
| `--all` | 处理全部章节（默认行为，显式写出便于阅读） |
| `--dry-run` | 只出报告，不写 apkg、不提交快照；同样遵守内容指纹判定 |
| `--full` | 忽略内容指纹判定，强制重算所有章节（包默认即全量） |
| `--incremental` | 增量包，只含 added + changed（默认全量） |
| `--force` | 忽略内容指纹判定强制重算；改了模板/渲染代码但 MD 未变时必须加 |
| `--out` | 覆盖输出目录 |

`scripts\anki_generate.bat` 参数原样透传给 `build.py`，如 `scripts\anki_generate.bat --full --chapter 第六章`。

---

## 7. 输出产物

| 产物 | 生成条件 | 内容 |
|---|---|---|
| `output/NN_章名.apkg`（高项在根目录；其余在 `output/<scope>/`） | 章节有更新（默认全量；`--incremental` 时含有新增/变更） | 一章一包：笔记、笔记类型、模板、本包引用图片 media |
| `delete_list_NN.txt` | 该章存在删除项 | 随包同目录；删除清单（附 Anki 搜索式），供核对删旧卡 |
| `output/report_all.txt` | 同上 | 全部卡片源汇总：源状态、逐文档状态、删除汇总、错误明细 |
| `output/generated_packages.txt` | 同上 | 本次新生成 apkg 相对路径，带 `# generated_at` / `# count` / `# snapshot_updated` |

---

## 8. 退出码

| 码 | 含义 |
|---|---|
| `0` | 正常（含跳过、含部分源被跳过） |
| `1` | 环境/前置错误（配置唯一性校验失败、无匹配文档、`--source` 未命中、快照损坏等） |
| `2` | 至少一个文档处理失败（报告含错误明细，仍会打开） |

> 单个卡片源目录不存在不算错误；`snapshot.json` 版本不匹配只降级为警告并按「快照缺失」生成全量包。

---

## 9. 关键稳定性约束

- **guid 不含内容 hash**：只由命名空间与标题派生，内容一改 guid 不变，导入才不会变重复卡。
- **`model_id` / `id_salt` / `note_type` / `deck_prefix` / `tag_prefix` 一旦使用不得修改**：ID 漂移会让 Anki 新建重名笔记类型并切断更新链。
- **快照直接提交**：生成后把本次处理章节直接写入 `snapshot.json`；无 pending / bak 文件，无手动确认步骤。

---

> 详细架构与决策记录见 `docs/考点卡片生成/ARCHITECTURE.md` 与 `docs/考点卡片生成/高项考点卡片-需求规格.md`。
> 语音判题功能的可行性研究与架构设计见 `docs/语音判题/01_语音判题-可行性研究.md` 与 `docs/语音判题/语音判题-架构设计.md`。
