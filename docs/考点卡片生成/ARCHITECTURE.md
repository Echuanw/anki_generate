# anki_generate 项目架构与功能说明

> 记录日期：2026-11-08　|　最后修订：2026-12-24　|　对应实现：**v4.8（移除自动打开 apkg / 导入交互；精简开发测试文件）**（需求规格见 `docs/考点卡片生成/高项考点卡片-需求规格.md`）
> **模板修订（2026-12-24）**：`templates/front.html` / `back.html` 的 `.ag-head` 中章节 span（`{{考点所属章节}}`）已注释、不再显示；字段与渲染逻辑不变。见 6.1 / 11.7。
> 项目目录：`D:\Code\Workspace\anki_generate`　|　运行环境：Python 3.13.14 + uv 0.13.1
>
> 本文档描述**代码实际怎么组织、每个模块做什么、数据怎么流动**，供日后维护与接手使用；
> 「为什么这样设计」的规则依据、决策记录与验收标准仍以 `docs/考点卡片生成/高项考点卡片-需求规格.md` 为准。
>
> **v4.8 变更摘要（2026-12-20）**：`scripts\anki_generate.bat` 不再自动打开 apkg、不再弹交互确认，流程到 genanki 打包 + 打开报告即结束，导入改由用户在 Anki 手动分批进行（避免多章同时更新时批量导入报错）。已删除 `tests/test_pipeline.py`（及 `tests/`）、`.pytest_cache/`、`src/**/__pycache__/`、`output/card_preview.html`、`output/preview_media/`、`.state/snapshot.bak.json`。下文凡描述这些文件/步骤处，均以本节为准。

## 1. 项目定位与核心思路

1.1 **目标**：把《信息系统项目管理师（软考高项）客观题考点》各章 Markdown 中「二、考点集锦」的内容，转成 Anki 填空卡片；MD 更新后默认全量出包，尽量不破坏已刷卡的复习进度。

1.2 **一个文档 = 一章 = 一个 .apkg 包**。`config.yaml` 的 `sources` 是卡片源列表，一个节点 = 一个科目（独立源目录 / 命名规则 / 笔记类型 / 牌组 / 标签 / 命名空间）；各源按自己的 `source_glob` 自动发现，新增章节只需按命名放入目录，新增科目只需复制一个配置节点。生成逻辑（解析、渲染、差分、打包、模板）各源完全复用。

1.3 **技术路线**：纯本地单向构建器，`MD → 解析 → 渲染 → 快照差分 → genanki 打包 → 人工导入 Anki`。
    - 不装 AnkiConnect、不读 Anki 数据库、不自动导入、不自动删卡。
    - 「更新已有笔记」交给 Anki 导入 apkg 时的原生机制（按 note guid 匹配、字段较新则更新，卡片与调度数据不动）。
    - 「删除考点」由脚本输出**候选删除清单**（附 Anki 搜索式），人工核对后在 Anki 中删除。

1.4 **为什么需要本地快照**：apkg 只能写、不能读，脚本无法知道 Anki 里现有哪些卡。因此用 `.state/` 下的 JSON 保存「上次已确认导入的考点集合 + 源文件指纹」，据此推算新增 / 变更 / 删除，实现**读不到的那一半**。

1.5 **三个不可动摇的稳定性约束**（写进代码与配置）：
    - `guid = genanki.guid_for(*meta.guid_prefix, 考点标题)`；高项的 `guid_prefix` 恰为 `(章节,)`，与旧版逐字一致，新增科目为 `(scope, 章节)`。只由命名空间与标题派生，**绝不能拼内容 hash**，否则内容一改 guid 就变，导入会变成重复卡。
    - 每个源各有 `model_id` / `id_salt` / `note_type` / `deck_prefix` / `tag_prefix`，一旦使用不得修改；`deck_id = stable_id(id_salt, "deck", 章节)`。ID 漂移会让 Anki 新建重名笔记类型（`-1`、`-2`…）并切断更新链。
    - 快照采用**直接提交**：生成包后把本次处理章节直接写入 `snapshot.json`；无 pending / bak 文件，无 `--confirm`。

1.6 **v4.4 多源隔离的关键设计——`scope` 命名空间**：高项节点 `scope: ""`（兼容旧版），新增节点省略 `scope` 时默认取 `name`。它统一作用于 ① note guid ② 第一字段 ③ 快照 `chapters` / `sources` 的键 ④ 输出子目录。高项因此**无需迁移快照、不会触发全量重建、已导入卡片的复习进度链完整保留**；新增科目的一切标识自动与高项错开。加载时 `Config._validate()` 对 8 类标识做唯一性 fail-fast，防止复制节点忘记改 ID。

## 2. 目录结构

