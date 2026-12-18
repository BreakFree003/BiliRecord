"""ops 维护动作：清理归档、修复与真实投稿冒烟。"""

import os
import time
from pathlib import Path

from .. import record
from ..log import log as _log
from ..post import archive, cleanup, meta, session, workflow
from ..post.repair import backfill_analysis, salvage_broken
from .common import (
    OpsError,
    _job_alive,
    _outcome,
    _root_of,
    cmd_prefix,
    q,
)

# ---------- cleanup / archive ----------



def cmd_cleanup(args, cfg):
    root = _root_of(args, cfg)
    dry_run = not args.apply
    post_cfg = workflow.load_config("", cfg.post_config, log=_log)
    result = cleanup.run_cleanup(str(root), post_cfg, _log, dry_run=dry_run)
    payload = {"root": str(root), "result": result}
    lines = [f"清理 {root}（{'dry-run' if dry_run else '已执行'}）",
             f"删除 {len(result.get('deleted') or [])} 项，"
             f"保留 {len(result.get('kept') or [])} 个 flv，"
             f"释放 {result.get('bytes_freed', 0) / 1e6:.1f}MB"]
    if dry_run:
        lines.append(f"加 --apply 执行：{cmd_prefix()} cleanup {q(root)} --apply")
    return _outcome("cleanup", dry_run, payload, lines)


def cmd_archive(args, cfg):
    root = _root_of(args, cfg)
    dry_run = not args.apply
    post_cfg = workflow.load_config("", cfg.post_config, log=_log)
    result = archive.run_archive(str(root), post_cfg, _log, dry_run=dry_run)
    payload = {"root": str(root), "result": result}
    lines = [f"归档 {root}（{'dry-run' if dry_run else '已执行'}）",
             f"移动 {len(result.get('moved') or [])} 项"]
    if dry_run:
        lines.append(f"加 --apply 执行：{cmd_prefix()} archive {q(root)} --apply")
    return _outcome("archive", dry_run, payload, lines)


# ---------- recover ----------


def _stale_jobs(root):
    stale = []
    for video in sorted(Path(root).glob("*.flv")):
        marker = session._stale_job_marker(video, os.getpid())
        if marker is None:
            continue
        _data, pid, parent = marker
        stale.append({"file": str(video), "pid": pid, "parent_pid": parent})
    return stale


def cmd_recover(args, cfg):
    root = _root_of(args, cfg)
    dry_run = not args.apply
    kind = args.kind
    if kind == "broken":
        result = salvage_broken(str(root), dry_run=dry_run, log=_log)
        if dry_run:
            lines = [f"发现 {len(result['found'])} 个 .flv.broken",
                     f"可抢救 {len(result['would_salvage'])} 个，"
                     f"跳过 {len(result['skipped'])} 个"]
            lines += [f"  将抢救 {e['file']} -> {e['target']}"
                      for e in result["would_salvage"]]
            if result["found"]:
                lines.append(f"加 --apply 执行：{cmd_prefix()} recover broken {q(root)} --apply")
            return _outcome("recover broken", True, {"root": str(root), "result": result}, lines)
        code = 1 if result["failed"] else 0
        lines = [f".broken {len(result['found'])} 个，救回 {len(result['salvaged'])} 个，"
                 f"跳过 {len(result['skipped'])} 个，失败 {len(result['failed'])} 个"]
        lines += [f"  救回 {e['target']}" for e in result["salvaged"]]
        return _outcome("recover broken", False, {"root": str(root), "result": result},
                        lines, code=code)
    if kind == "analysis":
        result = backfill_analysis(str(root), dry_run=dry_run, log=_log)
        fixed = result["fixed"] if not dry_run else len(result["would_fix"])
        lines = [f"补记 {fixed} 场，跳过 {result['skipped']} 场"
                 + ("（dry-run）" if dry_run else "")]
        if dry_run and result["would_fix"]:
            lines.append(f"加 --apply 执行：{cmd_prefix()} recover analysis {q(root)} --apply")
        return _outcome("recover analysis", dry_run,
                        {"root": str(root), "result": result}, lines)
    if kind == "jobs":
        stale = _stale_jobs(root)
        if dry_run:
            lines = [f"发现 {len(stale)} 个陈旧后处理 marker"]
            lines += [f"  {e['file']} pid={e['pid']} parent={e['parent_pid']} "
                      f"(alive={_job_alive(meta.load_meta(e['file']) or {}, e['pid'])})"
                      for e in stale]
            if stale:
                lines.append(f"加 --apply 执行：{cmd_prefix()} recover jobs {q(root)} --apply")
            return _outcome("recover jobs", True,
                            {"root": str(root), "stale": stale}, lines)
        cleaned = session.recover_interrupted_jobs(str(root), _log)
        return _outcome(
            "recover jobs", False,
            {"root": str(root), "stale": stale, "cleaned": cleaned},
            [f"清理 {cleaned} 场中断的后处理残留（发现 {len(stale)} 个陈旧 marker）"],
            code=0,
        )
    if kind == "locks":
        orphans = cleanup._orphan_locks(root)
        if dry_run:
            lines = [f"发现 {len(orphans)} 个孤儿锁"]
            lines += [f"  {lock}" for lock in orphans]
            if orphans:
                lines.append(f"加 --apply 执行：{cmd_prefix()} recover locks {q(root)} --apply")
            return _outcome("recover locks", True,
                            {"root": str(root), "orphans": [str(p) for p in orphans]}, lines)
        removed = []
        for lock in orphans:
            try:
                lock.unlink()
                removed.append(str(lock))
            except OSError as e:
                _log(f"删除孤儿锁失败 {lock}: {e}", "WARN")
        return _outcome("recover locks", False,
                        {"root": str(root), "orphans": [str(p) for p in orphans],
                         "removed": removed},
                        [f"删除 {len(removed)} 个孤儿锁"])
    raise OpsError(f"未知修复类型：{kind}", exit_code=2, reason="usage")


