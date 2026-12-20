"""本地快照：两阶段提交（pending -> confirm）、源文件指纹、上一版备份。"""

from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

from .renderer import RenderedChapter

VERSION = 2


def snapshot_path(state_dir: Path) -> Path:
    return state_dir / "snapshot.json"


def pending_path(state_dir: Path) -> Path:
    return state_dir / "snapshot.pending.json"


def backup_path(state_dir: Path) -> Path:
    return state_dir / "snapshot.bak.json"


def empty() -> dict:
    return {"version": VERSION, "generated_at": None, "chapters": {}, "sources": {}}


def _migrate(data: dict) -> dict:
    """v1 快照无 sources 字段，读内存升级即可，不改写磁盘。"""
    data = json.loads(json.dumps(data))
    data["version"] = VERSION
    data.setdefault("chapters", {})
    data.setdefault("sources", {})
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


def sources_of(data: dict) -> dict:
    return data.get("sources", {})


def gate_sources(state_dir: Path) -> dict:
    """更新判定用的指纹视图 = 已确认快照 + 待确认快照（后者覆盖前者）。

    用 pending 覆盖可避免「生成了包但尚未 --confirm」时重复生成同一版本。
    版本损坏时按缺失处理，让所有文档重新走一遍。
    """
    result: dict = {}
    for path in (snapshot_path(state_dir), pending_path(state_dir)):
        try:
            result.update(sources_of(load(path)))
        except (ValueError, json.JSONDecodeError) as exc:
            print(f"[警告] {exc}，该快照的源文件指纹按缺失处理", file=sys.stderr)
    return result


def build_pending(base: dict, chapter: RenderedChapter, source: dict | None = None) -> dict:
    """在传入的快照状态上叠加一个章节的笔记与源文件指纹。"""
    data = _migrate(base)
    data["generated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    meta = chapter.chapter.meta
    data["chapters"][meta.namespace] = {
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
    }
    if source:
        data["sources"][source["file"]] = source
    return data


def update_pending(
    state_dir: Path, base: dict, chapter: RenderedChapter, source: dict | None = None
) -> dict:
    """逐章累加 pending，避免多章节运行时后一章覆盖前一章。"""
    pending = load(pending_path(state_dir))
    if not pending.get("chapters"):
        pending = _migrate(base)
    data = build_pending(pending, chapter, source)
    save(pending_path(state_dir), data)
    return data


def confirm(state_dir: Path, key: str) -> bool:
    p = pending_path(state_dir)
    pending = load(p)
    if key not in pending.get("chapters", {}):
        return False

    current = load(snapshot_path(state_dir))
    s = snapshot_path(state_dir)
    if s.exists():
        shutil.copy2(s, backup_path(state_dir))
    current = _migrate(current)
    current["generated_at"] = pending.get("generated_at")
    current["chapters"][key] = pending["chapters"][key]
    for name, rec in pending.get("sources", {}).items():
        if rec.get("chapter") == key:
            current["sources"][name] = rec
    save(s, current)

    pending["chapters"].pop(key, None)
    if pending["chapters"]:
        save(p, pending)
    elif p.exists():
        save(p, empty())
    return True