```
anki_generate/
├── build.py                        # Python 入口：把 src/ 加入 sys.path，调用 cli.main()
├── scripts/anki_generate.bat       # Windows 日常一键：生成 + 打开报告即止（v4.8 起不再自动打开 apkg / 弹导入确认；脚本步骤见 README-anki-generate.md 第 4 节）
├── config.yaml                     # 全局配置 + sources 卡片源列表（复制节点即可新增科目）
├── pyproject.toml / uv.lock        # 依赖声明与锁文件；uv venv 包管理
├── .venv/                          # uv 创建的虚拟环境（不入库）
├── src/anki_generate/
│   ├── __init__.py
│   ├── config.py                   # 多源 Config（含唯一性校验）/ ChapterMeta(+scope 命名空间) / 稳定 ID / 发现 / 章节元数据
│   ├── source.py                   # 源文件指纹与内容判定（size + sha256，不依赖 mtime）
│   ├── parser.py                   # MD → Chapter/Point/Slot；D3 唯一性 fail-fast
│   ├── renderer.py                 # MD → HTML；D10 表头行排除；图片 media 改写 + 正面去图；正反面字段与内容指纹
│   ├── mermaid.py                  # mermaid 代码块 → SVG：headless Edge/Chrome + 内置 templates/mermaid.min.js；缓存 .state/mermaid_cache/（带包名前缀，F25）
│   ├── snapshot.py                 # 快照 v2：两阶段提交、pending 合并、v1 迁移；键带 scope 命名空间
│   ├── builder.py                  # 差分、单章报告、运行汇总（含卡片源状态）、genanki 打包（含 media_files）
│   └── cli.py                      # 参数解析、逐源逐文档编排、--source 过滤、错误隔离、退出码
├── templates/
│   ├── front.html                  # 正面模板（qfmt）
│   ├── back.html                   # 背面模板（afmt）；v4.3 起含 ag-head 标题栏
│   ├── style.css                   # 暖黄配色、空位/答案/表格/反面图片/夜间模式
│   └── mermaid.min.js              # 内置 mermaid 11（构建期渲染 mermaid 用；不打包进 apkg）
├── .state/
│   ├── snapshot.json               # 已确认快照（生成后直接提交）；章节节点含 mermaid_caches 记账（v4.10）
│   └── mermaid_cache/              # mermaid SVG 渲染缓存（v4.10：纳入 git 随仓库多机同步；文件名 {包名前缀}_{键}.svg；按章清理孤儿）
│   （snapshot.pending.json 与 snapshot.bak.json 已取消：不写 pending、不做 confirm 前备份）
├── output/
│   ├── 06_项目管理概论.apkg        # 空 scope 的源（高项）落在根目录；一章一包，含本包图片 media
│   ├── <scope>/                    # 新增科目的独立子目录（如 新科目/06_*.apkg）
│   │   ├── 06_章名.apkg
│   │   └── delete_list_06.txt      # 删除清单（仅当有删除项时生成）
│   ├── delete_list_06.txt          # 高项删除清单
│   ├── generated_packages.txt      # 本次新生成的 apkg 清单（供人工核对；v4.8 起 bat 不再据此自动打开）
│   ├── report_all.txt              # 全卡片源汇总（始终在根目录）+ 错误明细
│   └── anki_generate.bat - 快捷方式.lnk  # Windows 快捷方式（非 CLI 产物，指向 scripts\anki_generate.bat）
│   （card_preview.html 与 preview_media/ 已于 2026-12-20 删除）
├── docs/
│   ├── 考点卡片生成/               # 本功能（MD → 考点填空卡）的架构与需求规格
│   │   ├── ARCHITECTURE.md         # 本文档（实现结构说明）
│   │   └── 高项考点卡片-需求规格.md  # 需求规格 v4.7（规则条款、决策记录、验收标准）
│   └── 语音判题/                   # 语音口述判题功能（规划中）
│       ├── 01_语音判题-可行性研究.md  # Anki 插件概念、安装使用机制、本机环境实测
│       └── 语音判题-架构设计.md       # 模块划分、判分管线与接口设计
│   （tests/test_pipeline.py 及 tests/ 已于 2026-12-20 删除，pytest 回归暂不可用）
```

2.1 依赖（`pyproject.toml`，`requires-python >=3.11`）：`markdown-it-py`（MD 渲染）、`genanki`（apkg 打包）、`PyYAML`（配置）、`beautifulsoup4`（HTML 后处理）；开发依赖 `pytest`（声明仍在 `pyproject.toml`，但 `tests/test_pipeline.py` 已于 2026-12-20 删除，回归暂不可用）。全部通过 `uv run` 调用，无需手动激活虚拟环境。

## 3. 分层架构

```mermaid
flowchart TB
    subgraph L0["入口层"]
        A["build.py"] --> B["cli.py"]
    end
    subgraph L1["配置与发现层"]
        C["config.yaml<br/>sources 列表 + 全局配置"] --> D["config.py<br/>Config / _validate / ChapterMeta(+scope) / stable_id"]
        D --> E["discover_sources()<br/>chapter_meta()"]
        F["source.py<br/>make_record / classify"]
    end
    subgraph L2["解析层"]
        G["parser.py<br/>parse_file / _mark_bold / D3"]
    end
    subgraph L3["渲染层"]
        H["renderer.py<br/>render_point / D10 表头行排除 / 图片media改写+正面去图 / content_hash"]
        I["templates/<br/>front.html / back.html / style.css"]
    end
    subgraph L4["状态与差分层"]
        J["snapshot.py<br/>gate_sources / commit"]
        K["builder.py<br/>compute_diff / build_report / build_summary"]
    end
    subgraph L5["打包与产物层"]
        L["builder.write_package<br/>genanki Model / Deck / Note / media_files"]
        M["output/*.apkg（含图片）+ *.txt（报告/清单）"]
        N[".state/*.json"]
    end
    B --> E
    B --> F
    E --> G --> H
    I --> L
    H --> K
    J --> K
    J --> N
    K --> L
    K --> M
    L --> M
```

3.1 依赖方向是单向的：`cli` 编排一切，`builder` 只依赖 `snapshot` / `renderer` / `config` 的数据结构，解析层不认识渲染层，渲染层不认识快照层。唯一横向依赖是 `snapshot.py` 引用 `renderer.RenderedChapter` 类型。

3.2 **核心数据结构**（各层之间传递的载体）：

| 结构 | 定义位置 | 含义 |
|---|---|---|
| `Config` | config.py | 既是全局配置，也是**单个卡片源的视图**；`cfg.sources` 暴露全部源。含 name / scope / enabled / 源目录 / ID / 前缀 / 白名单 |
| `ChapterMeta` | config.py | 由文件名派生的章节元数据：key / 章号 / 章名 / 牌组 / tag / 包名 / deck_id，以及 **subject / scope / namespace / source_key / out_rel / out_subdir / guid_prefix / delete_rel** |
| `Point` / `Slot` / `Chapter` | parser.py | 考点正文、被标记的加粗片段（序号 + 原文 + 行号）、整章考点集合 |
| `RenderedPoint` / `RenderedChapter` | renderer.py | 正反面 HTML、内容 hash、挖空数、D10 表头行排除清单、warnings、`media` 列表（`(media 名, 源图绝对路径)`） |
| `Diff` | builder.py | added / changed / unchanged / deleted / renamed / snapshot_missing |
| 快照 dict | snapshot.py | `{version, chapters:{命名空间::章:{notes:{标题:{hash,...}}, mermaid_caches, subject, scope,...}}, sources:{命名空间::文件名:{指纹}}}`；高项为空 scope，键名与 v4.3 相同（v4.11 起无 `generated_at` / `recorded_at` 纯标识字段） |

## 4. 一次运行的执行流程

`cli.main()` 分三个阶段，**逐卡片源、逐文档独立决策，任一文档报错不影响其他文档**。

4.1 **阶段 0 — 配置、发现与预检**
    - `Config.load(ROOT)` 读 `sources` 列表并做唯一性校验（失败即 exit 1）；`cfg.sources` 为空时回退为「当前 cfg 即唯一源」（测试夹具用）。
    - 逐个源处理：`enabled: false` 或 `source_dir` 不存在 → 只警告跳过并记录到汇总的「卡片源」小节；其余源调用 `discover_sources()` 按自己的 `source_glob` 扫描（`source_files` 非空时作显式覆盖）。
    - `chapter_meta()` 以**文件名**解析章号（支持中文数字与阿拉伯数字，`第06章` / `第六章` 均可），H1 仅作显示标题与兜底；同时按源节点的 `scope` 派生 namespace / source_key / out_rel / out_subdir。
    - `--source` 过滤卡片源（精确名或子串）、`--chapter` 过滤章节（支持 `第六章` / `06` / 章名）。
    - **包名冲突检测**：按 `out_rel`（含 scope 前缀）分组，多个文档解析出同一路径时涉事文档全部标记失败并跳过，其余继续。因为不同源的 `out_rel` 天然不同，**跨源同章号同章名不再冲突**。

