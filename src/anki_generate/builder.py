"""差分、报告、汇总、apkg 生成。"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import genanki

from . import snapshot as snap
from .config import Config
from .renderer import RenderedChapter, RenderedPoint

FIELDS = ["考点标题", "正面内容", "反面内容", "考点所属章节"]

STATUS_LABEL = {
    "generated": "已生成",
    "no_change": "已分析（无需生成包）",
    "skipped": "跳过（未更新）",
    "no_section": "跳过（无考点集锦）",
    "error": "失败",
}


@dataclass
class Diff:
    added: list[RenderedPoint]
    changed: list[RenderedPoint]
    unchanged: list[RenderedPoint]
    deleted: list[str]
    renamed: list[tuple[str, str]]
    snapshot_missing: bool

    @property
    def needs_confirm(self) -> bool:
        return bool(self.added or self.changed or self.deleted)


def compute_diff(chapter: RenderedChapter, base: dict) -> Diff:
    # 用「科目命名空间::章节」作键：高项为空 scope 时退化为原来的「第六章」，
    # 新增科目则天然与高项隔离，不会互相误判为「内容变更 / 应删除」。
    key = chapter.chapter.meta.namespace
    missing = not snap.has_chapter(base, key)
    prev = snap.notes_of(base, key)
    cur = {rp.title: rp for rp in chapter.points}
    added = [rp for title, rp in cur.items() if title not in prev]
    changed = [
        rp for title, rp in cur.items()
        if title in prev and prev[title].get("hash") != rp.content_hash
    ]
    unchanged = [
        rp for title, rp in cur.items()
        if title in prev and prev[title].get("hash") == rp.content_hash
    ]
    deleted = [title for title in prev if title not in cur]
    renamed: list[tuple[str, str]] = []
    for old in deleted:
        for new in added:
            if SequenceMatcher(None, old, new.title).ratio() >= 0.6:
                renamed.append((old, new.title))
    return Diff(added, changed, unchanged, deleted, renamed, missing)


def _titles(items: list[RenderedPoint]) -> str:
    return "、".join(rp.title for rp in items) if items else "（无）"


def _search_expr(chapter: RenderedChapter, title: str) -> str:
    return f'tag:{chapter.chapter.meta.tag} "考点标题:{title}"'


def deletion_items(chapter: RenderedChapter, diff: Diff) -> list[tuple[str, str]]:
    # 删除项按标题升序排列
    return [(title, _search_expr(chapter, title)) for title in sorted(diff.deleted)]


def build_report(
    chapter: RenderedChapter,
    diff: Diff,
    mode: str,
    pkg_name: str | None,
    pkg_count: int,
    dry_run: bool,
    source_status: str = "",
    media_count: int = 0,
) -> tuple[str, str]:
    meta = chapter.chapter.meta
    lines = [
        f"=== {meta.title} / 差分报告 ===",
        f"卡片源：{meta.subject}（命名空间：{meta.namespace}；牌组：{meta.deck}）",
        f"模式：{mode}{'（试运行，未写 apkg / 未提交快照）' if dry_run else ''}",
        f"快照：{'缺失，已回退全量包' if diff.snapshot_missing else '已加载'}",
        f"源文件：{meta.source_path.name}",
    ]
    if source_status:
        lines.append(f"源文件状态：{source_status}")
    lines += [
        "D3 唯一性校验：通过",
        f"考点总数：{len(chapter.points)}",
        f"加粗片段总数：{chapter.total_slots}",
        f"D10 表头行排除：{chapter.total_skipped}（实际挖空 {chapter.total_blanks}）",
        f"图片引用：{chapter.total_images} 张（正面不显示，仅反面显示）",
        f"解析 warnings：{len(chapter.warnings)} 条",
        "",
        "--- 差分 ---",
        f"新增：{len(diff.added)}  {_titles(diff.added)}",
        f"内容变更：{len(diff.changed)}  {_titles(diff.changed)}",
        f"未变更：{len(diff.unchanged)}  {_titles(diff.unchanged)}",
        f"应删除：{len(diff.deleted)}  {'、'.join(diff.deleted) if diff.deleted else '（无）'}",
    ]
    if diff.renamed:
        lines.append("疑似重命名（该卡进度会归零）：" + "；".join(f"{a} -> {b}" for a, b in diff.renamed))
    lines += ["", "--- 包 ---"]
    out_rel = meta.out_rel
    if pkg_name and pkg_count:
        lines.append(
            f"输出：output/{out_rel}（含 {pkg_count} 条笔记、{media_count} 张图片）"
        )
    elif pkg_name:
        lines.append(f"输出：output/{out_rel}")
    else:
        lines.append("本次无需生成 apkg（无新增、无内容变更）")
    if chapter.skipped_detail:
        lines += ["", "--- 表头行排除清单 ---"] + [f"  - {d}" for d in chapter.skipped_detail]
    if chapter.warnings:
        lines += ["", "--- 解析 warnings ---"] + [f"  - {w}" for w in chapter.warnings]
    if diff.deleted:
        lines += [
            "",
            "--- 删除清单（候选，基于快照推算，导入后请在 Anki 中核对再删） ---",
        ]
        for title, expr in deletion_items(chapter, diff):
            lines.append(f"  {title}")
            lines.append(f"    {expr}")
    lines += [
        "",
        "操作顺序：导入 apkg -> 按上方搜索式核对并删除旧卡 -> 同步 AnkiWeb（快照已在生成后直接提交）",
    ]
    report = "\n".join(lines) + "\n"

    delete_lines = [
        f"# {meta.subject} / {meta.title} 删除清单（候选）",
        f"# 牌组：{meta.deck}　标签：{meta.tag}",
        "# 基于本地快照推算，请在 Anki 浏览器中逐条核对后再删除",
        "",
    ]
    for title, expr in deletion_items(chapter, diff):
        delete_lines += [title, expr, ""]
    return report, "\n".join(delete_lines) + "\n"


def build_summary(
    results: list[dict], cfg: Config, mode_note: str, source_lines: list[str] | None = None
) -> str:
    """一次运行的逐文件汇总：卡片源状态、逐文档状态、删除清单、错误明细。"""
    counts = {k: 0 for k in STATUS_LABEL}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    lines = [
        "=== 本次运行汇总 ===",
        f"时间：{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S')}",
        f"卡片源：{len(cfg.sources) if cfg.sources else 1} 个（config/config-anki-generate.yaml sources）",
        f"模式：{mode_note}",
        f"候选文档：{len(results)}",
        "  ".join(f"{STATUS_LABEL.get(k, k)} {v}" for k, v in counts.items() if v),
        "",
        "--- 卡片源 ---",
    ]
    if source_lines:
        lines += [f"  {s}" for s in source_lines]
    else:
        lines.append(f"  {cfg.name} | {cfg.source_dir} | {cfg.source_glob}")
    lines += ["", "--- 逐文档 ---"]
    for r in results:
        lines.append(f"[{STATUS_LABEL.get(r['status'], r['status'])}] {r['file']}")
        if r.get("subject"):
            lines.append(f"  卡片源：{r['subject']}")
        if r.get("chapter"):
            lines.append(f"  章节：{r['chapter']}")
        if r.get("detail"):
            lines.append(f"  {r['detail']}")
        if r.get("pkg"):
            lines.append(f"  输出：output/{r['pkg']}（{r['count']} 条笔记）")
        if r.get("deletions"):
            lines.append(f"  应手动删除 {len(r['deletions'])} 个考点：")
            for title, expr in r["deletions"]:
                lines.append(f"    - {title}")
                lines.append(f"      {expr}")
        elif r["status"] == "generated":
            lines.append("  应手动删除：无")
        if r["status"] == "skipped" and r.get("old_pkg_exists"):
            lines.append(
                f"  提示：output/{r['old_pkg']} 是上一次生成的旧包，本次未重新生成，请勿重复导入。"
            )
        if r["status"] == "skipped" and r.get("old_delete_exists"):
            lines.append(
                f"  注意：output/{r['old_delete_file']} 仍存在，上次运行的删除清单可能尚未完成；"
                "请核对并删除旧卡。"
            )
        if r.get("error"):
            for row in r["error"].splitlines():
                lines.append(f"  {row}")

    all_deletions = [(r["file"], t, e) for r in results for t, e in r.get("deletions", [])]
    lines += ["", "--- 删除清单汇总（候选，导入后逐条核对再删） ---"]
    if all_deletions:
        for file, title, expr in all_deletions:
            lines.append(f"  [{file}] {title}")
            lines.append(f"    {expr}")
    else:
        lines.append("  （无）")

    errors = [r for r in results if r["status"] == "error"]
    lines += ["", "--- 错误明细 ---"]
    if errors:
        for r in errors:
            lines.append(f"[{r['file']}]")
            for row in r.get("error", "").splitlines():
                lines.append(f"  {row}")
        lines.append("  失败的文档未生成 apkg、未提交快照；其他文档不受影响。")
    else:
        lines.append("  （无）")

    lines += [
        "",
        "操作顺序：导入本次生成的 apkg -> 按搜索式核对并删除旧卡 -> 同步 AnkiWeb（快照已在生成后直接提交）",
    ]
    return "\n".join(lines) + "\n"


def write_package(cfg: Config, chapter: RenderedChapter, points: list[RenderedPoint], out_path: Path) -> None:
    front = (cfg.templates_dir / "front.html").read_text(encoding="utf-8")
    back = (cfg.templates_dir / "back.html").read_text(encoding="utf-8")
    css = (cfg.templates_dir / "style.css").read_text(encoding="utf-8")
    model = genanki.Model(
        cfg.model_id,
        cfg.note_type,
        fields=[{"name": name} for name in FIELDS],
        templates=[{"name": "卡片 1", "qfmt": front, "afmt": back}],
        css=css,
    )
    deck = genanki.Deck(chapter.chapter.meta.deck_id, chapter.chapter.meta.deck)
    meta = chapter.chapter.meta
    for rp in points:
        deck.add_note(
            genanki.Note(
                model=model,
                fields=[rp.first_field, rp.front_html, rp.back_html, rp.chapter_field],
                # 高项：guid_for("第六章", 标题)，与 v4.3 完全一致；
                # 新科目：guid_for("新科目", "第六章", 标题)，跨源不冲突。
                guid=genanki.guid_for(*meta.guid_prefix, rp.title),
                tags=rp.tags,
            )
        )
    # 只打包本次写入笔记引用到的图片；genanki 用 basename 作 media 名，
    # 因此把图片复制成与字段 <img src> 完全一致的临时文件名。
    media_map: dict[str, Path] = {}
    for rp in points:
        for name, path in rp.media:
            media_map.setdefault(name, path)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="anki_media_") as tmp:
        media_files = []
        for name, path in media_map.items():
            dst = Path(tmp) / name
            shutil.copy2(path, dst)
            media_files.append(str(dst))
        genanki.Package(deck, media_files).write_to_file(str(out_path))