# ---------- 真实投稿冒烟 ----------


def cmd_upload(args, cfg):
    """把任意本地视频真实投到 B 站（冒烟/补稿用）；默认只打印标题与文件，--apply 才上传。"""
    from ..post import upload as upload_mod

    video = Path(args.file).expanduser()
    if not video.is_file():
        raise OpsError(f"文件不存在：{video}", exit_code=1)
    remark = args.remark or "测试"
    config = workflow.load_config("", cfg.post_config, log=_log)
    if args.cookies:
        config["cookies"] = args.cookies
    if args.title:
        config["title_format"] = args.title
    try:
        duration = record.media_duration(str(video)) or 0
    except Exception:
        duration = 0
    try:
        started = time.strftime(
            "%Y-%m-%dT%H:%M:%S", time.localtime(video.stat().st_mtime))
    except OSError:
        started = time.strftime("%Y-%m-%dT%H:%M:%S")
    info = {"file": str(video.resolve()), "room": args.room or "0",
            "started": started, "duration": str(int(duration)),
            "room_title": remark}
    try:
        text = upload_mod.build_publish_text(info, remark, config)
    except upload_mod.UploadError as e:
        raise OpsError(str(e), exit_code=2, reason="usage") from e
    plan = {"file": str(video), "size": video.stat().st_size,
            "title": text["title"], "duration": int(duration),
            "remark": remark, "wait_public": bool(args.wait_public)}
    dry_run = not args.apply
    if dry_run:
        payload = {"plan": plan}
        lines = [
            f"文件：{plan['file']}（{plan['size'] / 1e6:.1f}MB，{plan['duration']}s）",
            f"标题：{plan['title']}",
            f"主播：{remark}；默认私有稿"
            + ("，上传后等审核并尝试翻公开" if args.wait_public else ""),
            f"这会真实投稿到 B 站；加 --apply 执行："
            f"{cmd_prefix()} upload {q(video)} --remark {q(remark)} --apply",
        ]
        return _outcome("upload", True, payload, lines)

    def log_upload(message, level="INFO"):
        _log(f"upload: {message}", level)

    try:
        result = upload_mod.run_upload(info, remark, config, log_upload)
        public = None
        if args.wait_public and result.get("bvid"):
            public = upload_mod.wait_until_public(result["bvid"], config, log_upload)
    except upload_mod.UploadError as e:
        raise OpsError(f"投稿失败：{e}", exit_code=1) from e
    payload = {"plan": plan, "result": result}
    if public is not None:
        payload["public"] = public
    lines = [f"已投稿：{result.get('bvid')}  {plan['title']}"]
    if public is not None:
        lines.append(f"公开结果：{public}")
    return _outcome("upload", False, payload, lines)