4.2 **阶段 1 — 逐文档处理**（`for path, meta in metas`，整体包在 try/except 内）

```mermaid
flowchart TD
    S["开始：一个 MD 文档"] --> G{"内容指纹判定 size+sha256<br/>（--force / --full 绕过）"}
    G -->|"unchanged"| SKIP["跳过：不解析 / 不渲染 / 不写包 / 不写快照"]
    G -->|"new / updated / hash变化 / forced"| P["parse_file()"]
    P -->|"无「二、考点集锦」"| NS["跳过：no_section"]
    P -->|"D3 同章重复标题"| ERR["失败：打印行号+路径，退出码 2"]
    P --> R["render_chapter() → 图片改写/正面去图 + 正反面 HTML + 内容 hash"]
    R --> D["compute_diff() 与已确认快照比对"]
    D --> M{"包模式"}
    M -->|"默认"| FULL["全部考点"]
    M -->|"--incremental"| INC["仅 added + changed"]
    FULL --> W["write_package() → apkg"]
    INC --> W
    W --> PD["收集提交条目：章节渲染结果 + 源文件指纹"]
    W -.-> MED["genanki media_files：只带本次笔记引用的图片"]
    PD --> REP["build_report() / deletion_items()"]
    REP --> AC["confirm()：自动提交本次章节快照"]
    SKIP --> SUM
    NS --> SUM
    ERR --> SUM
    AC --> SUM["汇总 build_summary()"]
```

    - **内容指纹判定**（`source.classify`，v4.10）：比对 `size + sha256`，不依赖 mtime——多机同步后 mtime 必变但内容常未变，此场景按「未变」跳过；内容真变则 size 或 hash 必有一个不同。判定视图 = `snapshot.json.sources`；快照在生成后直接提交，不存在「已生成未提交」的中间态。四种状态：`new` / `unchanged`（跳过）/ `updated`（size 或 hash 变化）/ `forced`。
    - **差分**（`compute_diff`）：以考点标题为键，比较 `content_hash = sha256(首字段 + 正面HTML + 反面HTML + 章节字段)`，得出新增 / 内容变更 / 未变更 / 应删除；对「删除 + 新增」用 `SequenceMatcher(≥0.6)` 给出疑似重命名提示。
    - **异常隔离**：`DuplicateTitleError` 与任意 `Exception` 都在文档级捕获，输出到 stderr 与汇总报告；失败文档不写 apkg、不写 pending、不改已确认快照，退出码 2。其他文档照常完成。

4.3 **阶段 2 — 汇总落盘**：只要不是「全部文档失败」，就按各文档的 `out_subdir` 在有删除项时写 `delete_list_<章号>.txt`，并在 `output/` 根目录写汇总全部卡片源的 `report_all.txt` 与**本次新生成包清单 `generated_packages.txt`**（`write_package_list()`，只含真正写出的 apkg 相对路径并按路径升序；无新包时写 `count=0` 空清单）。**逐文档条目按（卡片源配置顺序、章号）升序排列，删除项按标题升序**。**汇总前把本次处理的章节直接提交**（`commit()` 写入 `snapshot.json`；`--dry-run` 不提交）。全部失败时不创建任何 `output/` 产物。

4.4 **退出码**：`0` 正常（含跳过、含部分卡片源被跳过）、`1` 环境/前置错误（配置唯一性校验失败、显式白名单文件不存在、无匹配文档、`--source` 未命中）、`2` 至少一个文档处理失败。主流程中 `snapshot.json` 版本不匹配只降级为警告并按「快照缺失」生成全量包，不会终止运行。单个卡片源目录不存在**不算错误**（用户可预先配置尚未创建的科目）。

## 5. 功能模块清单

