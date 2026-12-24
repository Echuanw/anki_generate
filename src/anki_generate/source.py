"""源文件更新判定：以内容指纹（size + sha256）为主，不依赖 mtime。

多电脑同步（git / 网盘）后 mtime 必变但内容常未变；若以 mtime 为主判会白跑
全量重分析。改为 size + sha256 后：内容未变即跳过，内容真变则 size 或 hash
必有一个不同，不会漏。快照记录仍存 mtime，仅用于报告显示。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass(frozen=True)
class SourceStatus:
    state: str  # new | unchanged | updated | forced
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
    }


def classify(path: Path, record: dict | None, hash_guard: bool = True) -> SourceStatus:
    if not record:
        return SourceStatus("new", "首次处理：快照中无该文件的记录")

    st = path.stat()
    if st.st_size != record.get("size"):
        return SourceStatus(
            "updated",
            f"文件大小变化：{record.get('size', '?')} → {st.st_size} 字节",
        )
    if not hash_guard:
        return SourceStatus(
            "unchanged", f"大小未变（{st.st_size} 字节），跳过（sha256 兜底已关闭）"
        )
    old_hash = record.get("sha256")
    if not old_hash:
        # 旧记录缺 sha256：只能按大小判定
        return SourceStatus(
            "unchanged", f"大小未变（{st.st_size} 字节），跳过（无历史 hash 可比）"
        )
    new_hash = sha256_of(path)
    if new_hash != old_hash:
        return SourceStatus(
            "updated",
            f"大小未变但内容 hash 变化：{old_hash[:8]}… → {new_hash[:8]}…",
        )
    return SourceStatus(
        "unchanged", f"大小与内容 hash 均未变（{st.st_size} 字节），跳过"
    )
