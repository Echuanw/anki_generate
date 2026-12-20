"""MD 解析：定位考点集锦、切分考点、D3 唯一性校验、加粗片段标记。"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import ChapterMeta

HEADING_RE = re.compile(r"^##\s+二、考点集锦\s*$", re.M)
NEXT_H2_RE = re.compile(r"^##\s+", re.M)
TITLE_RE = re.compile(r"^\*\*考点 (.+?)\*\*\s*$", re.M)
SECTION_RE = re.compile(r"^###\s+(.+?)\s*$", re.M)
BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
H3_LINE_RE = re.compile(r"^###\s+.*$\n?", re.M)


class DuplicateTitleError(Exception):
    """D3：同章节内出现重复考点标题。"""

    def __init__(self, chapter: str, source_path: Path, duplicates: dict[str, list[int]]):
        self.chapter = chapter
        self.source_path = source_path
        self.duplicates = duplicates
        super().__init__(chapter)

    def report(self) -> str:
        lines = [
            "[D3] 同一章节内出现重复考点标题，已终止本考点的生成。",
            f"  章节：{self.chapter}",
            f"  源文件：{self.source_path}",
            "  该文档未生成 apkg、未写 pending 快照、未修改已确认快照；其他文档不受影响。",
        ]
        for title, rows in self.duplicates.items():
            lines.append(f"  重复标题：{title}    出现行号：{', '.join(str(n) for n in rows)}")
        return "\n".join(lines)


@dataclass
class Slot:
    index: int
    text: str
    line: int


@dataclass
class Point:
    title: str
    line: int
    section: str
    section_heading: str
    body_md: str
    marked_md: str
    slots: list[Slot] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class Chapter:
    meta: ChapterMeta
    points: list[Point] = field(default_factory=list)


def _section_of(sections: list[tuple[int, str]], line_index: int) -> tuple[str, str]:
    heading = ""
    for idx, text in sections:
        if idx <= line_index:
            heading = text
        else:
            break
    m = re.match(r"^(\d+(?:\.\d+)*)", heading.strip())
    return (m.group(1) if m else ""), heading.strip()


def _mark_bold(body: str, line_base: int) -> tuple[str, list[Slot], list[str]]:
    """把所有 **...** 替换为带序号的 slot 占位标签，并收集原始片段。"""
    warnings: list[str] = []
    slots: list[Slot] = []

    if body.count("**") % 2 != 0:
        warnings.append("加粗标记 ** 数量为奇数，可能存在未闭合的加粗片段")
    if "****" in body:
        warnings.append("存在空的加粗片段 ****")

    def repl(m: re.Match[str]) -> str:
        text = m.group(1)
        idx = len(slots) + 1
        line = line_base + body[: m.start()].count("\n")
        slots.append(Slot(index=idx, text=text, line=line))
        for left, right in (("（", "）"), ("(", ")"), ("【", "】")):
            if text.count(left) != text.count(right):
                warnings.append(f"第 {idx} 处加粗片段括号疑似残缺：{text[:30]}")
                break
        if "|" in text:
            warnings.append(f"第 {idx} 处加粗片段包含表格分隔符：{text[:30]}")
        if len(text.strip()) == 0:
            warnings.append(f"第 {idx} 处加粗片段为空")
        return f'<span class="slot" data-n="{idx}">{html.escape(text, quote=False)}</span>'

    marked = BOLD_RE.sub(repl, body)
    leftover = marked.count("**")
    if leftover:
        warnings.append(f"仍有 {leftover} 个 ** 标记未被解析（可能跨行加粗）")
    return marked, slots, warnings


def parse_file(meta: ChapterMeta) -> Chapter | None:
    text = meta.source_path.read_text(encoding="utf-8")
    h = HEADING_RE.search(text)
    if h is None:
        return None
    nxt = NEXT_H2_RE.search(text, h.end())
    body_text = text[h.end() : nxt.start() if nxt else len(text)]
    line_base = text[: h.end()].count("\n") + 1

    lines = body_text.split("\n")
    sections = [
        (i, m.group(1))
        for i, line in enumerate(lines)
        if (m := SECTION_RE.match(line))
    ]
    titles = [(m.group(1).strip(), m.start(), m.end(), body_text[: m.start()].count("\n")) for m in TITLE_RE.finditer(body_text)]

    duplicates: dict[str, list[int]] = {}
    seen: dict[str, int] = {}
    for title, _, _, li in titles:
        row = line_base + li
        if title in seen:
            duplicates.setdefault(title, [seen[title]]).append(row)
        else:
            seen[title] = row
    if duplicates:
        raise DuplicateTitleError(meta.key, meta.source_path, duplicates)

    chapter = Chapter(meta=meta)
    for i, (title, _, t_end, li) in enumerate(titles):
        end = titles[i + 1][1] if i + 1 < len(titles) else len(body_text)
        raw_body = body_text[t_end:end].strip("\n")
        raw_body = H3_LINE_RE.sub("", raw_body).strip("\n")
        section_num, section_heading = _section_of(sections, li)
        marked, slots, warnings = _mark_bold(raw_body, line_base + li + 1)
        chapter.points.append(
            Point(
                title=title,
                line=line_base + li,
                section=section_num,
                section_heading=section_heading,
                body_md=raw_body,
                marked_md=marked,
                slots=slots,
                warnings=warnings,
            )
        )
    return chapter
