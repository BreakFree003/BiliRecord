"""ops 执行与体检：run、dismiss、doctor、scan、job。"""

import fcntl
import os
import shutil
import time
from pathlib import Path

from ..log import log as _log
from ..post import (
    article,
    cleanup,
    meta,
    proc,
    publish,
    scanner,
    session,
    state,
    workflow,
)
from .common import (
    OpsError,
    _blocked,
    _blocker_hints,
    _job_alive,
    _job_info,
    _lock_state,
    _outcome,
    _root_of,
    cmd_prefix,
    q,
    resolve_target,
)


def _instance_owner(root):
    path = Path(root) / ".bilirec.lock"
    if not path.exists():
        return None
    try:
        fd = os.open(str(path), os.O_RDWR)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            try:
                return (path.read_text(encoding="utf-8").strip() or "unknown")
            except OSError:
                return "unknown"
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


def cmd_doctor(args, cfg):
    root = Path(cfg.record_dir).expanduser()
    checks = []

    def add(name, level, detail, hint=None):
        checks.append({"name": name, "level": level, "detail": detail,
                       **({"hint": hint} if hint else {})})

    if root.is_dir():
        add("record_dir", "ok", str(root))
    elif root.exists():
        add("record_dir", "error", f"{root} 不是目录")
    else:
        add("record_dir", "warn", f"{root} 还不存在", "首次录制会自动创建")
    try:
        free_gb = shutil.disk_usage(root if root.exists() else root.parent).free / 1e9
        level = "ok" if free_gb >= float(cfg.disk_min_gb or 0) else "warn"
        add("disk", level, f"剩余 {free_gb:.1f}GB，阈值 {cfg.disk_min_gb}GB")
    except OSError as e:
        add("disk", "warn", f"读磁盘余量失败：{e}")
    pid = _instance_owner(root) if root.is_dir() else None
    if pid:
        add("daemon", "ok", f"实例锁被占用（pid {pid}）")
    else:
        add("daemon", "warn", "没有持有实例锁的 daemon", "录制中请确认 LaunchAgent 状态")
    binary = Path(__file__).resolve().parents[2] / "native" / "flv_probe" / "zc_pipe"
    if binary.is_file() and os.access(binary, os.X_OK):
        add("zc_pipe", "ok", str(binary))
    else:
        add("zc_pipe", "error", f"原生编码器不可用：{binary}", "跑 tools/build_native.sh")
    post_path = Path(cfg.post_config).expanduser() if cfg.post_config else \
        Path.home() / ".config" / "bilirec" / "post.conf"
    if post_path.is_file():
        add("post_config", "ok", str(post_path))
    else:
        add("post_config", "warn", f"没有 {post_path}，后处理用默认值")
    if cfg.post_enabled:
        add("post", "ok", f"后处理已开启，配置 {post_path}")
    else:
        add("post", "warn", "配置里 post_enabled=false")
    if root.is_dir():
        paused = scanner.is_paused(root)
        add("scan", "warn" if paused else "ok",
            "扫描已暂停（.scan-paused）" if paused else "自动扫描未暂停")
        metas = list(root.glob("*.flv.meta.json"))
        stale = []
        active = []
        for video in sorted(root.glob("*.flv")):
            data = meta.load_meta(video) or {}
            job = _job_info(video, data)
            if job is None:
                continue
            (active if job["alive"] else stale).append(job["pid"])
        add("jobs", "ok" if not stale else "warn",
            f"活动 job {len(active)} 个，陈旧 marker {len(stale)} 个",
            "陈旧 marker 用 ops recover jobs" if stale else None)
        orphans = cleanup._orphan_locks(root)
        add("locks", "ok" if not orphans else "warn",
            f"孤儿锁 {len(orphans)} 个",
            "用 ops recover locks 清理" if orphans else None)
        parts = list(root.glob("*.flv.part"))
        broken = list(root.rglob("*.flv.broken"))
        add("recordings", "ok", f"meta {len(metas)} 个，正在录 {len(parts)} 个，"
                                f".broken {len(broken)} 个",
            "用 ops status / ops recover broken" if broken else None)
    errors = [c for c in checks if c["level"] == "error"]
    payload = {"record_dir": str(root), "checks": checks,
               "ok": not errors}
    lines = []
    for check in checks:
        marker = {"ok": "OK", "warn": "WARN", "error": "ERR"}[check["level"]]
        line = f"[{marker}] {check['name']}: {check['detail']}"
        if check.get("hint"):
            line += f"（{check['hint']}）"
        lines.append(line)
    return _outcome("doctor", True, payload, lines, code=0 if not errors else 1)


