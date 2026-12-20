"""源文件更新判定：以最近更新时间（mtime_ns）为主，内容 hash 为兜底。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass(frozen=True)
class SourceStatus:
    state: str  # new | unchanged | updated | same_mtime_content_changed | forced
    detail: str


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def mtime_display(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")


def make_record(path: Path, chapter_key: str, record_key: str | None = None) -> dict:
    """写入快照的源文件指纹。

    record_key / chapter_key 都是「科目命名空间 + 名称」形式，避免多卡片源
    出现同名文件或同名章节时互相覆盖；不存绝对路径，换机器/换盘符仍可用。
    """
    st = path.stat()
    return {
        "file": record_key or path.name,
        "chapter": chapter_key,
        "mtime_ns": st.st_mtime_ns,
        "mtime": mtime_display(path),
        "size": st.st_size,
        "sha256": sha256_of(path),
        "recorded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def classify(path: Path, record: dict | None, hash_guard: bool = True) -> SourceStatus:
    if not record:
        return SourceStatus("new", "首次处理：快照中无该文件的记录")

    st = path.stat()
    same_mtime = st.st_mtime_ns == record.get("mtime_ns")
    same_size = st.st_size == record.get("size")
    if same_mtime and same_size:
        if hash_guard and record.get("sha256") and sha256_of(path) != record["sha256"]:
            return SourceStatus(
                "same_mtime_content_changed",
                "最近更新时间未变，但内容 hash 已变化（常见于复制/同步保留时间戳），仍按已更新处理",
            )
        return SourceStatus("unchanged", f"最近更新时间未变（{mtime_display(path)}），跳过")

    return SourceStatus(
        "updated",
        f"最近更新时间变化：{record.get('mtime', '?')} → {mtime_display(path)}",
    )