| 编号 | 功能 | 实现位置 | 说明 |
|---|---|---|---|
| F1 | 多章节自动发现 | config.py `discover_sources` | `source_glob` 扫描；`source_files` 可显式覆盖 |
| F2 | 章节元数据与稳定 ID | config.py `chapter_meta` / `stable_id` | 文件名优先；章号 → 牌组 / tag / 包名 / deck_id |
| F3 | 内容指纹判定（v4.10） | source.py `classify` | size 主判 + sha256，不依赖 mtime（多机同步友好）；`mtime_guard` 整体关、`content_hash_guard` 关 sha256（退化为只比 size） |
| F4 | 考点边界与切分 | parser.py `parse_file` | 仅解析「二、考点集锦」到下一个 `##`；整行 `**考点 标题**` 切分 |
| F5 | 加粗片段标记与脏数据检查 | parser.py `_mark_bold` | 替换为 `<span class="slot" data-n>`；括号残缺、跨行加粗、空加粗等输出 warnings，不静默修正 |
| F6 | D3 同章标题唯一 | parser.py `DuplicateTitleError` | 重复即终止该文档，报告标题、行号、章节、源文件路径 |
| F7 | MD → HTML 渲染 | renderer.py | `markdown-it-py`（html + table）+ BeautifulSoup；表格包 `.ag-table` 支持横向滚动 |
| F8 | D10 表格首行排除 | renderer.py `render_point` | 只把**表格第一行**（`find_all("tr")[0]`）内 `<th>` / `<td>` 的 slot 标记 `data-skip`；数据行**含第一列在内**全部挖空；`first_row_whitelist` 可按「章节+考点+单元格」放行表头 |
| F9 | 正反面生成（D1/D7） | renderer.py | 一考点一卡；正面 `<span class="blank"></span>`（固定 6em，无编号）、反面 `<span class="ans">` 只放答案原文（无编号）；skip 片段两面都保留原文加粗 |
| F10 | 黄色卡片模板 | templates/ | 正反面均有 `.ag-head` 标题胶囊（v4.3 恢复背面；2026-12-24 起章节 span 被注释、不再显示，见 6.1）；背面内容区**只显答案**，不含 `{{FrontSide}}`、不重复题干；暖黄 + `.nightMode` |
| F11 | 快照直接提交 | snapshot.py | `commit()` 逐章合并后直接写入 `snapshot.json`（无 pending / bak）；v1 快照读入时内存迁移到 v2 |
| F12 | 四类差分与删除清单 | builder.py | 报告含 Anki 搜索式 `tag:… "考点标题:…"`；删除清单为**候选**，需人工核对 |
| F13 | 单章报告与运行汇总 | builder.py `build_report` / `build_summary` | 逐文档状态、表头行排除清单、解析 warnings、删除汇总、错误明细、操作顺序 |
| F14 | apkg 打包 | builder.py `write_package` | genanki 固定 `model_id`、四字段、稳定 guid、分章牌组与标签 |
| F15 | 错误隔离与部分成功 | cli.py | 包名冲突、D3、任意异常只影响本文档；全部失败不落产物 |
| F16 | 自动化验收（已移除） | tests/test_pipeline.py | 原 52 个用例，覆盖解析/渲染/快照/差分/打包/CLI 端到端等；测试文件已于 2026-12-20 删除，pytest 回归暂不可用 |
| F17 | 图片正反面分离（D8） | renderer.py `_resolve_image` / `_rewrite_images` / `_remove_front_images` | MD 图片解析为本地路径；`<img src>` 改写为带 8 位内容 hash 的 basename；正面彻底移除 `<img>` 并清理纯图片段落，反面保留；数字 alt 清空；外链/缺失文件输出 warning |
| F18 | apkg media 打包 | builder.py `write_package` | 收集本次写入笔记引用到的图片，复制成与 `<img src>` 同名的临时文件传入 `genanki.Package(deck, media_files)`；apkg 只带本包笔记引用的图 |
| F19 | 图片自适应样式 | templates/style.css | `.ag-back img` 宽度自适应、暖黄边框、`.nightMode` 边框色 |
| F20 | 多卡片源配置与校验（v4.4） | config.py `Config.load` / `_build_source` / `_validate` | `sources` List；省略字段按 `name` 派生；8 类标识唯一性 fail-fast；兼容旧版扁平配置 |
| F21 | 科目命名空间隔离（v4.4） | config.py `ChapterMeta` + renderer / builder / snapshot / cli | `scope` 统一作用于 guid、第一字段、快照键、输出子目录；高项空 scope 完全向后兼容 |
| F22 | 逐源编排与 `--source`（v4.4） | cli.py / builder.py `build_summary` | 禁用/缺失目录只警告跳过；`--source` 过滤；汇总列出各卡片源状态；单章报告与删除清单按 scope 分目录 |
| F23 | 生成包清单（v4.6 / D11，v4.8 改写） | cli.py `write_package_list` | 写本次生成的 apkg 相对路径供人工核对；**v4.8 起 bat 不再读取清单自动打开 apkg**，仅保留生成逻辑 |
| F24 | 快照提交 | cli.py `commit_entries` | 落盘后把本次处理章节直接提交进 `snapshot.json` |
| F25 | mermaid 图渲染（v4.9，v4.10 缓存重构） | mermaid.py `process_mermaid` + renderer.py 挂接 | 构建期用 headless Edge/Chrome + 内置 `templates/mermaid.min.js` 把 ```mermaid 代码块渲染成 **SVG**（id 去时间戳、`<br>`→`<br/>`、width 百分比→固定像素）；按「mermaid.min.js 指纹 + 源码哈希」缓存到 `.state/mermaid_cache/{包名前缀}_{键}.svg`（纳入 git 多机同步；同图不同章各存一份、同章重复共享）；替换为 `![mermaid](绝对路径)` 走现有图片管线（正面去图 D8、media 打包、content_hash 含 SVG 指纹）；失败保留代码块并 warning；**无 Node 依赖** |
| F26 | mermaid 缓存记账与按章清理（v4.10） | snapshot.py `mermaid_caches` + cli.py `cleanup_mermaid_cache` | 快照章节节点新增 `mermaid_caches`（与 notes 同级）记账本章引用的缓存文件名；自动确认后**仅对本次更新的章节**按包名前缀比对磁盘、删除孤儿；未更新/出错/他章文件一律不碰；`--dry-run` 跳过；清理数量入汇总报告 |

## 6. 数据模型与 Anki 映射

6.1 **四字段笔记类型** `高项·考点填空卡`（`model_id = 1607392319`，模板「卡片 1」）：

| 字段 | 内容 | 备注 |
|---|---|---|
| `考点标题`（第一字段） | `第六章::项目基本定义` | 显示主键为纯标题，内部加章节前缀避免跨章重名；Anki 按首字段判重 |
| `正面内容` | 挖空后的 HTML | 加粗片段 → `.blank`；**仅表格第一行（表头行）** → 保留加粗原文；数据行首列同样挖空；**不含任何 `<img>`** |
| `反面内容` | 填充后的全文 HTML | 答案 → `.ans` 高亮；被排除片段不高亮；**图片以 basename 形式的 `<img>` 保留** |
| `考点所属章节` | H1 标题（如 `第六章 项目管理概论`） | 字段仍保留并参与 `content_hash`；2026-12-24 起正反面模板 `.ag-head` 中的章节 span 已注释、不再显示（用户自行修改，见 11.7） |

6.2 **主键三件套**：
    - 逻辑主键：`考点标题`（用户视角）。
    - 稳定 guid：`genanki.guid_for(*meta.guid_prefix, 考点标题)` — 高项 `guid_prefix=(章节,)`，新增科目 `=(scope, 章节)`；Anki 导入时据此更新已有笔记、**保留复习进度**。
    - 内容指纹：`sha256(first_field, front_html, back_html, chapter_field)` — 只用于判定「内容是否变更」，不参与 guid。

6.3 **隔离（两层）**：
    - 章节内：牌组 `<deck_prefix>::第X章`（`deck_id = stable_id(id_salt, "deck", 章节)`），标签 `<tag_prefix>/第NN章` + 小节标签 `…/6.2`；分包、分牌组、分标签，跨章节同名考点天然不冲突。
    - 科目间：每个源有独立 `note_type` / `model_id` / `id_salt` / `deck_prefix` / `tag_prefix` / `scope`；`scope` 再隔离 guid、第一字段、快照键与输出目录。因此两个科目即使同章号、同章名、同考点标题也不会串卡。

6.4 **genanki 已验证**：字段中的 HTML 不会被转义（`flds` 原样保留 `<span>` / `<table>` / `<img>`），因此模板、表格与图片可安全写入字段。

6.5 **图片链路（v4.2，D8）**：`![600](assets/note_image/x.png)` → markdown-it-py 渲染 `<img src="assets/…/x.png" alt="600">` → `_rewrite_images()` 解析本地路径、清空数字 alt、改写 src 为 `x_<sha256前8位>.png` 并记录 `(名字, 绝对路径)` → 正面 `_remove_front_images()` 彻底删除 → 反面保留 → `content_hash` 因 src 含图片指纹而覆盖图片内容 → `write_package()` 把图片复制到临时目录并传给 `media_files` → apkg 的 `media` 清单（数字条目 → 文件名）→ 导入时 Anki 放入 `collection.media`。Anki 规定字段内 `<img src>` 只能是 basename，因此**绝不能保留 `assets/note_image/` 子路径**。

## 7. 快照状态机

```mermaid
stateDiagram-v2
    state "空快照（首次运行）" as S0
    state "snapshot.json 已提交" as S1
    state "全量包（默认）" as F0
    [*] --> S0
    S0 --> S1 : 生成 apkg（直接提交 notes + 源文件指纹）
    S1 --> S1 : MD 更新后再次生成（基于快照差分，提交覆盖该章条目）
    S1 --> S1 : MD 未更新，直接跳过
    S1 --> F0 : 快照丢失 / 换设备
