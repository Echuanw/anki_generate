# anki_generate — 业务处理流程说明

> 把《软考高项客观题考点》各章 Markdown 的「二、考点集锦」转成 Anki 填空卡片。
> 一个文档 = 一章 = 一个 `.apkg` 包；MD 更新后默认全量出包，尽量不破坏已刷卡的复习进度。
> 技术路线：纯本地单向构建器，`MD → 解析 → 渲染 → 快照差分 → genanki 打包 → 人工导入 Anki`。
> 不装 AnkiConnect、不读 Anki 数据库、不自动导入、不自动删卡。

---

## 1. 端到端业务流程总览

```
[MD 源文件]                                                     (D:\Notes\...\高项\01.客观题考点 - 第N章 *.md)
     │
     ▼  ① 配置加载与校验            config.py  Config.load / _validate / discover_sources / chapter_meta
     │     · 读取 config.yaml 的 sources（一个节点 = 一个科目/卡片源）
     │     · 8 类标识唯一性 fail-fast（model_id / id_salt / scope / 包名 / deck_id / tag / 首字段 / 命名空间）
     │     · 按各源 source_glob 自动发现章节文档，从文件名派生 章号/章名/牌组/tag/包名/deck_id
     ▼
     │  ② mtime 章节的最近更新时间判定     source.py  classify
     │     · 比对 mtime_ns + size（sha256 兜底，防云同步保留时间戳）
     │     · unchanged → 章节直接跳过（不解析/不渲染/不写包/不写快照）
     │     · new / updated / same_mtime_content_changed / forced → 继续
     ▼
     │  ③ 解析                     parser.py  parse_file / _mark_bold
     │     · 仅取「## 二、考点集锦」到下一个「##」之间的内容
     │     · 整行 **考点 标题** 作为切分边界；标题行加粗先剥离，不进挖空集合
     │     · 所有 **加粗片段** 替换为 <span class="slot" data-n> 占位并收集原文/行号
     │     · D3 同章标题重复 → DuplicateTitleError（该文档终止，退出码 2，其余文档照常）
     │     · 脏数据（括号残缺/跨行加粗/空加粗）只输出 warnings，不静默修正
     ▼
     │  ④ 渲染                     renderer.py  render_chapter / render_point
     │     · markdown-it-py（html + table）→ BeautifulSoup 后处理
     │     · 一考点一卡（D1）：正面挖空、反面全文
     │     · D10：仅表格首行（表头行）加粗不挖空；数据行含第一列一律挖空
     │     · 图片（D8）：src 改写为带 8 位内容 hash 的 basename；正面彻底去图，反面保留
     │     · 生成 content_hash = sha256(首字段 + 正面HTML + 反面HTML + 章节字段)
     ▼
     │  ⑤ 快照差分                 builder.py  compute_diff  +  snapshot.py
     │     · 与 .state/snapshot.json（上次已确认导入状态）比对
     │     · 以考点标题为键、content_hash 为值 → 新增 / 内容变更 / 未变更 / 应删除
     │     · 对「删除+新增」用 SequenceMatcher(≥0.6) 给出疑似重命名提示
     ▼
     │  ⑥ 决定包模式与打包          cli.py + builder.py  write_package
     │     · full = not args.incremental or diff.snapshot_missing
     │     · 默认全量 → 本章全部考点（含未变更）
     │     · --incremental → 增量，只含 added + changed
     │     · 快照缺失 → 强制全量
     │     · genanki：固定 model_id、四字段、稳定 guid、分章牌组与标签、media_files（只带本包引用的图片）
     ▼
     │  ⑦ 写待确认快照             snapshot.py  update_pending
     │     · 逐章累加 pending（notes + 源文件指纹），此时尚未提交
     ▼
     │  ⑧ 报告与清单落盘           builder.py  build_report / build_summary / write_package_list
     │     · delete_list_NN.txt（有删除项时）、report_all.txt（汇总）、generated_packages.txt
     │     · 删除项按标题升序；章节条目、包名条目按（卡片源、章号）升序
     ▼
     │  ⑨ 自动确认快照             cli.py + snapshot.py  confirm()
     │     · 落盘后直接提交本次章节的 pending 到 snapshot.json（先备份 .bak.json）
     │     · --dry-run 不确认；--confirm 保留为手动兜底
     ▼
[output/ 产物]   ──►  ⑩ 按删除清单核对删旧卡 ──► ⑪ 人工导入 Anki（分批）
```