# ---------- run ----------


def _publish_problem(result):
    """publish/article 以返回 dict 报告的业务失败；手动 run 不能把它们当成功。"""
    if not isinstance(result, dict):
        return None
    parts = [result]
    published = result.get("publish")
    if isinstance(published, dict):
        parts.insert(0, published)
    for part in parts:
        if part is published and part.get("retryable") is True:
            return (f"可重试失败（{part.get('stage') or '发布链'}），"
                    "已安排下一轮自动重试")
        if part is published and part.get("public") is False:
            return "稿件未公开，附属段未执行"
        if part.get("failed"):
            return (f"发布失败（{part.get('stage') or '未知阶段'}）："
                    f"{part.get('error') or '详见日志'}")
        if part.get("manual"):
            return f"需要人工确认（{part.get('stage') or '发布结果未知'}）"
        if part.get("hold"):
            return f"转人工确认（{part['hold']}）"
        if part.get("retryable") is False:
            return f"不可重试失败（{part.get('stage') or '发布链'}）"
        if part.get("skipped") == "need_manual":
            return "需要人工确认"
        if (part.get("error") and part.get("stage")
                and not part.get("auditing") and not part.get("pending")
                and not part.get("done") and not part.get("fallback")):
            return f"发布未完成（{part['stage']}）：{part['error']}"
    return None


def _step_description(step):
    return {
        "all": "ASR/分析 → 封面/投稿/等审核 → 发布链",
        "analysis": "ASR + pi 分析（本地，不上传不发布）",
        "upload": "封面 + 投稿 + 等审核/翻公开（不发布）",
        "publish": "附属段发布（或文章发布），不重新上传",
    }[step]


def _run_gate(video, meta_data, step, config):
    stage = meta_data.get("stage")
    if stage == "cleaned":
        raise OpsError(
            "这一场已标 cleaned（清理中间态或已收尾），不能重跑后处理",
            exit_code=1,
            hints=[f"{cmd_prefix()} show {q(video)}",
                   f"{cmd_prefix()} dismiss {q(video)} --apply  # flv 还在时收尾"],
        )
    if step == "analysis":
        return
    reasons = _blocked(meta_data)
    if reasons:
        raise OpsError(
            f"这一场先要人工处置（stage={stage or '无'}，"
            f"{'、'.join(reasons)}）；ops run 不会自动清闸门/hold",
            exit_code=1,
            hints=_blocker_hints(video, meta_data),
        )
    if step in ("all", "upload") and stage in state.DONE_STAGES:
        raise OpsError(
            f"这一场已完成（stage={stage}）；重跑用 --force 的旧入口或先看状态",
            exit_code=1,
            hints=[f"{cmd_prefix()} show {q(video)}",
                   f"{cmd_prefix()} dismiss {q(video)} --apply  # 收尾"],
        )
    if step == "publish":
        if (config.get("publish_mode") or "video").lower() == "article":
            return
        if not meta_data.get("bvid"):
            raise OpsError(
                "这一场还没有 bvid，不能直接发布",
                exit_code=1,
                hints=[f"{cmd_prefix()} run {q(video)} --step upload --apply"],
            )
        if not meta_data.get("public_flipped"):
            raise OpsError(
                "稿件还没翻公开，附属段跑不了",
                exit_code=1,
                hints=[f"{cmd_prefix()} run {q(video)} --step upload --apply"],
            )