```

7.1 `gate_sources()` 以已确认快照的 `sources` 作为内容指纹判定依据；`commit()` 把本次处理章节的 notes、`mermaid_caches` 与源文件指纹记录直接合并进 `snapshot.json` 并一次性落盘。

7.2 快照只表示「上次已确认导入的状态」，**不是 Anki 的真实状态**。手工删卡、换电脑、重装、跳过某次导入都会造成漂移，所以删除清单只作候选，必须人工核对。

7.3 当前项目状态：`.state/` 下只有 `snapshot.json`（已确认快照）；`snapshot.pending.json` 与 `snapshot.bak.json` 已取消。**导入由用户在 Anki 手动分批进行；快照在生成落盘后直接提交**（删除清单文件先于提交落盘，仍可供核对删旧卡）。多源时以 `新科目::第六章` 之类键并列写入同一份快照。

## 8. 命令行与日常操作

8.1 **CLI 参数**（`uv run python build.py [选项]`）

| 参数 | 作用 |
|---|---|
| `--chapter` | 只处理指定章节，可用 `第六章` / `06` / 章名；默认处理全部 |
| `--source` | **v4.4**：只处理指定卡片源（`sources` 节点的 name，支持子串） |
| `--all` | 处理全部章节（本就是默认行为，显式写出便于阅读） |
| `--dry-run` | 只出报告，不写 apkg、不提交快照、不清理 mermaid 缓存；**同样遵守内容指纹判定** |
| `--full` | 忽略内容指纹判定，强制重算所有章节（包默认即全量）；用于只改模板/CSS、首次导入、换设备、快照丢失 |
| `--incremental` | 增量包，只含 `added + changed`（默认全量） |
| `--force` | 忽略内容指纹判定强制重算；**改了模板/渲染代码但 MD 没变时必须加** |
| `--out` | 覆盖输出目录 |

8.2 **常用命令**

```bash
uv sync                                   # 首次/换机：建虚拟环境、装依赖
uv run python build.py --dry-run          # 试运行，看报告（pytest 回归暂不可用：tests/ 已删）
uv run python build.py --dry-run --source 新科目   # 只检查新科目这个卡片源
uv run python build.py                    # 日常：跳过未更新章节，为更新章节出全量包并直接提交快照
uv run python build.py --incremental      # 只含新增 + 内容变更的增量包
uv run python build.py --force            # 渲染逻辑/代码变更后强制重算（MD mtime 未变）
uv run python build.py --full            # 只改 templates/*.html 或 style.css 后强制重算出包
uv run python build.py --full --chapter 第六章   # 首次导入 / 重建某章
```

8.3 **人工 SOP**：`双击 scripts\anki_generate.bat（生成 apkg + 直接提交快照 + 打开报告，此时不弹 Anki）` → `到 output/ 目录手动逐个导入 apkg（分批，避免多章同时导入报错），在 Anki 导入对话框点「导入」并保持默认选项` → `按 report_all.txt / delete_list_NN.txt 的搜索式核对并删除旧卡` → `同步 AnkiWeb`。

> v4.8 关键变化：bat 不再自动打开 apkg，也不再弹交互确认。多章同时更新时，**由用户控制逐个导入的节奏**，从根本上规避 Anki 同时收到多个导入请求而报错的问题。

8.4 **Windows 一键入口 `scripts\anki_generate.bat`**（日常推荐；脚本位置与执行步骤见 `README-anki-generate.md` 第 4 节）：双击等价于在项目根目录执行 `uv run python build.py`，随后**只打开 `output\report_all.txt`**，不打开 apkg、不弹任何交互确认，最后 **2 秒后自动关闭窗口**（`ping -n 3 127.0.0.1` 纯延时，不依赖标准输入；结束时按启动方式选 `EXIT` 或 `EXIT /B` 关闭窗口；`ANKI_AUTO=1` 立即退出）。用户动作：到 `output/` 手动逐个导入本次生成的 apkg + 按删除清单删旧卡（快照已在生成后直接提交，无需任何手动确认步骤）。
    - **v4.8 移除的步骤**（原 F23/F24）：① 遍历 `generated_packages.txt` 用 `start ""` 一次性打开本批次全部 apkg（导致多章更新时 Anki 同时收到多个导入请求而报错）；② `set /p` 交互式询问是否 `--confirm`。二者均已删除，流程到 genanki 打包 + 打开报告即结束。
    - 用法：`scripts\anki_generate.bat`（日常）、`scripts\anki_generate.bat --dry-run`（试运行）、`scripts\anki_generate.bat --full`（只改模板/CSS 后强制出包）、`scripts\anki_generate.bat --chapter 第六章`（单章）、`scripts\anki_generate.bat --source 新科目`（单科目）；参数原样透传给 `build.py`。
    - v4.4：删除清单改为 `dir /s /b` 递归搜索，能同时列出高项（根目录）与新增科目（`output\<scope>\` 子目录）的清单；文案与错误提示改为多卡片源措辞。
    - 脚本先 `cd /d "%~dp0"`，从任意位置双击都能定位项目；`chcp 65001` + UTF-8 无 BOM + CRLF 保证中文提示不乱码；`where uv` 做前置检查。
    - 脚本运行前仍会 `del` 掉上次的 `generated_packages.txt`（该文件由 `cli` 继续写出、供人工核对本次产物，但 bat 不再读取它来打开 apkg）。
    - 开关：`ANKI_AUTO=1` 跳过打开报告并立即退出（计划任务）。原 `ANKI_NO_OPEN` / `ANKI_NO_CONFIRM` 开关因对应步骤删除而移除。
    - 退出码透传给调用方：`0` 正常、`2` 有文档失败（报告含错误明细，仍会打开）、其他为环境错误（会提示打开的可能是上一次的报告）。存在 `delete_list_*.txt` 时，控制台额外列出文件名提醒人工删除。
    - 边界：脚本只负责生成与展示报告，**不会自动打开/导入 Anki**；快照在生成落盘后直接提交。

## 9. 输出产物

| 产物 | 生成条件 | 内容 |
|---|---|---|
| `output/NN_章名.apkg` / `output/<scope>/NN_章名.apkg` | 章节有更新（默认全量含全部考点；`--incremental` 时含有新增或内容变更） | 一章一包，含该章笔记、笔记类型、模板，以及本包笔记引用到的图片 media；空 scope 的源（高项）在根目录，其余在子目录 |
| `delete_list_NN.txt` | 该章存在删除项 | 随包落在同一目录；含删除清单（附 Anki 搜索式），供导入后核对删旧卡 |
| `output/report_all.txt` | 同上 | **全部卡片源**的汇总：卡片源状态小节、逐文档状态、删除清单汇总、错误明细 |
| `output/generated_packages.txt` | 同上 | 本次新生成的 apkg 相对路径（含 scope 子目录），带 `# generated_at` / `# count` / `# snapshot_updated` 注释；**v4.8 起仅供人工核对，bat 不再读取它打开 apkg 或询问确认** |
| ~~`output/card_preview.html`~~ | 已于 2026-12-20 删除 | 原为手工生成的正反面预览页，非 CLI 产物 |
| ~~`output/preview_media/`~~ | 已于 2026-12-20 删除 | 原为预览页图片副本，不参与打包 |

