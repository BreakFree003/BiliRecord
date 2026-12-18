"""手工修复原语：抢救 `.flv.broken`、给老场次补记 `analysis_stage`。

`bilirec ops recover` 与 `tools/` 里的旧脚本共用这一份实现，避免两边行为漂移。
两个函数都不碰网络、不碰 B 站；`dry_run=True` 只列计划。
"""

from pathlib import Path

from .. import record
from . import meta
from .analyze import analysis_sealed


def find_broken(record_dir):
    root = Path(record_dir)
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob(f"*.flv{record.BROKEN_SUFFIX}") if p.is_file())


def salvage_broken(record_dir, dry_run=False, log=print):
    """把留档的 `.broken` 救回成 record_dir 顶层的 `.flv`；救不回的原样保留。"""
    root = Path(record_dir)
    out = {"found": [], "salvaged": [], "would_salvage": [],
           "skipped": [], "failed": [], "dry_run": bool(dry_run)}
    for path in find_broken(root):
        target = root / path.name[:-len(record.BROKEN_SUFFIX)]
        entry = {"file": str(path), "target": str(target)}
        out["found"].append(entry)
        if target.exists():
            out["skipped"].append({**entry, "reason": "target_exists"})
            log(f"跳过（目标已存在）：{target}")
            continue
        if dry_run:
            out["would_salvage"].append(entry)
            log(f"[dry-run] 将抢救：{path} -> {target}")
            continue
        result = record.salvage_broken(str(path), out_dir=str(root))
        if result is None:
            out["failed"].append({**entry, "reason": "unreadable_or_no_duration"})
            log(f"救不回，保持原样：{path}")
            continue
        final, duration = result
        out["salvaged"].append(
            {"file": str(path), "target": str(final), "duration": float(duration)}
        )
        log(f"已救回：{final}（{duration:.0f}s）")
    return out


def backfill_analysis(record_dir, dry_run=False, log=print):
    """按已有完整分析产物补记 `analysis_stage=analyzed` 与 `outline`。"""
    out = {"fixed": 0, "would_fix": [], "skipped": 0, "dry_run": bool(dry_run)}
    for video in sorted(Path(record_dir).glob("*.flv")):
        md = Path(str(video) + ".analysis.md")
        if not md.is_file():
            continue
        if meta.is_corrupt(video):
            out["skipped"] += 1
            log(f"跳过（meta 损坏，先备份修复）：{video.name}")
            continue
        data = meta.load_meta(video) or {}
        if data.get("analysis_stage") in ("analyzed", "disabled"):
            out["skipped"] += 1
            continue
        outline = analysis_sealed(md, Path(str(video) + ".toc.txt"))
        if not outline:
            out["skipped"] += 1
            log(f"跳过（分析稿不完整）：{video.name}")
            continue
        entry = {"file": str(video), "outline": len(outline)}
        if dry_run:
            out["would_fix"].append(entry)
            log(f"[dry-run] 将补记：{video.name}（{len(outline)} 个话题）")
            continue
        try:
            meta.update_meta(video, analysis_stage="analyzed",
                             analysis_md_path=str(md), outline=outline)
        except meta.MetaCorruptError as e:
            out["skipped"] += 1
            log(f"跳过（{e}）：{video.name}")
            continue
        out["fixed"] += 1
        out["would_fix"].append(entry)
        log(f"已补记：{video.name}（{len(outline)} 个话题）")
    return out