---

## 2. 各阶段职责详解

### ① 配置加载与发现（config.py）
- `config.yaml` 的 `sources` 是卡片源列表，一个节点 = 一个科目（独立源目录 / 命名规则 / 笔记类型 / 牌组 / 标签 / 命名空间 `scope`）。
- 新增章节：按命名规则放入源目录即可；新增科目：复制一个配置节点即可。
- `scope` 命名空间统一作用于 ① note guid ② 第一字段 ③ 快照键 ④ 输出子目录；高项 `scope` 为空以兼容旧版。
- 禁用源 / 目录不存在的源只警告跳过，退出码 0。

### ② mtime 判定（source.py）
- 判定视图 = `snapshot.json.sources` + `pending.sources`（pending 覆盖），因此「已生成包但还没 confirm」不会重复生成。
- 五种状态：`new` / `unchanged`（跳过）/ `updated` / `same_mtime_content_changed`（sha256 兜底）/ `forced`。

### ③ 解析（parser.py）
- 考点边界：整行 `**考点 标题**`；正文为该标题行至下一个标题行之间。
- 加粗标记：`_mark_bold` 把 `**...**` 替换为带序号的 slot 占位，收集原文与行号。
- D3 唯一性：同章重复标题即抛 `DuplicateTitleError`，该文档不写 apkg / pending / 已确认快照，退出码 2。

### ④ 渲染（renderer.py + templates/）
- 四字段笔记类型 `高项·考点填空卡`：`考点标题`（第一字段，`第六章::标题`）、`正面内容`、`反面内容`、`考点所属章节`。
- 正面：加粗片段 → 固定 6em 的 `<span class="blank">`（无文字无编号，避免泄题）；不含任何 `<img>`。
- 反面：全文展示，仅实际挖空片段用 `<span class="ans">` 高亮；保留图片（basename 形式）。
- 模板：暖黄配色，正反面均有 `.ag-head` 标题胶囊（章节 span 已注释、不再显示章节名）；背面不含 `{{FrontSide}}`、不重复题干；适配 `.nightMode`。
- mermaid（v4.9）：```mermaid 代码块构建期渲染成 SVG（headless Edge + 内置 `templates/mermaid.min.js`，**无 Node 依赖**），走图片管线嵌入**反面**；正面不显示（D8）；渲染失败保留代码块并 warning。

### ⑤ 快照差分（builder.py + snapshot.py）
- 快照只表示「上次已确认导入的状态」，**不是 Anki 真实状态**；手工删卡/换设备/重装都会漂移，故删除清单只作候选，必须人工核对。
- 主键三件套：逻辑主键 = 考点标题；稳定 guid = `guid_for(*guid_prefix, 标题)`（不含内容 hash）；内容指纹 = sha256(...) 仅用于判定变更。

### ⑥ 包模式与打包（cli.py + builder.py）
- `full = not args.incremental or diff.snapshot_missing`；`points = 全部考点 if full else added + changed`。
- 默认全量：本章全部考点（含未变更）；`--incremental` 时只含 added + changed。
- 无新增/变更且非全量 → 不生成 apkg（报告标注「无新增/变更笔记，未生成 apkg」）。
- genanki 字段 HTML 不被转义，模板/表格/图片可安全写入。

### ⑦ 两阶段快照与自动确认（snapshot.py + cli.py）
- 生成包先写 `snapshot.pending.json`；报告落盘后**自动确认**，把本次处理章节的 pending notes + sources 记录搬进 `snapshot.json` 并弹出该章 pending。
- confirm 前自动备份 `.bak.json`；`--dry-run` 不确认；`--confirm` 保留为手动兜底入口。

### ⑧ 报告落盘（builder.py）
- 只要不是「全部文档失败」，就按各文档 `out_subdir` 在有删除项时写 `delete_list_NN.txt`，根目录写 `report_all.txt` 与 `generated_packages.txt`。全部失败时不创建任何 output 产物。
- 排序：逐文档章节条目按（卡片源、章号）升序；删除项按标题升序；`generated_packages.txt` 按路径升序。

---

## 3. 快照状态机

```
[空快照/首次运行] ──生成 apkg──► [pending]  ──再次生成/其它章──► [pending 累加]
      │                              │
      │                              ├──落盘后自动 confirm（--confirm 兜底）──► [snapshot.json 已确认]
      │                              │                │
      │                              │     MD 未更新 ──► 直接跳过
      │                              │     MD 更新   ──► 再次生成（基于已确认快照差分）
      └──快照丢失/换设备──► [全量包（默认）]
