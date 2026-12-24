"""渲染：MD -> HTML，D10 表格首行排除、图片 media、正反面字段与内容指纹。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from bs4 import BeautifulSoup
from markdown_it import MarkdownIt

from .config import Config
from .mermaid import process_mermaid
from .parser import Chapter, Point

MD = MarkdownIt("commonmark", {"html": True}).enable("table")


@dataclass
class RenderedPoint:
    title: str
    first_field: str
    front_html: str
    back_html: str
    chapter_field: str
    tags: list[str]
    content_hash: str
    total_slots: int
    blank_count: int
    skipped: list[tuple[int, str, str]] = field(default_factory=list)
    media: list[tuple[str, Path]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # 本考点使用的 mermaid 缓存文件名（.state/mermaid_cache/ 下，带包名前缀）
    mermaid_caches: list[str] = field(default_factory=list)


@dataclass
class RenderedChapter:
    chapter: Chapter
    points: list[RenderedPoint]
    total_slots: int
    total_blanks: int
    total_skipped: int
    total_images: int
    skipped_detail: list[str]
    warnings: list[str]
    media: list[tuple[str, Path]]


def _whitelisted(cfg: Config, chapter: Chapter, point: Point, cell_text: str) -> bool:
    """表头行白名单：命中则第一行该单元格内的加粗仍参与挖空。"""
    for item in cfg.first_row_whitelist:
        if item.get("chapter") not in (None, chapter.meta.key):
            continue
        if item.get("point") not in (None, point.title):
            continue
        if str(item.get("cell", "")) in cell_text:
            return True
    return False


def _resolve_image(raw: str, chapter: Chapter, cfg: Config) -> Path | None:
    """图片路径优先相对 MD 所在目录，回退到配置的源目录（笔记库根目录）。"""
    if raw.startswith(("http://", "https://", "data:")):
        return None
    rel = unquote(raw.split("#", 1)[0].split("?", 1)[0])
    for base in (chapter.meta.source_path.parent, cfg.source_dir):
        path = (base / rel).resolve()
        if path.is_file():
            return path
    return None


def _rewrite_images(
    soup: BeautifulSoup, chapter: Chapter, cfg: Config
) -> tuple[list[tuple[str, Path]], list[str]]:
    """把 MD 图片引用改写成 Anki 可用的 media 名。

    Anki 规定字段里只能用 basename，不能带子目录；media 名加 8 位内容 hash，
    使「同名文件被替换」也必然产生新名字，避免 Anki 沿用旧的 collection.media 副本。
    该名字进入 back_html，因此 content_hash 天然包含图片内容指纹。
    """
    media: list[tuple[str, Path]] = []
    warnings: list[str] = []
    for img in soup.find_all("img"):
        raw = (img.get("src") or "").strip()
        if not raw:
            continue
        path = _resolve_image(raw, chapter, cfg)
        if path is None:
            if raw.startswith(("http://", "https://", "data:")):
                warnings.append(f"外链图片未打包进 apkg：{raw[:80]}")
            else:
                warnings.append(f"图片文件不存在，字段中保留原引用：{raw}")
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()[:8]
        name = f"{path.stem}_{digest}{path.suffix or '.png'}"
        img["src"] = name
        # 笔记软件用 ![600] 记录显示宽度；破图时会露出数字，清空更干净
        if (img.get("alt") or "").isdigit():
            img["alt"] = ""
        if (name, path) not in media:
            media.append((name, path))
    return media, warnings


def _remove_front_images(soup: BeautifulSoup) -> None:
    """D8：正面彻底移除图片，不留任何占位；纯图片段落一并删除，避免留下空行。"""
    for p in soup.find_all("p"):
        children = [c for c in p.contents if getattr(c, "name", None)]
        if children and all(c.name == "img" for c in children) and not p.get_text(strip=True):
            p.decompose()
    for img in soup.find_all("img"):
        img.decompose()


def render_point(point: Point, chapter: Chapter, cfg: Config) -> RenderedPoint:
    # mermaid 代码块 -> 渲染成 SVG 图片引用（走现有图片管线：正面去图、media 打包、content_hash）
    # 缓存文件名带 Anki 包名前缀（out_rel 去扩展名、"/" 换 "_"；多源时自动含科目前缀防碰撞）：
    # 同一图在不同章节各存一份，同章节内重复的相同图共享同一文件。
    cache_prefix = chapter.meta.out_rel.removesuffix(".apkg").replace("/", "_")
    marked_md, mermaid_warnings, mermaid_caches = process_mermaid(
        point.marked_md, cfg, cache_prefix
    )
    soup = BeautifulSoup(MD.render(marked_md), "html.parser")

    skipped: list[tuple[int, str, str]] = []
    for table in soup.find_all("table"):
        wrapper = soup.new_tag("div")
        wrapper["class"] = "ag-table"
        table.wrap(wrapper)
        # D10：只有表格第一行（表头行）内的加粗不挖空；数据行的第一列
        # 与其他列一视同仁，全部参与挖空。
        # markdown-it-py 渲染的表格第一行在 <thead><tr> 中，find_all("tr")[0]
        # 按文档顺序取的正是该行；无 <thead> 的手写表格则取第一个数据行。
        rows = table.find_all("tr")
        if not rows:
            continue
        for cell in rows[0].find_all(["th", "td"], recursive=False):
            cell_text = cell.get_text(strip=True)
            for span in cell.find_all("span", class_="slot"):
                if _whitelisted(cfg, chapter, point, cell_text):
                    continue
                n = int(span["data-n"])
                span["data-skip"] = "1"
                skipped.append((n, span.get_text(), cell_text))

    media, image_warnings = _rewrite_images(soup, chapter, cfg)
    base_html = str(soup)
    front = BeautifulSoup(base_html, "html.parser")
    back = BeautifulSoup(base_html, "html.parser")
    _remove_front_images(front)

    # D7：空位与答案均不带编号。空位只留一条固定宽度的下划线，避免按答案长度泄题。
    for span in front.find_all("span", class_="slot"):
        if span.get("data-skip") == "1":
            strong = front.new_tag("strong")
            strong.string = span.get_text()
            span.replace_with(strong)
        else:
            tag = front.new_tag("span")
            tag["class"] = "blank"
            tag.string = ""
            span.replace_with(tag)

    for span in back.find_all("span", class_="slot"):
        if span.get("data-skip") == "1":
            strong = back.new_tag("strong")
            strong.string = span.get_text()
            span.replace_with(strong)
        else:
            tag = back.new_tag("span")
            tag["class"] = "ans"
            tag.string = span.get_text()
            span.replace_with(tag)

    front_html = str(front)
    back_html = str(back)
    # 高项（scope 为空）仍是「第六章::标题」，与 v4.3 逐字一致；
    # 新增卡片源则自动变成「科目::第六章::标题」，避免跨源首字段与 guid 混淆。
    first_field = f"{chapter.meta.namespace}::{point.title}"
    chapter_field = chapter.meta.title
    tags = [chapter.meta.tag]
    if point.section:
        tags.append(f"{chapter.meta.tag}/{point.section}")
    digest = hashlib.sha256(
        "\x1f".join([first_field, front_html, back_html, chapter_field]).encode("utf-8")
    ).hexdigest()

    warnings = [f"{point.title}: {w}" for w in point.warnings + image_warnings + mermaid_warnings]
    return RenderedPoint(
        title=point.title,
        first_field=first_field,
        front_html=front_html,
        back_html=back_html,
        chapter_field=chapter_field,
        tags=tags,
        content_hash=digest,
        total_slots=len(point.slots),
        blank_count=sum(1 for s in point.slots if s.index not in {x[0] for x in skipped}),
        skipped=skipped,
        media=media,
        warnings=warnings,
        mermaid_caches=mermaid_caches,
    )


def render_chapter(chapter: Chapter, cfg: Config) -> RenderedChapter:
    points = [render_point(p, chapter, cfg) for p in chapter.points]
    skipped_detail: list[str] = []
    warnings: list[str] = []
    media: dict[str, Path] = {}
    for rp in points:
        warnings.extend(rp.warnings)
        for _, text, cell in rp.skipped:
            skipped_detail.append(f"{rp.title} / 表头行「{cell}」/ 排除「{text}」")
        for name, path in rp.media:
            media.setdefault(name, path)
    return RenderedChapter(
        chapter=chapter,
        points=points,
        total_slots=sum(rp.total_slots for rp in points),
        total_blanks=sum(rp.blank_count for rp in points),
        total_skipped=sum(len(rp.skipped) for rp in points),
        total_images=len(media),
        skipped_detail=skipped_detail,
        warnings=warnings,
        media=list(media.items()),
    )