def cmd_run(args, cfg):
    step = args.step
    video, meta_data = resolve_target(args.target, cfg.record_dir)
    if not video.is_file():
        raise OpsError(
            f"录播文件不存在：{video}",
            exit_code=1,
            hints=[f"{cmd_prefix()} show {q(video)}"],
        )
    info = scanner.build_info(video)
    if info is None:
        raise OpsError(
            f"文件名不符合录制契约，无法后处理：{video.name}",
            exit_code=2,
            reason="usage",
        )
    remark = (scanner.parse_contract_name(video) or {}).get("remark", "")
    config = workflow.load_config(remark, cfg.post_config, log=_log)
    _run_gate(video, meta_data, step, config)
    lock = _lock_state(video, meta.VIDEO_LOCK_SUFFIX)
    dry_run = not args.apply
    if dry_run:
        payload = {
            "target": str(video),
            "step": step,
            "plan": _step_description(step),
            "stage": meta_data.get("stage"),
            "analysis_stage": meta_data.get("analysis_stage"),
            "blocked": _blocked(meta_data),
            "locks": {"video": lock},
            "hints": [f"{cmd_prefix()} run {q(video)} --step {step} --apply"],
        }
        lines = [f"{video}", f"dry-run：将执行 {step}（{_step_description(step)}）",
                 f"当前 stage={meta_data.get('stage') or '无'}  "
                 f"analysis_stage={meta_data.get('analysis_stage') or '-'}"]
        if step == "analysis" and _blocked(meta_data):
            lines.append("注意：analysis 只跑本地，不解除人工闸门/hold")
        if lock == "held":
            lines.append("警告：视频锁正被其它进程持有，apply 可能返回冲突")
        lines.append(f"加 --apply 执行：{cmd_prefix()} run {q(video)} --step {step} --apply")
        return _outcome("run", True, payload, lines)
    if lock == "held":
        raise OpsError(
            "这一场正被别的进程处理（视频锁被占用）",
            exit_code=3,
            reason="conflict",
            hints=["稍后重试，或用 ops show / ops job list 看谁在跑"],
        )
    notify = None
    if cfg.notify:
        from ..notify import desktop

        notify = desktop
    try:
        result = workflow.run(info, remark=remark, log=_log, config=config,
                              notify=notify, force=False, step=step)
    except workflow.WorkflowError as e:
        final = meta.load_meta(video) or {}
        raise OpsError(
            f"{e}",
            exit_code=1,
            hints=[f"{cmd_prefix()} show {q(video)}",
                   f"修好后重跑：{cmd_prefix()} run {q(video)} --step {step} --apply"],
        ) from e
    skipped = result.get("skipped") if isinstance(result, dict) else None
    if skipped in ("locked",):
        raise OpsError("这一场正被别的进程处理（视频锁被占用）", exit_code=3,
                       reason="conflict")
    if skipped in ("deferred",):
        raise OpsError(
            "这一场还在直播或状态未知，先让录制端处理", exit_code=3,
            reason="conflict",
            hints=["直播结束后再跑"],
        )
    if skipped in ("missing",):
        raise OpsError(f"录播文件不存在：{video}", exit_code=1)
    if skipped == "cleaned":
        raise OpsError(
            "这一场已标 cleaned（清理中间态或已收尾），不能重跑后处理",
            exit_code=1,
            hints=[f"{cmd_prefix()} show {q(video)}",
                   f"{cmd_prefix()} dismiss {q(video)} --apply  # flv 还在时收尾"],
        )
    if skipped in ("needs_manual", "hold"):
        raise OpsError(
            f"这一场被闸门拦住（{skipped}），未执行", exit_code=1,
            hints=_blocker_hints(video, meta.load_meta(video) or {}),
        )
    if skipped in ("not_uploaded", "not_public"):
        raise OpsError(
            f"前置不满足（{skipped}），未执行发布", exit_code=1,
            hints=[f"{cmd_prefix()} run {q(video)} --step upload --apply"],
        )
    final = meta.load_meta(video) or {}
    problem = _publish_problem(result)
    new_hold = bool(final.get("wait_reason")) and (
        final.get("wait_reason") != meta_data.get("wait_reason"))
    if new_hold:
        problem = ((f"{problem}；已暂停：{final['wait_reason']}") if problem
                   else f"运行中挂起：{final['wait_reason']}")
    if problem:
        hints = _blocker_hints(video, final)
        payload = {
            "target": str(video),
            "step": step,
            "stage_before": meta_data.get("stage"),
            "stage": final.get("stage"),
            "analysis_stage": final.get("analysis_stage"),
            "bvid": final.get("bvid"),
            "result": result,
            "skipped": skipped,
            "error": problem,
            "wait_reason": final.get("wait_reason") or "",
            "hints": hints,
        }
        lines = [f"{video}",
                 f"{step} 未完成：{problem}",
                 f"当前 stage={payload['stage'] or '无'}  "
                 f"analysis_stage={payload['analysis_stage'] or '-'}"]
        if final.get("wait_reason"):
            lines.append(f"当前已暂停：{final['wait_reason']}")
        lines.extend(hints)
        return _outcome("run", False, payload, lines, code=1)
    payload = {
        "target": str(video),
        "step": step,
        "stage_before": meta_data.get("stage"),
        "stage": final.get("stage"),
        "analysis_stage": final.get("analysis_stage"),
        "bvid": final.get("bvid"),
        "result": result,
        "skipped": skipped,
    }
    lines = [f"{video}",
             f"已执行 {step}：stage={payload['stage'] or '无'}  "
             f"analysis_stage={payload['analysis_stage'] or '-'}  "
             f"bvid={payload['bvid'] or '-'}"]
    if skipped:
        lines.append(f"结果：跳过（{skipped}）")
    if step == "analysis" and _blocked(meta_data):
        lines.append("分析已完成；人工闸门/hold 保持不变")
    elif final.get("wait_reason"):
        lines.append(f"当前已暂停：{final['wait_reason']}；按 {cmd_prefix()} show 的提示处置")
    return _outcome("run", False, payload, lines)


