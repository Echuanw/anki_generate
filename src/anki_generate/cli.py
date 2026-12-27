"""命令行入口：uv run python build.py --help

多卡片源：config/config-anki-generate.yaml 的 sources 是 List，每个节点独立决定源目录、命名规则、
笔记类型与命名空间；逐源、逐文档处理，任一环节报错只影响该文档。
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from datetime import datetime
from pathlib import Path

from . import snapshot as snap
from .builder import (
    build_report,
    build_summary,
    compute_diff,
    deletion_items,
    write_package,
)
from .config import Config, ConfigError, chapter_meta, discover_sources
from .parser import DuplicateTitleError, parse_file
from .renderer import render_chapter
from .source import SourceStatus, classify, make_record

ROOT = Path(__file__).resolve().parents[2]

# 本次运行真正写出的 apkg 清单（相对 output 目录），供人工核对；不再自动打开导入。
# 只记录本次生成的包，便于区分本次产物与上一次遗留的旧包。
PACKAGE_LIST_NAME = "generated_packages.txt"


def write_package_list(
    out_dir: Path, packages: list[str], snapshot_updated: bool = False
) -> None:
    """覆盖写清单；即使本次没有新包也要写空清单，防止读到旧结果。

    snapshot_updated 表示本次是否把处理章节的快照直接提交进了 snapshot.json，
    作为记录保留。
    """
    lines = [
        "# 本次运行实际写出的 apkg（相对 output 目录），供人工核对；不再自动打开。",
        f"# generated_at={datetime.now().astimezone().isoformat(timespec='seconds')}",
        f"# count={len(packages)}",
        f"# snapshot_updated={1 if snapshot_updated else 0}",
        *sorted(packages),
    ]
    (out_dir / PACKAGE_LIST_NAME).write_text("\n".join(lines) + "\n", encoding="utf-8")


def cleanup_mermaid_cache(cfg: Config, keys: list[str]) -> list[str]:
    """按章清理孤儿 mermaid 缓存；应在快照提交之后调用。

    对每个本次确认的章节：以快照中该章的 ``mermaid_caches`` 记账为期望集，
    枚举 ``.state/mermaid_cache/`` 下该章包名前缀（out_rel 去扩展名、"/" 换 "_"）
    的实际文件，删除多出的孤儿。未更新、出错或其它章节的文件一律不碰；
    缓存可再生，误删最多导致下次重渲染一次。返回删除的文件名清单。
    """
    try:
        data = snap.load(snap.snapshot_path(cfg.state_dir))
    except (ValueError, json.JSONDecodeError):
        return []
    cache_dir = cfg.state_dir / "mermaid_cache"
    if not cache_dir.is_dir():
        return []
    removed: list[str] = []
    for key in keys:
        entry = data.get("chapters", {}).get(key)
        if not entry:
            continue
        out_rel = entry.get("out_rel") or entry.get("out_name") or ""
        if not out_rel:
            continue
        prefix = out_rel.removesuffix(".apkg").replace("/", "_") + "_"
        expected = set(snap.mermaid_caches_of(data, key))
        for f in cache_dir.glob("*.svg"):
            if f.name.startswith(prefix) and f.name not in expected:
                f.unlink()
                removed.append(f.name)
    return removed


def _matches(meta, term: str) -> bool:
    return term in (meta.key, meta.name, meta.title, f"{meta.num:02d}")


def _result(file: str, status: str, **kw) -> dict:
    base = {
        "file": file,
        "status": status,
        "subject": "",
        "chapter": "",
        "detail": "",
        "pkg": "",
        "count": 0,
        "deletions": [],
        "error": "",
        "old_pkg": "",
        "old_pkg_exists": False,
    }
    base.update(kw)
    return base


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="按章节把各卡片源的考点 MD 生成 Anki apkg")
    ap.add_argument("--chapter", help="章节过滤，如 第六章 / 06 / 项目管理概论")
    ap.add_argument("--source", help="只处理指定卡片源（config/config-anki-generate.yaml sources 节点的 name）")
    ap.add_argument("--all", action="store_true", help="处理全部章节（默认）")
    ap.add_argument("--dry-run", action="store_true", help="只出报告，不写 apkg、不提交快照")
    ap.add_argument("--full", action="store_true", help="忽略 mtime 判定，强制重算所有章节（包默认即全量）")
    ap.add_argument("--incremental", action="store_true", help="增量包：只含新增 + 内容变更（默认全量）")
    ap.add_argument("--force", action="store_true", help="忽略最近更新时间判定，强制重新分析全部候选文档")
    ap.add_argument("--out", help="覆盖输出目录")
    args = ap.parse_args(argv)

    try:
        cfg = Config.load(ROOT)
    except (ConfigError, KeyError, ValueError) as exc:
        print(f"[配置错误] {exc}", file=sys.stderr)
        return 1

    out_dir = Path(args.out) if args.out else cfg.output_dir

    sources = cfg.sources or [cfg]
    if args.source:
        hit = [s for s in sources if args.source == s.name or args.source in s.name]
        if not hit:
            print(
                f"[错误] --source 未命中任何卡片源：{args.source}；"
                f"可用：{'、'.join(s.name for s in sources)}",
                file=sys.stderr,
            )
            return 1
        sources = hit

    # 卡片源配置顺序索引：供逐文档结果与清单按升序排列
    source_order = {scfg.name: i for i, scfg in enumerate(sources)}

    bypass = bool(args.force or args.full)
    use_gate = cfg.mtime_guard and not bypass
    gate = snap.gate_sources(cfg.state_dir) if use_gate else {}

    # ---- 阶段 0：逐卡片源发现 + 包名冲突预检（冲突只影响涉事文档） ----
    source_lines: list[str] = []
    metas: dict[Path, tuple[object, Config]] = {}
    results: list[dict] = []

    for scfg in sources:
        label = (
            f"{scfg.name} | {scfg.source_dir} | "
            f"{scfg.source_glob if not scfg.source_files else 'source_files 显式列表'}"
        )
        if not scfg.enabled:
            source_lines.append(f"[跳过·未启用] {label}")
            print(
                f"[跳过] 卡片源「{scfg.name}」未启用（config/config-anki-generate.yaml enabled: false）",
                file=sys.stderr,
            )
            continue
        if not scfg.source_dir.exists():
            source_lines.append(f"[跳过·目录不存在] {label}")
            print(
                f"[警告] 卡片源「{scfg.name}」的目录不存在，已跳过：{scfg.source_dir}",
                file=sys.stderr,
            )
            continue
        source_lines.append(f"[启用] {label}")

        paths = discover_sources(scfg)
        missing = [p for p in paths if not p.exists()]
        if missing:
            err = "[错误] 下列源文件不存在：\n" + "\n".join(f"  {p}" for p in missing)
            print(err, file=sys.stderr)
            results.append(_result(
                "、".join(p.name for p in missing), "error", subject=scfg.name, error=err,
                sort=(source_order.get(scfg.name, 0), 10 ** 9),
            ))
            continue

        for path in paths:
            try:
                meta = chapter_meta(path, scfg)
            except Exception as exc:
                err = f"[错误] 无法读取或解析文档：{type(exc).__name__}: {exc}"
                print(err, file=sys.stderr)
                results.append(_result(
                    path.name, "error", subject=scfg.name, error=err,
                    sort=(source_order.get(scfg.name, 0), 10 ** 9),
                ))
                continue
            if args.chapter and not _matches(meta, args.chapter):
                continue
            metas[path] = (meta, scfg)

    by_out: dict[str, list[Path]] = {}
    for path, (meta, _) in metas.items():
        by_out.setdefault(meta.out_rel, []).append(path)
    collided: dict[Path, str] = {}
    for out_rel, group in by_out.items():
        if len(group) < 2:
            continue
        for path in group:
            others = "、".join(p.name for p in group if p != path)
            collided[path] = (
                "[错误] 同一章节包名冲突，涉事文档均已跳过。\n"
                f"  包名：{out_rel}\n"
                f"  本文档：{path.name}\n"
                f"  冲突文档：{others}\n"
                "  已跳过这些文档，避免 apkg 互相覆盖与 guid 冲突；其他文档不受影响。"
            )
    for path, err in collided.items():
        meta, scfg = metas[path]
        print(err, file=sys.stderr)
        results.append(_result(
            path.name, "error", subject=meta.subject, chapter=meta.key, error=err,
            sort=(source_order.get(meta.subject, 0), meta.num),
        ))

    if not metas and not results:
        print("[错误] 没有可处理的文档，请检查 config/config-anki-generate.yaml 的 sources、目录与 --chapter 过滤条件。", file=sys.stderr)
        for line in source_lines:
            print(f"  {line}", file=sys.stderr)
        return 1

    try:
        base = snap.load(snap.snapshot_path(cfg.state_dir))
    except ValueError as exc:
        print(f"[警告] {exc}，按快照缺失处理（将生成全量包）", file=sys.stderr)
        base = snap.empty()

    # ---- 阶段 1：逐文档独立处理，任一文档报错只终止该文档 ----
    report_jobs: list[tuple[int, str, bool, str]] = []
    reports_to_print: list[str] = []
    generated_pkgs: list[str] = []
    snapshot_updated = False
    commit_entries: list[tuple[object, dict | None]] = []
    # 按（卡片源配置顺序、章号）升序处理，包清单、删除清单与报告随同升序
    for path, (meta, scfg) in sorted(
        metas.items(), key=lambda kv: (source_order.get(kv[1][1].name, 0), kv[1][0].num)
    ):
        if path in collided:
            continue
        chap_out = out_dir / meta.out_subdir if meta.out_subdir else out_dir
        try:
            if use_gate:
                st = classify(path, gate.get(meta.source_key), cfg.content_hash_guard)
            elif cfg.mtime_guard:
                st = SourceStatus("forced", "强制重算（--force / --full 忽略内容指纹判定）")
            else:
                st = SourceStatus("forced", "源文件判定已在 config/config-anki-generate.yaml 中关闭")
            if st.state == "unchanged":
                old = chap_out / meta.out_name
                old_delete = out_dir / meta.delete_rel
                results.append(_result(
                    path.name, "skipped", subject=meta.subject, chapter=meta.key,
                    detail=st.detail,
                    old_pkg=meta.out_rel, old_pkg_exists=old.exists(),
                    old_delete_exists=old_delete.exists(), old_delete_file=meta.delete_rel,
                    sort=(source_order.get(meta.subject, 0), meta.num),
                ))
                continue

            parsed = parse_file(meta)
            if parsed is None:
                results.append(_result(
                    path.name, "no_section", subject=meta.subject, chapter=meta.key,
                    detail="未找到「## 二、考点集锦」，未生成 apkg、未写快照",
                    sort=(source_order.get(meta.subject, 0), meta.num),
                ))
                continue

            rendered = render_chapter(parsed, scfg)
            diff = compute_diff(rendered, base)
            full = bool(not args.incremental or diff.snapshot_missing)
            mode = "全量" if full else "增量 --incremental"
            points = rendered.points if full else (diff.added + diff.changed)
            pkg_name = meta.out_name if points else None

            if pkg_name and not args.dry_run:
                chap_out.mkdir(parents=True, exist_ok=True)
                write_package(scfg, rendered, points, chap_out / pkg_name)
                generated_pkgs.append(meta.out_rel)
            if not args.dry_run:
                commit_entries.append(
                    (rendered, make_record(path, meta.namespace, meta.source_key))
                )
                snapshot_updated = True

            media_count = len({name for rp in points for name, _ in rp.media})
            report, delete_list = build_report(
                rendered, diff, mode, pkg_name, len(points), args.dry_run,
                st.detail, media_count,
            )
            dels = deletion_items(rendered, diff)
            results.append(_result(
                path.name, "generated" if pkg_name else "no_change",
                subject=meta.subject, chapter=meta.key,
                detail=(
                    f"{st.detail}；差分：新增 {len(diff.added)} / 内容变更 {len(diff.changed)} "
                    f"/ 未变更 {len(diff.unchanged)} / 应删除 {len(diff.deleted)}"
                    + ("" if pkg_name else "；无新增/变更笔记，未生成 apkg")
                ),
                pkg=meta.out_rel if pkg_name else "", count=len(points), deletions=dels,
                sort=(source_order.get(meta.subject, 0), meta.num),
            ))
            report_jobs.append((meta.num, delete_list, bool(dels), meta.out_subdir))
            reports_to_print.append(report)
        except DuplicateTitleError as exc:
            err = exc.report()
            print(err, file=sys.stderr)
            results.append(_result(
                path.name, "error", subject=meta.subject, chapter=meta.key, error=err,
                sort=(source_order.get(meta.subject, 0), meta.num),
            ))
        except Exception as exc:
            err = (
                f"[错误] 该文档生成失败：{type(exc).__name__}: {exc}\n"
                + traceback.format_exc(limit=6).strip()
            )
            print(err, file=sys.stderr)
            results.append(_result(
                path.name, "error", subject=meta.subject, chapter=meta.key, error=err,
                sort=(source_order.get(meta.subject, 0), meta.num),
            ))

    # 逐文档结果按（卡片源配置顺序、章号）升序排列；无章号条目排最后
    results.sort(key=lambda r: r.get("sort", (10 ** 9, 10 ** 9)))

    # ---- 阶段 2：汇总与报告落盘；全部文档失败时不创建任何产物 ----
    if args.dry_run:
        mode_note = "dry-run 试运行"
    elif args.incremental:
        mode_note = "增量 --incremental"
    else:
        mode_note = "全量（默认）"
    if args.force:
        mode_note += " + --force"
    if use_gate:
        mode_note += " + 内容指纹判定（size+sha256）"

    # 直接提交：本次处理过的章节连同源文件指纹一次性写入已确认快照（--dry-run 不提交）。
    committed_keys: list[str] = []
    if snapshot_updated and not args.dry_run:
        committed_keys = snap.commit(cfg.state_dir, base, commit_entries)
    if committed_keys:
        mode_note += f" + 快照提交（{'、'.join(committed_keys)}）"

    # 按章清理孤儿 mermaid 缓存：只处理本次提交的章节（快照账本已是最新）。
    # 未更新 / 出错 / 其它章节的文件一律不碰；--dry-run 跳过（零写入语义）。
    cache_cleanup: list[str] = []
    if committed_keys:
        cache_cleanup = cleanup_mermaid_cache(cfg, committed_keys)
        if cache_cleanup:
            mode_note += f" + 清理孤儿 mermaid 缓存 {len(cache_cleanup)} 个"
            for name in cache_cleanup:
                print(f"[清理] 已删除孤儿 mermaid 缓存：{name}")

    summary = build_summary(results, cfg, mode_note, source_lines)

    failed_all = bool(results) and all(r["status"] == "error" for r in results)
    if not failed_all:
        out_dir.mkdir(parents=True, exist_ok=True)
        for num, delete_list, has_del, subdir in report_jobs:
            target = out_dir / subdir if subdir else out_dir
            target.mkdir(parents=True, exist_ok=True)
            if has_del:
                (target / f"delete_list_{num:02d}.txt").write_text(delete_list, encoding="utf-8")
        (out_dir / "report_all.txt").write_text(summary, encoding="utf-8")
        write_package_list(out_dir, generated_pkgs, snapshot_updated)

    if args.chapter:
        for report in reports_to_print:
            print(report)
    print(summary)

    return 2 if any(r["status"] == "error" for r in results) else 0
