"""场次状态查询：只读，不写 meta、不通知、不触发后处理。

入口：`python -m bilirec.post.status [路径...] [--record-dir DIR] [--json]`。
分组顺序：需人工 → 已暂停自动处理 → 会自动重试 → 已完成。
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import meta, state


def _load_record_dir(path=""):
    if path:
        return path
    try:
        from .. import config as running_config

        cfg = running_config.load("bilirec.toml")
        return cfg.record_dir
    except Exception:
        return "./recordings"


def _artifacts(video):
    base = str(video)
    found = []
    for suffix in (".meta.json", ".srt", ".analysis.md", ".toc.txt", ".cover.jpg",
                   ".anchored.txt"):
        if os.path.exists(base + suffix):
            found.append(suffix)
    if os.path.isdir(base + ".work"):
        found.append(".work/")
    return found


def _retry_text(raw):
    """把 next_retry_at 的 epoch 秒翻译成「还有几分」；没有排期就返回空串。"""
    try:
        delay = float(raw) - time.time()
    except (TypeError, ValueError):
        return ""
    if delay <= 0:
        return "即将重试"
    if delay < 3600:
        return f"{delay / 60:.0f} 分钟后重试"
    return f"{delay / 3600:.1f} 小时后重试"


def describe_video(video, recency_hours=48.0):
    video = Path(video)
    meta_data = meta.load_meta(video) or {}
    stage = meta_data.get("stage")
    try:
        age_hours = (time.time() - video.stat().st_mtime) / 3600.0
    except OSError:
        age_hours = 0.0
    known = state.is_known(stage) if stage else False
    corrupt = meta.is_corrupt(video)
    done = bool(meta_data and meta.is_done(video)) or stage == "cleaned"
    manual = (corrupt or bool(meta_data and state.needs_manual(meta_data))
              or (stage is not None and not known))
    wait_reason = meta_data.get("wait_reason") or ""
    if stage is None:
        next_step = "跑一次后处理会自动推进"
    elif not known:
        next_step = "未知 stage，需要人工确认"
    elif manual:
        next_step = state.manual_next_step(meta_data) or "等自动推进"
    else:
        next_step = state.next_step(stage) or "等自动推进"
    row = {
        "file": video.name,
        "path": str(video),
        "stage": stage,
        "label": state.describe(stage) if known else ("未处理" if stage is None else f"未知 stage {stage}"),
        "next_step": next_step,
        "needs_manual": manual,
        "done": done,
        "held": bool(wait_reason),
        "age_hours": round(age_hours, 1),
        "artifacts": _artifacts(video),
        "stale_candidate": stage is None and recency_hours > 0 and age_hours > recency_hours,
        "bvid": meta_data.get("bvid"),
        "errors": (meta_data.get("stage_violations") or [])[-1:],
        "attempts": meta_data.get("attempts") or 0,
        "next_retry": _retry_text(meta_data.get("next_retry_at")),
        "wait_reason": wait_reason,
        "last_error": meta_data.get("last_error") or "",
        "upload_timeout": bool(meta_data.get("upload_timeout")),
        "analysis_stage": meta_data.get("analysis_stage") or "",
    }
    if corrupt:
        row["next_step"] = (
            "meta 损坏：先备份 `.meta.json`，修复 JSON 或删掉后重跑；"
            "ops show/state/run 会拒绝覆盖"
        )
    elif stage is None:
        row["next_step"] = ("超过候选时效，不会被自动扫描；要处理请显式传路径"
                            if row["stale_candidate"] else "等后处理扫描或手动传路径")
    if wait_reason:
        # hold 的场次不会被自动扫描拾起：不写出原因的话，人只看到「会自动重试」。
        hold_step = state.hold_next_step(wait_reason)
        if hold_step:
            row["next_step"] = hold_step
        elif row["held"] and not manual:
            rerun = ("python -m bilirec ops run --step publish <flv> --apply"
                     if done else "python -m bilirec ops run <flv> --apply")
            row["next_step"] = (
                f"已暂停自动处理（{wait_reason}）；按提示处置后先跑 "
                "`python -m bilirec ops confirm <flv> --apply` 清掉暂停和结果未知标记"
                "（只清暂停用 `python -m bilirec ops hold clear <flv> --apply`），"
                f"再跑 `{rerun}`"
            )
        elif manual:
            row["next_step"] = row["next_step"].rstrip("。") + (
                f"；当前已暂停自动处理（{wait_reason}），处置后先跑 "
                "`python -m bilirec ops hold clear <flv> --apply` 清掉暂停，再按提示重跑"
            )
    return row


def _group_of(row):
    if row["needs_manual"]:
        return 0
    if row["held"]:
        return 1
    if row["done"]:
        return 3
    return 2


def collect(record_dir, recency_hours=48.0):
    root = Path(record_dir)
    if not root.is_dir():
        return []
    rows = [describe_video(p, recency_hours)
            for p in root.iterdir() if p.is_file() and p.suffix == ".flv"]
    return sorted(rows, key=lambda row: (_group_of(row), row["file"]))


GROUP_NAMES = {0: "需要人工处理", 1: "已暂停自动处理", 2: "会自动重试 / 待处理", 3: "已完成"}


def render(rows):
    lines = []
    for group in (0, 1, 2, 3):
        members = [row for row in rows if _group_of(row) == group]
        if not members:
            continue
        lines.append(f"== {GROUP_NAMES[group]}（{len(members)}）==")
        for row in members:
            analysis = (f"  analysis={row['analysis_stage']}"
                        if row.get("analysis_stage") else "")
            lines.append(f"{row['file']}  stage={row['stage'] or '无 meta'}"
                         f"{analysis}  age={row['age_hours']}h")
            lines.append(f"  下一步：{row['next_step']}")
            if row.get("wait_reason"):
                lines.append(f"  暂停自动处理：{row['wait_reason']}")
            retry = "已暂停（hold）" if row["held"] else (row["next_retry"] or "无")
            lines.append(f"  attempts={row['attempts']}"
                         f"  next_retry={retry}"
                         f"  upload_timeout={'true' if row['upload_timeout'] else 'false'}")
            lines.append(f"  last_error={row['last_error'] or '无'}")
            lines.append(f"  artifacts={', '.join(row['artifacts']) or '无'}")
            if row["bvid"]:
                lines.append(f"  bvid={row['bvid']}")
            if row["errors"]:
                lines.append(f"  最近状态违规：{row['errors'][0]}")
    if not lines:
        lines.append("没有找到录播文件")
    return "\n".join(lines)


def parse_args(argv):
    parser = argparse.ArgumentParser(description="查看录播场次的后处理状态")
    parser.add_argument("paths", nargs="*", help="只看指定文件（默认扫 record_dir）")
    parser.add_argument("--record-dir", default="", help="录播目录，默认读 bilirec.toml")
    parser.add_argument("--json", action="store_true", help="输出 JSON，给脚本消费")
    parser.add_argument("--recency-hours", type=float, default=48.0,
                        help="无 meta 的旧文件超过多少小时算失效候选")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.paths:
        rows = [describe_video(p, args.recency_hours) for p in args.paths]
    else:
        rows = collect(_load_record_dir(args.record_dir), args.recency_hours)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        print(render(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