> 注意：**跳过的章节不会删除 `output/` 里的旧 apkg**，`report_all.txt` 会提示「请勿重复导入旧包」；若上次删除清单仍存在也会提示先核对并删除旧卡。

## 10. 配置项说明（`config.yaml`，v4.4 多卡片源 / v4.5 表头行白名单）

**顶层全局配置**（所有卡片源共用）：

| 配置 | 当前值 | 说明 |
|---|---|---|
| `output_dir` / `state_dir` | `output` / `.state` | 相对项目根目录 |
| `mtime_guard` | `true` | 关闭后每次都重新分析全部候选文档（名字沿用，实际管整道内容指纹闸门） |
| `content_hash_guard` | `true` | 关闭后退化为只比 size 的快速判定（可能漏掉同尺寸改内容的极端情况） |
| `sources` | List（当前 2 个节点） | **卡片源列表**，一个节点 = 一个科目；不得为空 |

**`sources[]` 节点字段**（⚠️ 标记的一经导入 Anki 不得修改）：

| 字段 | 必填 | 省略时 | 高项节点值 | 说明 |
|---|---|---|---|---|
| `name` | ✅ | — | `高项` | 卡片源标识；参与命名空间与默认派生，不可含路径非法字符 |
| `source_dir` | ✅ | — | `D:/Notes/Dev_Note/Other_Notes/高项` | 该源的 MD 根目录；不存在时只警告跳过 |
| `source_glob` | — | `01.考点 - 第*章*.md` | `01.客观题考点 - 第*章*.md` | 自动发现规则 |
| `source_files` | — | `[]` | `[]` | 非空时作为显式白名单覆盖 glob |
| `enabled` | — | `true` | `true` | `false` 时该源完全跳过且不报错 |
| `scope` | — | 取 `name` | `""` ⚠️ | 命名空间；空表示兼容旧版（guid / 快照键 / 输出均不加前缀） |
| `note_type` | — | `{name}·考点填空卡` | `高项·考点填空卡` ⚠️ | Anki 笔记类型名 |
| `model_id` | — | `stable_id("model", name)` | `1607392319` ⚠️ | 一经使用不得修改 |
| `id_salt` | — | `anki_generate::{name}` | `anki_generate_v1` ⚠️ | 决定 deck_id，一经使用不得修改 |
| `deck_prefix` / `tag_prefix` | — | `{name}::客观题` / `{name}/客观题` | `高项::客观题` / `高项/客观题` | 牌组与标签前缀 |
| `first_row_whitelist` | — | `[]` | `[]` | D10 表头行白名单，命中则该表头单元格仍挖空，形如 `{chapter, point, cell}`；旧键 `first_column_whitelist` 作为兼容别名仍可读取并给出更名提示 |

10.1 `Config.load()` 校验所有节点（含 disabled）的 `name` / `source_dir` / `note_type` / `model_id` / `id_salt` / `deck_prefix` / `tag_prefix` / `scope` 唯一，重复即抛 `ConfigError`。这是「复制节点新增科目」时最重要的防呆措施。
10.2 返回值 `cfg` 本身等于 `sources[0]` 的视图（保留旧代码把字段挂在 cfg 上的写法），`cfg.sources` 是全部源的列表；`cfg.sources` 为空时 CLI 回退为「当前 cfg 即唯一源」。旧版扁平配置（无 `sources`）会自动折叠成一个名为「高项」、`scope=""` 的节点。
10.3 配置里预置了第二个 `新科目` 节点（文件名规则 `01.考点 - 第*章*.md`，`enabled: false`，目录尚未创建），是需要新增科目时可直接复制/启用的模板；其 ID 字段全部省略，按 `name` 自动派生，与高项不冲突。

## 11. 测试与当前验收数据

11.1 **pytest 回归暂不可用**：`tests/test_pipeline.py` 已于 2026-12-20 删除（仓库当时尚无 commit，不可从 git 恢复）。该文件原有 52 个用例，覆盖解析/渲染黄金样例、D3 fail-fast、D7 去编号、D8 图片分离与 media 打包、稳定 ID、快照两阶段、增量包端到端、mtime 四态、包名冲突、单文档报错隔离、pending 多章合并、删除清单落盘、v4.4 多源、D10 表头行、v4.6 包清单与 v4.7 pending 标志；基准值集中在 `GOLDEN_*` 常量。如需恢复回归能力，须从外部重新获取该测试文件。注：删除前最后一次运行为 47 passed / 5 failed，5 个失败均为源 MD 内容变化导致黄金值过时（实测 674 slots / 7 图片 vs 固定 650 / 6），与代码无关。

