"""配置加载（多卡片源）、章节元数据解析与稳定 ID 派生。

设计要点：
- `Config.load()` 返回的类型同时是「全局配置」与「单个卡片源的视图」。
  返回值本身等于 sources[0] 的视图（兼容旧代码把所有字段挂在 cfg 上的写法），
  并通过 `cfg.sources` 暴露全部卡片源。
- 每个卡片源都有 `scope` 命名空间。高项为 ""（兼容旧版单源，guid / 快照键 /
  输出路径均不加前缀）；新增源默认 scope = name，自动与其它源隔离。
"""

from __future__ import annotations

import hashlib
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

_CN_DIGIT = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CNUM = r"一二三四五六七八九十0-9"
_CHAPTER_RE = rf"第([{_CNUM}]+)章"
_UNSAFE_NAME = re.compile(r'[\\/:*?"<>|]')


class ConfigError(ValueError):
    """配置不合法：卡片源之间存在会引发冲突的重复值。"""


def _cn_to_int(s: str) -> int:
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        left, right = s.split("十", 1)
        tens = _CN_DIGIT.get(left, 1)
        return tens * 10 + _CN_DIGIT.get(right, 0)
    return _CN_DIGIT.get(s, 0)


def stable_id(*parts: object) -> int:
    """由固定字符串派生正整数 ID；id_salt 不变则结果不变。"""
    raw = "|".join(str(p) for p in parts).encode("utf-8")
    return int.from_bytes(hashlib.sha256(raw).digest()[:4], "big") & 0x7FFFFFFF


@dataclass(frozen=True)
class ChapterMeta:
    key: str
    title: str
    name: str
    num: int
    deck: str
    deck_id: int
    tag: str
    out_name: str
    out_rel: str
    out_subdir: str
    subject: str
    scope: str
    namespace: str
    source_key: str
    source_path: Path

    @property
    def guid_prefix(self) -> tuple[str, ...]:
        """guid 的前置部分；高项为空 scope 时恰为 (章节,)，与旧版逐字一致。"""
        return tuple(x for x in (self.scope, self.key) if x)

    @property
    def delete_rel(self) -> str:
        name = f"delete_list_{self.num:02d}.txt"
        return f"{self.scope}/{name}" if self.scope else name


@dataclass(frozen=True)
class Config:
    # 全局（所有卡片源共用）
    root: Path
    output_dir: Path
    state_dir: Path
    templates_dir: Path
    mtime_guard: bool
    content_hash_guard: bool
    # 单个卡片源
    source_dir: Path
    source_glob: str
    source_files: list[str]
    note_type: str
    model_id: int
    id_salt: str
    deck_prefix: str
    tag_prefix: str
    first_row_whitelist: list[dict]
    name: str = "高项"
    scope: str = ""
    enabled: bool = True
    # 全部卡片源（仅 load() 的返回值会填充）
    sources: list["Config"] = field(default_factory=list)

    @classmethod
    def load(cls, root: Path) -> "Config":
        data = yaml.safe_load((root / "config" / "config-anki-generate.yaml").read_text(encoding="utf-8")) or {}
        common = dict(
            root=root,
            output_dir=root / data.get("output_dir", "output"),
            state_dir=root / data.get("state_dir", ".state"),
            templates_dir=root / "templates",
            mtime_guard=bool(data.get("mtime_guard", True)),
            content_hash_guard=bool(data.get("content_hash_guard", True)),
        )
        raw = data.get("sources")
        if raw is None:
            # 兼容 v4.3 及更早的「单一数据源」配置：把顶层字段折叠成一个高项节点。
            raw = [{
                "name": "高项",
                "enabled": True,
                "source_dir": data["source_dir"],
                "source_glob": data.get("source_glob", "01.客观题考点 - 第*章*.md"),
                "source_files": data.get("source_files") or [],
                "note_type": data.get("note_type", "高项·考点填空卡"),
                "model_id": data.get("model_id"),
                "id_salt": data.get("id_salt"),
                "deck_prefix": data.get("deck_prefix", "高项::客观题"),
                "tag_prefix": data.get("tag_prefix", "高项/客观题"),
                "scope": "",
                "first_row_whitelist": data.get("first_column_whitelist") or [],
            }]
        if not isinstance(raw, list) or not raw:
            raise ConfigError("config/config-anki-generate.yaml 的 sources 必须是非空列表")
        items = [_build_source(s, common) for s in raw]
        _validate(items)
        return replace(items[0], sources=items)