# ---------- dismiss ----------


def cmd_dismiss(args, cfg):
    video, meta_data = resolve_target(args.target, cfg.record_dir, need_meta=True)
    flv_exists = video.is_file()
    job = _job_info(video, meta_data)
    if job is not None and job["alive"]:
        raise OpsError(
            f"后处理 job 还在跑（pid {job['pid']}），先 ops job kill 或等它结束",
            exit_code=3,
            reason="conflict",
            hints=[f"{cmd_prefix()} job list",
                   f"{cmd_prefix()} job kill {job['pid']} --apply"],
        )
    lock = _lock_state(video, meta.VIDEO_LOCK_SUFFIX) if flv_exists else "free"
    if lock == "held":
        raise OpsError(
            "视频锁正被占用（可能正在录制/后处理），不能收尾",
            exit_code=3,
            reason="conflict",
            hints=[f"{cmd_prefix()} show {q(video)}"],
        )
    deleted = []
    if flv_exists:
        deleted.append(str(video))
    for suffix in (".cover.jpg", ".anchored.txt"):
        path = Path(str(video) + suffix)
        if path.exists():
            deleted.append(str(path))
    work = Path(str(video) + ".work")
    if work.is_dir():
        deleted.append(str(work))
    preserved = [str(Path(str(video) + suffix)) for suffix in
                 (".srt", ".analysis.md", ".toc.txt", ".meta.json")
                 if Path(str(video) + suffix).exists()]
    clear = {name: None for name in (
        "wait_reason", "next_retry_at", "manual_holds", "upload_timeout",
        "upload_need_manual", "article_need_manual", "article_submit_attempted",
        "session_resumable", *publish.ATTEMPT_MARKERS, *article.ATTEMPT_MARKERS,
    ) if meta_data.get(name) is not None}
    dry_run = not args.apply
    stage = meta_data.get("stage")
    if dry_run:
        payload = {
            "target": str(video),
            "would_delete": deleted,
            "preserved": preserved,
            "stage": stage,
            "stage_after": "cleaned",
            "would_clear": sorted(clear),
        }
        lines = [f"{video}", f"dry-run：将标记 stage=cleaned（当前 {stage or '无'}）并删除："]
        lines += [f"  {path}" for path in deleted] or ["  （没有可删文件）"]
        if preserved:
            lines.append("保留：" + ", ".join(preserved))
        lines.append(f"加 --apply 执行：{cmd_prefix()} dismiss {q(video)} --apply")
        return _outcome("dismiss", True, payload, lines)
    fd, locked = meta.try_lock(video)
    if not locked:
        raise OpsError("视频锁正被占用，不能收尾", exit_code=3, reason="conflict")
    removed = []
    try:
        updates = dict(clear)
        if stage != "cleaned":
            updates["stage"] = "cleaned"
        if updates:
            meta.update_meta(video, **updates)
        if video.exists():
            video.unlink()
            removed.append(str(video))
        for suffix in (".cover.jpg", ".anchored.txt"):
            path = Path(str(video) + suffix)
            if path.exists():
                path.unlink()
                removed.append(str(path))
        if work.is_dir():
            shutil.rmtree(work, ignore_errors=True)
            removed.append(str(work))
    finally:
        meta.release_lock(fd)
    payload = {
        "target": str(video),
        "deleted": removed,
        "preserved": preserved,
        "stage": "cleaned",
        "cleared": sorted(clear),
    }
    lines = [f"{video}", "已收尾：stage=cleaned"]
    lines += [f"  删除 {path}" for path in removed] or ["  （没有可删文件）"]
    if preserved:
        lines.append("保留：" + ", ".join(preserved))
    return _outcome("dismiss", False, payload, lines)