11.2 第六章《项目管理概论》实测（2026-11-09 版 MD，用户仍在持续编辑）：**38 个考点 / 650 处加粗 / D10 表头行排除 0 处 / 实际挖空 650 处 / 6 张图片 / 0 条解析 warning**。同期源目录新增第七章《项目立项管理》：19 个考点 / 156 处加粗 / 156 处挖空 / 2 条解析 warning。本版 MD 的表头行均为纯文本（无加粗），因此排除清单为空；D4 时代被排除的 28 处数据行首列加粗现已全部参与挖空，涉及「运营与项目管理对比」「组织过程资产与事业环境因素」「组织结构类型」「领导力与管理」「十五至尊图49过程」等考点。源 MD 仍在编辑期，此组数字随 MD 变化，以测试常量为准。

11.3 端到端验证过：删 1 / 改 1 / 增 1 后，增量包内只含 2 条笔记；真实源目录连跑两次验证「第 1 次生成、第 2 次跳过」。

11.4 已核实 genanki 不转义字段 HTML；包内 `afmt` 不含 `{{FrontSide}}`，650 个空位均无编号。

11.5 **图片实测（历史记录）**：当时 `output/06_项目管理概论.apkg` 约 1.49 MB，含 36 条笔记与 6 个 media 条目；正面 `<img>` 数为 0，反面 6 个 `<img src>` 全为 basename，字段引用集合与 `media` 清单值集合完全相等；逐条比对包内图片字节与 `assets/note_image/` 源图全部一致。`card_preview.html` 已于 2026-12-20 删除，此项预览验证不再保留。

11.6 **v4.5 重建后的模板与表格状态（2026-11-08 11:16，历史记录）**：`templates/back.html` 的 `.ag-head`（`{{考点标题}}` + `{{考点所属章节}}`）已随 `--force` 重建进入 apkg 的 `afmt`。实测包内 `afmt` 含 `ag-head`、不含 `{{FrontSide}}`，36 条笔记，当时为 530 个 `.blank`、530 个 `.ans`，正面 `<img>` 为 0，guid 与 v4.3 一致。**此前 v4.3 的「磁盘模板已改、包内仍是旧模板」不一致状态已消除。**（`card_preview.html` 已于 2026-12-20 删除；此后 MD 又多次更新，v4.7 实测为 38 个考点 / 631 个空位 / 631 个答案，见 11.2。）
11.7 **模板章节 span 注释（2026-12-24，用户自行修改模板）**：`templates/front.html` 与 `back.html` 第 4 行的 `<span class="ag-chapter">{{考点所属章节}}</span>` 已改为 HTML 注释，正反面均**不再显示章节名**；`.ag-head` 与 `{{考点标题}}` 胶囊保留，`style.css` 的 `.ag-chapter` 规则保留未删。字段结构与 `content_hash` 不变（属 12.3 模板类改动），须 `--force` / `--full` 出包并重新导入后才作用到 Anki。
11.8 **mermaid 图渲染实测（2026-12-24，v4.9 / F25）**：第 08 章「实施整体变更控制过程的理解」考点的 ```mermaid flowchart 在构建期经 headless Edge + 内置 `templates/mermaid.min.js` 渲染为 SVG（viewBox 1997×606；规范化：id 去时间戳为 `mermaid-diagram`、`<br>`→`<br/>`、width 百分比→固定像素）。**两次渲染逐字一致**（hash `34b5b53c…`），通过严格 XML 校验（可被 `<img>` 加载）。`--force --chapter 08` 出包后 apkg media 含 `4ca7b3b61917a7ca_34b5b53c.svg`；该考点笔记**正面 `<img>` 0 张、反面 2 张**（截图 PNG + mermaid SVG），无 ```mermaid 代码块残留。**无 Node 依赖**；`mermaid.min.js`（3.57MB，mermaid 11）内置于 `templates/` 并纳入 git；渲染缓存 `.cache/` 已加入 `.gitignore`。失败回退：缺浏览器 / 缺 mermaid.min.js / 渲染无 SVG 时保留代码块并输出 warning，卡片仍生成。（v4.10 起缓存目录与命名已重构，见 11.9。）

11.9 **v4.10 缓存重构与内容指纹判定（2026-12-24）**：mermaid 缓存迁至 `.state/mermaid_cache/`（纳入 git，多机同步命中即免渲染），文件名 `{包名前缀}_{键}.svg`（前缀 = out_rel 去扩展名、"/" 换 "_"；多源自动含科目前缀防碰撞）；快照章节节点新增 `mermaid_caches` 记账（与 notes 同级，随两阶段提交流转）；自动确认后仅对本次更新章节按前缀比对磁盘清理孤儿（`cleanup_mermaid_cache`），未更新/出错/他章不碰，`--dry-run` 跳过。闸门 1 改为 `size + sha256`（不依赖 mtime）：多机同步后 mtime 必变但内容未变的场景按「未变」跳过；`same_mtime_content_changed` 状态随之移除。旧 `.cache/` 目录升级后无用，可手动删除。

## 12. 已知限制与维护注意事项

12.1 **删除 / 改名考点会丢复习进度**：新卡回到「新卡」状态；标题改名无法自动识别为同一张卡，只给「疑似重命名」提示（基于字符串相似度）。若在意，需人工在 Anki 里改标题或引入稳定 ID 字段。

12.2 **快照会漂移**：脚本不读 Anki 状态，删除清单只是候选。手工删卡、换设备、跳过导入都会让推算失真；报告已附搜索式，务必人工核对。

12.3 **改动后如何出包，分两类**：
    - **渲染逻辑**（`renderer.py` / `parser.py` / 白名单 / 图片内容）会改变字段 HTML 与 `content_hash` → 用 `--force` 绕过内容指纹判定，默认全量包即含全部考点。
    - **模板 / 样式**（`templates/*.html` / `style.css`）只改 model 的 `qfmt` / `afmt` / `css`，**字段 HTML 与 hash 不变** → MD 的 size/sha256 未变时章节会被内容指纹判定跳过，须用 `--force` 或 `--full` 强制重算；包默认即全量，重算后直接出全量包。
    另外，代码改动不会改变 MD 的 size/sha256，直接跑 `build.py` 一律会被判「未更新」而跳过；任何改动都需**重新导入新包**才作用到 Anki 已有卡片。模板 HTML/CSS 变化不属于字段结构变更，不需重建笔记类型。

12.4 **不要改结构**：`model_id`、`id_salt`、字段名/数量/顺序一旦改动，Anki 会新建重名笔记类型并切断更新链；确需改结构，须走一次 `--full` 并接受重建代价。样式（CSS/HTML 内容）可改。

12.5 **Anki 端手改过卡片时**：若本地笔记修改时间晚于包内笔记，Anki 可能静默跳过更新；导入对话框请保持默认选项。