```

---

## 4. 日常操作 SOP（人工）

1. **双击 `run_daily.bat`**（等价 `uv run python build.py`）：为有更新的章节生成全量 apkg + 自动确认快照 + 打开 `output\report_all.txt` 即止，不自动打开 apkg。
2. **到 `output/` 手动逐个导入 apkg**（分批，避免多章同时导入报错），在 Anki 导入对话框点「导入」并保持默认选项。
3. **按 `report_all.txt` / `delete_list_NN.txt` 的搜索式**核对并删除旧卡。
4. **同步 AnkiWeb**。

> Anki 导入时按 note guid 匹配更新已有笔记、保留复习进度；相同内容不会重复建卡。快照已在生成后自动确认，无需再手动执行 `--confirm`（保留为兜底入口）。

---

## 5. 命令行参数

| 参数 | 作用 |
|---|---|
| `--chapter` | 只处理指定章节（`第六章` / `06` / 章名）；默认全部 |
| `--source` | 只处理指定卡片源（name 子串），也可限定 `--confirm` 范围 |
| `--all` | 处理全部章节（默认行为，显式写出便于阅读） |
| `--dry-run` | 只出报告，不写 apkg、不写 pending；同样遵守 mtime 判定 |
| `--full` | 忽略 mtime 判定，强制重算所有章节（包默认即全量） |
| `--incremental` | 增量包，只含 added + changed（默认全量） |
| `--force` | 忽略 mtime 强制重算；改了模板/渲染代码但 MD 未变时必须加 |
| `--confirm` | 手动提交 pending 到已确认快照（兜底入口；正常已自动确认） |
| `--out` | 覆盖输出目录 |

`run_daily.bat` 参数原样透传给 `build.py`，如 `run_daily.bat --full --chapter 第六章`。

---

## 6. 输出产物

| 产物 | 生成条件 | 内容 |
|---|---|---|
| `output/NN_章名.apkg`（高项在根目录；其余在 `output/<scope>/`） | 章节有更新（默认全量；`--incremental` 时含有新增/变更） | 一章一包：笔记、笔记类型、模板、本包引用图片 media |
| `delete_list_NN.txt` | 该章存在删除项 | 随包同目录；删除清单（附 Anki 搜索式），供核对删旧卡 |
| `output/report_all.txt` | 同上 | 全部卡片源汇总：源状态、逐文档状态、删除汇总、错误明细 |
| `output/generated_packages.txt` | 同上 | 本次新生成 apkg 相对路径，带 `# generated_at` / `# count` / `# pending_updated` |

---

## 7. 退出码

| 码 | 含义 |
|---|---|
| `0` | 正常（含跳过、含部分源被跳过） |
| `1` | 环境/前置错误（配置唯一性校验失败、无匹配文档、`--source` 未命中、pending 损坏等） |
| `2` | 至少一个文档处理失败（报告含错误明细，仍会打开） |

> 单个卡片源目录不存在不算错误；`snapshot.json` 版本不匹配只降级为警告并按「快照缺失」生成全量包。

---

## 8. 关键稳定性约束

- **guid 不含内容 hash**：只由命名空间与标题派生，内容一改 guid 不变，导入才不会变重复卡。
- **`model_id` / `id_salt` / `note_type` / `deck_prefix` / `tag_prefix` 一旦使用不得修改**：ID 漂移会让 Anki 新建重名笔记类型并切断更新链。
- **两阶段提交**：生成先写 pending，报告落盘后自动确认提交 `snapshot.json`；`--confirm` 保留为手动兜底入口。

---

> 详细架构与决策记录见 `docs/ARCHITECTURE.md` 与 `docs/高项考点卡片-需求规格.md`。
