"""本地快照：生成后直接提交、源文件指纹（单文件，无 pending / bak）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .renderer import RenderedChapter

VERSION = 2


def snapshot_path(state_dir: Path) -> Path:
    return state_dir / "snapshot.json"


def empty() -> dict:
    return {"version": VERSION, "chapters": {}, "sources": {}}


def _migrate(data: dict) -> dict:
    """v1 快照无 sources 字段，读内存升级即可，不改写磁盘。

    v4.11 起移除纯标识字段（无读取方）：顶层 ``generated_at`` 与源记录 ``recorded_at``；
    存量文件里的旧值在下次落盘时随本迁移一并清除。
    """
    data = json.loads(json.dumps(data))
    data["version"] = VERSION
    data.setdefault("chapters", {})
    data.setdefault("sources", {})
    data.pop("generated_at", None)
    for rec in data["sources"].values():
        if isinstance(rec, dict):
            rec.pop("recorded_at", None)
    return data


def load(path: Path) -> dict:
    if not path.exists():
        return empty()
    data = json.loads(path.read_text(encoding="utf-8"))
    version = data.get("version")
    if version == VERSION:
        return _migrate(data)
    if version == 1:
        return _migrate(data)
    raise ValueError(f"快照版本不匹配：{path}（期望 {VERSION} 或 1，实际 {version}）")


def save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def has_chapter(data: dict, key: str) -> bool:
    return key in data.get("chapters", {})


def notes_of(data: dict, key: str) -> dict:
    return data.get("chapters", {}).get(key, {}).get("notes", {})


def mermaid_caches_of(data: dict, key: str) -> list[str]:
    """章节引用的 mermaid 缓存文件名清单；旧快照缺该字段时按空清单处理。"""
    return list(data.get("chapters", {}).get(key, {}).get("mermaid_caches", []))


def sources_of(data: dict) -> dict:
    return data.get("sources", {})


def gate_sources(state_dir: Path) -> dict:
    """更新判定用的指纹视图 = 已确认快照的 sources。

    快照在生成落盘后直接提交，不存在「已生成但未提交」的中间态。
    版本损坏时按缺失处理，让所有文档重新走一遍。
    """
    result: dict = {}
    try:
        result.update(sources_of(load(snapshot_path(state_dir))))
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"[警告] {exc}，该快照的源文件指纹按缺失处理", file=sys.stderr)
    return result


def build_entry(chapter: RenderedChapter) -> dict:
    """由渲染结果构造一个章节快照条目。"""
    meta = chapter.chapter.meta
    return {
        "subject": meta.subject,
        "scope": meta.scope,
        "chapter": meta.key,
        "deck": meta.deck,
        "deck_id": meta.deck_id,
        "tag": meta.tag,
        "title": meta.title,
        "name": meta.name,
        "out_name": meta.out_name,
        "out_rel": meta.out_rel,
        "source_file": meta.source_path.name,
        "source": str(meta.source_path),
        "notes": {
            rp.title: {"hash": rp.content_hash, "first_field": rp.first_field}
            for rp in chapter.points
        },
        # 本章节引用的 mermaid 缓存文件名（.state/mermaid_cache/ 下，带包名前缀），
        # 与 notes 同级；供构建后按章清理孤儿缓存（cli.py 阶段 2）。
        "mermaid_caches": sorted({k for rp in chapter.points for k in rp.mermaid_caches}),
    }


def commit(
    state_dir: Path, base: dict, entries: list[tuple[RenderedChapter, dict | None]]
) -> list[str]:
    """把本次处理的章节条目与源文件指纹直接提交进已确认快照。

    取代原两阶段提交（先写 pending、confirm 再逐章搬入并备份 .bak.json）：
    逐章合并到运行开始时加载的快照后一次性落盘。返回提交的章节命名空间键列表。
    """
    data = _migrate(base)
    keys: list[str] = []
    for chapter, source in entries:
        meta = chapter.chapter.meta
        data["chapters"][meta.namespace] = build_entry(chapter)
        if source:
            data["sources"][source["file"]] = source
        keys.append(meta.namespace)
    save(snapshot_path(state_dir), data)
    return keys