def _build_source(d: dict, common: dict) -> Config:
    name = str(d.get("name") or "").strip()
    if not name:
        raise ConfigError("sources 中每个节点都必须有非空的 name")
    if _UNSAFE_NAME.search(name):
        raise ConfigError(f"卡片源 name 含路径非法字符（不能含 \\ / : * ? \" < > |）：{name}")
    if "scope" in d:
        scope = "" if d["scope"] is None else str(d["scope"]).strip()
    else:
        scope = name
    if _UNSAFE_NAME.search(scope):
        raise ConfigError(f"卡片源 scope 含路径非法字符：{scope}")
    if "source_dir" not in d:
        raise ConfigError(f"卡片源「{name}」缺少 source_dir")
    return Config(
        **common,
        name=name,
        scope=scope,
        enabled=bool(d.get("enabled", True)),
        source_dir=Path(d["source_dir"]),
        source_glob=d.get("source_glob") or "01.考点 - 第*章*.md",
        source_files=list(d.get("source_files") or []),
        note_type=d.get("note_type") or f"{name}·考点填空卡",
        model_id=int(d["model_id"]) if d.get("model_id") is not None else stable_id("model", name),
        id_salt=d.get("id_salt") or f"anki_generate::{name}",
        deck_prefix=d.get("deck_prefix") or f"{name}::客观题",
        tag_prefix=d.get("tag_prefix") or f"{name}/客观题",
        first_row_whitelist=_read_whitelist(d, name),
    )


def _read_whitelist(d: dict, name: str) -> list[dict]:
    """D10 起白名单作用于表头行；旧键 first_column_whitelist 作为别名兼容。"""
    if "first_row_whitelist" in d:
        return list(d["first_row_whitelist"] or [])
    if "first_column_whitelist" in d:
        print(
            f"[警告] 卡片源「{name}」的 first_column_whitelist 已随 D10 更名，"
            "请改为 first_row_whitelist（本次已按新语义读取）",
            file=sys.stderr,
        )
        return list(d["first_column_whitelist"] or [])
    return []


def _validate(items: list[Config]) -> None:
    """复制节点最容易忘记改 ID；加载时统一 fail-fast，避免 Anki 端产生重复卡。"""
    checks = [
        ("name", lambda s: s.name),
        ("source_dir", lambda s: str(s.source_dir.resolve())),
        ("note_type", lambda s: s.note_type),
        ("model_id", lambda s: s.model_id),
        ("id_salt", lambda s: s.id_salt),
        ("deck_prefix", lambda s: s.deck_prefix),
        ("tag_prefix", lambda s: s.tag_prefix),
        ("scope / 命名空间", lambda s: s.scope or "<空，旧版兼容>"),
    ]
    for label, getter in checks:
        seen: dict[object, str] = {}
        for s in items:
            value = getter(s)
            if value in seen:
                raise ConfigError(
                    f"卡片源「{s.name}」与「{seen[value]}」的 {label} 重复：{value!r}。\n"
                    "  复制 sources 节点新增科目时，请至少修改 name / source_dir / source_glob；\n"
                    "  若复制的是高项节点，请删除或改动 model_id / id_salt / scope / "
                    "note_type / deck_prefix / tag_prefix，否则会与已有卡片冲突。"
                )
            seen[value] = s.name


def discover_sources(cfg: Config) -> list[Path]:
    """按配置发现候选 MD；source_files 非空时作为显式覆盖。"""
    if cfg.source_files:
        return [cfg.source_dir / name for name in cfg.source_files]
    return sorted(cfg.source_dir.glob(cfg.source_glob))


def chapter_meta(path: Path, cfg: Config) -> ChapterMeta:
    """章节号/包名以**文件名**为准，H1 仅作兜底与显示标题。

    实测源目录存在 H1 写成「第六章」的多章合集；文件名优先可避免包名与 guid 冲突。
    多卡片源下，scope 为空（高项）时所有派生值与 v4.3 完全一致。
    """
    text = path.read_text(encoding="utf-8")
    h1 = re.search(r"^#\s+(.+?)\s*$", text, re.M)
    title = h1.group(1).strip() if h1 else path.stem
    stem = path.stem

    stem_m = re.search(_CHAPTER_RE, stem)
    title_m = re.search(_CHAPTER_RE, title)
    if stem_m or title_m:
        m = stem_m or title_m
        cnum = m.group(1)
        key = f"第{cnum}章"
        num = _cn_to_int(cnum)
        if stem_m:
            name = re.sub(rf"^.*第[{_CNUM}]+章\s*", "", stem).strip()
        else:
            name = re.sub(rf"^第[{_CNUM}]+章\s*", "", title).strip()
        name = name or key
    else:
        key, num, name = title, 0, title

    padded = f"{num:02d}"
    scope = cfg.scope
    out_name = f"{padded}_{name}.apkg"
    prefix = f"{scope}/" if scope else ""
    return ChapterMeta(
        key=key,
        title=title,
        name=name,
        num=num,
        deck=f"{cfg.deck_prefix}::{key}",
        deck_id=stable_id(cfg.id_salt, "deck", key),
        tag=f"{cfg.tag_prefix}/第{padded}章",
        out_name=out_name,
        out_rel=prefix + out_name,
        out_subdir=scope,
        subject=cfg.name,
        scope=scope,
        namespace=f"{scope}::{key}" if scope else key,
        source_key=f"{scope}::{path.name}" if scope else path.name,
        source_path=path,
    )