12.6 **D10 表头行规则（v4.5，取代 D4）**：只排除表格第一行。若某张表的「第一行」实质是需要记忆的内容而非列标题，在 `config.yaml` 的 `first_row_whitelist` 加一条即可放行，无需改代码。反之，数据行第一列的内容一律挖空，不再有「结构标签型加粗」的特例；原 D4 把「临时性」「责权不均衡」误排的问题随之消失。

12.7 **解析边界固定**：只认 `## 二、考点集锦` 与整行 `**考点 标题**`；MD 结构若改成别的标题格式，需同步修改 `parser.py` 的三个正则。

12.8 **不自动清理旧包**：跳过章节的旧 apkg 与旧删除清单会留在 `output/`，是否清理由人工判断。

12.9 **预览页已删除（v4.8）**：`card_preview.html` 与 `output/preview_media/` 已于 2026-12-20 删除，本节原「预览页不是 CLI 产物、需手动刷新」的注意事项随之失效。如需正反面可视化核对，改为导入 Anki 后直接查看笔记。

12.10 **图片相关限制（v4.2）**：media 名含内容 hash，图片内容一变文件名就变，Anki 不会覆盖同名旧媒体、会正确显示新图，但旧文件会留在 `collection.media`，需定期用 Tools > Check Media 清理；含图 apkg 体积明显增大；宽幅示意图在手机端会缩小且 Anki 无内置点击放大；正面不含图，因此「如下图所示」类句子在正面失去指代对象（D8 已确认的取舍）。外链与 `data:` 图片不打包，缺失的本地图片只输出 warning 并保留原引用（导入后可能破图）。

12.11 **换图会触发更新**：图片内容指纹进入 `反面内容` 的 `<img src>`，因此 `content_hash` 随图片变化；即使 MD 的考点标题与文字都没改，只要图片换了，该考点就会被判为「内容变更」。

12.12 **模板文件不是运行时配置**：Anki 读取的是 apkg 内 model 的 `qfmt` / `afmt` / `css`。改 `templates/` 只影响**下一次打包**，已生成的 apkg 与已导入的笔记类型都不会自动变化；这一点与「MD 是唯一数据源」不同，容易造成「文件改了却看不到效果」的错觉。v4.5 的 `--force` 重建已把新模板写入 apkg，见 11.6。

12.13 **mermaid 缓存的清理边界（v4.10）**：按章清理只覆盖「本次更新的章节」前缀下的孤儿；以下残留需人工处理——① 源文件被删除的章节，其快照条目与缓存文件会一直保留（用户手动清理）；② 历史崩溃残留（无章节记账）不被自动清理；③ 旧 `.cache/` 目录（升级前产物）可整目录手删。缓存可再生，误删最多导致下次重渲染一次，不影响正确性。

12.13 **多卡片源的三个注意点（v4.4）**：
    - **所有源共用 `templates/`**：新增科目完全复用同一套卡片模板与 CSS。若日后某个科目需要不同样式，需把模板路径改为节点级配置，否则会互相影响。
    - **`scope` 与 `model_id` / `id_salt` 是稳定性字段**：新增源一旦生成过包并导入 Anki，就不要再改；尤其不要给高项填上 `scope`，那会改变全部 guid 与快照键，等价于全量重建。
    - **禁用 / 缺失目录只是「跳过」**：`report_all.txt` 的「卡片源」小节会写明原因，但退出码仍是 0。若某科目本应处理却没出现在报告里，先看这一节而不是逐文档清单。

12.14 **配置节点复制防呆**：`Config._validate()` 对 8 类标识做唯一性检查。复制高项节点新增科目时，最易漏改的是 `model_id` / `id_salt` / `scope`；直接删掉这三行（让程序按 `name` 派生）最省事。旧版扁平配置仍可加载，但新配置统一用 `sources` 列表。

12.15 **D10 会触发一次全章内容变更**：表格首列加粗从 `<strong>` 变为 `.blank` / `.ans`，字段 HTML 与 `content_hash` 改变，含表格的考点会被判为「内容变更」。MD 的 mtime 不变，因此必须用 `--force`（或 `--full`）重算并重新导入；guid 仍由「命名空间 + 章节 + 标题」派生，导入后按稳定 guid 原地更新字段，**复习进度保留**。白名单键名从 `first_column_whitelist` 改为 `first_row_whitelist`，旧键仍可读取但会输出更名提示。

12.16 **导入完全交给用户（v4.8）**：bat 不再「打开」也不「导入」apkg，流程到 genanki 打包即结束。用户到 `output/` 手动逐个导入，Anki 23.10+ 的导入选项（无条件更新 / 永不更新 / 合并、是否导入学习进度）由人在对话框里确认。这从根本上规避了 v4.6 方案 C「一次生成多个 apkg 时 Anki 逐个弹对话框、批量导入报错」的问题——导入节奏由用户控制。全程不安装插件、不读写 Anki 数据库、不使用 GUI 自动化。

12.17 **快照确认时机与 cmd 中文坑**：
    - **快照在生成落盘后直接提交**：`commit()` 把本次处理章节合并进 `snapshot.json` 一次性落盘。删除清单文件先于提交落盘，仍可供核对删旧卡；但快照前移后**再次生成不会重复报同一批删除项**，旧卡务必当次删除。
    - **状态更新（2026-11-08 18:40）**：用户已执行 `--confirm`，`.state/snapshot.json` 已生成（含新标题、不含旧标题），基线建立完成；此后改名/删除会正常进入删除清单。但本次改名产生的旧卡「各生命周期的特点」在本地已无记录，仍需在 Anki 手动删除一次。
    - **cmd 编码坑**：`chcp 65001` 下 cmd 连续解析多行中文 `echo` 会字节错位，把半行中文当命令执行。规避方式：长中文说明放入 `docs/confirm_notice.txt` 由 `type` 输出（v4.8 起 bat 已不再 `type` 该文件，仅保留作历史）；其余连续中文 `echo` 之间插入 ASCII 分隔行 `echo.`。bat 保持 UTF-8 无 BOM + CRLF。
    - **窗口卡在提示行的修复（2026-11-09）**：中文 `rem` 注释行同样会被拆成命令执行（表现为 `'读取' is not recognized`），故 bat 内**所有注释改为 ASCII 英文**，仅 `echo` 输出保留中文；`timeout` 依赖可用的标准输入，在快速编辑选中或输入句柄被占用的控制台会无限等待，已改用 `ping -n 3 127.0.0.1` 纯延时；`exit /b` 只退出脚本、不关闭宿主窗口，故独立窗口（启动命令串含 `/C` 开关）用 `exit %RC%`，在用户已有的终端内运行时用 `exit /b %RC%`。所有结束路径（正常、错误、自动模式）统一走 `:finish`。