# ---------- scan ----------


def cmd_scan_pause(args, cfg):
    root = _root_of(args, cfg)
    sentinel = root / scanner.SCAN_PAUSE_FILE
    dry_run = not args.apply
    already = sentinel.exists()
    if not dry_run and not already:
        sentinel.write_text(f"paused at {time.strftime('%Y-%m-%d %H:%M:%S')}\n",
                            encoding="utf-8")
    lines = [f"扫描暂停哨兵：{sentinel}"]
    if already:
        lines.append("已经是暂停状态")
    elif dry_run:
        lines.append(f"dry-run：会写入哨兵；加 --apply 执行：{cmd_prefix()} scan pause --apply")
    else:
        lines.append("已暂停自动扫描与清理/归档维护")
    return _outcome("scan pause", dry_run, {"target": str(sentinel),
                                           "paused": already or dry_run,
                                           "changed": not already}, lines)


def cmd_scan_resume(args, cfg):
    root = _root_of(args, cfg)
    sentinel = root / scanner.SCAN_PAUSE_FILE
    dry_run = not args.apply
    existed = sentinel.exists()
    if not dry_run and existed:
        sentinel.unlink()
    lines = [f"扫描暂停哨兵：{sentinel}"]
    if not existed:
        lines.append("当前没有暂停")
    elif dry_run:
        lines.append(f"dry-run：会删除哨兵；加 --apply 执行：{cmd_prefix()} scan resume --apply")
    else:
        lines.append("已恢复自动扫描")
    return _outcome("scan resume", dry_run, {"target": str(sentinel),
                                             "paused": existed and dry_run,
                                             "changed": existed}, lines)


def cmd_scan_run(args, cfg):
    root = _root_of(args, cfg)
    if scanner.is_paused(root):
        raise OpsError(
            "扫描已暂停（存在 .scan-paused），先恢复再手动跑",
            exit_code=1,
            hints=[f"{cmd_prefix()} scan resume --apply"],
        )
    dry_run = not args.apply
    post_cfg = workflow.load_config("", cfg.post_config, log=_log)
    if dry_run:
        candidates = [str(p) for p in scanner.iter_candidates(
            str(root), post_cfg, _log, allowed_pairs=None)]
        payload = {"root": str(root), "candidates": candidates}
        lines = [f"扫描 {root}（dry-run）", f"候选 {len(candidates)} 场"]
        lines += [f"  {path}" for path in candidates]
        lines.append(f"加 --apply 执行：{cmd_prefix()} scan run --apply")
        return _outcome("scan run", True, payload, lines)
    notify = None
    if cfg.notify:
        from ..notify import desktop

        notify = desktop
    result = scanner.run_scan(
        str(root), None, _log, notify=notify, post_config_path=cfg.post_config,
        isolated=True, allowed_pairs=None)
    failed = result.get("failed") or []
    lines = [f"扫描 {root}：处理 {len(result.get('done') or [])} 场，"
             f"失败 {len(failed)} 场，跳过 {len(result.get('skipped') or [])} 场"]
    lines += [f"  失败 {item.get('file')}: {item.get('error')}" for item in failed]
    return _outcome("scan run", False, {"root": str(root), "result": result},
                    lines, code=1 if failed else 0)


# ---------- job ----------


def cmd_job_list(args, cfg):
    root = Path(cfg.record_dir).expanduser()
    items = []
    if root.is_dir():
        for video in sorted(root.glob("*.flv")):
            data = meta.load_meta(video) or {}
            job = _job_info(video, data)
            if job is None:
                continue
            items.append({"file": str(video), **job})
    lines = [f"后处理 job：{len(items)} 个"]
    for item in items:
        lines.append(
            f"  {item['file']}  pid={item['pid']} alive={item['alive']} "
            f"stale={item['stale']} parent={item['parent_pid']}")
    return _outcome("job list", True, {"jobs": items}, lines)


def _find_job_meta(pid, root):
    for video in sorted(Path(root).glob("*.flv")):
        data = meta.load_meta(video) or {}
        try:
            if int(data.get("post_job_pid") or 0) == int(pid):
                return video, data
        except (TypeError, ValueError):
            continue
    return None, None


def cmd_job_kill(args, cfg):
    root = Path(cfg.record_dir).expanduser()
    raw = str(args.job)
    if raw.isdigit():
        pid = int(raw)
        video, data = _find_job_meta(pid, root)
        if data is None:
            if not proc.is_post_job_pid(pid):
                raise OpsError(
                    f"pid {pid} 不是 bilirec post job，拒绝结束",
                    exit_code=1,
                )
            data = {"post_job_pid": pid}
            video = None
    else:
        video, data = resolve_target(raw, root, need_meta=True)
        try:
            pid = int(data.get("post_job_pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if not pid:
            raise OpsError(f"这一场没有 post job marker：{video}", exit_code=1,
                           hints=[f"{cmd_prefix()} job list"])
    alive = (_job_alive(data, pid) if video is not None
             else proc.pid_alive(pid) and proc.is_post_job_pid(pid))
    if not alive:
        raise OpsError(
            f"post job pid {pid} 不在运行（或命令行不是 bilirec.post.job），不结束",
            exit_code=1,
            hints=[f"{cmd_prefix()} job list",
                   f"{cmd_prefix()} recover jobs --apply"],
        )
    dry_run = not args.apply
    if dry_run:
        lines = [f"dry-run：将结束 post job pid={pid}"
                 + (f"（{video}）" if video else ""),
                 f"加 --apply 执行：{cmd_prefix()} job kill {pid} --apply"]
        return _outcome("job kill", True,
                        {"pid": pid, "file": str(video) if video else ""}, lines)
    proc.kill_tree(pid)
    dead = session._wait_dead(pid)
    lines = [f"post job pid={pid} " + ("已结束" if dead else "仍未退出")]
    hints = [f"{cmd_prefix()} show {q(video)}"] if video else []
    hints.append(f"{cmd_prefix()} recover jobs --apply")
    return _outcome("job kill", False,
                    {"pid": pid, "file": str(video) if video else "",
                     "killed": dead, "hints": hints},
                    lines, code=0 if dead else 1)
