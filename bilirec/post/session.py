"""未公开旧稿的复播续录：找到可续的最终文件，改回 `.part` 并清掉旧后处理产物。"""

import os
import re
import shutil
import time
from pathlib import Path

from .. import registry
from . import meta as post_meta
from . import proc, state

_ARTIFACT_SUFFIXES = (
    ".meta.json",
    ".meta.json.lock",
    ".srt",
    ".srt.manifest.json",
    ".srt.unusable",
    ".analysis.md",
    ".toc.txt",
    ".anchored.txt",
    ".cover.jpg",
)
_NAME_RE = re.compile(
    r"^(?P<remark>.+)_(?P<room>\d+)_(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}_\d{2}_\d{2})\.flv$"
)


_ARTICLE_SUBMITTED_STAGES = frozenset({
    "article_auditing",
    "article_audit_failed",
    "article_fallback_pending",
    "article_fallback_published",
    "article_rejected",
})


def is_public(video):
    """能不能把新直播续进这个旧文件：公开/已提交边界都算不能续。"""
    data = post_meta.load_meta(video) or {}
    if data.get("public_flipped"):
        return True
    if data.get("public_visible_checked") and data.get("is_only_self") is False:
        return True
    if data.get("public_flip_attempted"):
        # 翻公开请求可能已到 B 站；被杀在请求与回写 public_flipped 之间时，
        # 保守当成已公开，宁可另开新场也不把新内容挂到可能已公开的旧稿上。
        return True
    if data.get("article_id") or data.get("article_published_at"):
        return True
    if data.get("article_submit_attempted"):
        return True
    stage = data.get("stage")
    if not isinstance(stage, str):
        return False
    return stage in _ARTICLE_SUBMITTED_STAGES or stage in state.PUBLIC_VIDEO_STAGES


def _room_finals(record_dir, room, remark=None):
    found = []
    try:
        entries = list(Path(record_dir).iterdir())
    except OSError:
        return found
    for path in entries:
        if not path.is_file():
            continue
        match = _NAME_RE.match(path.name)
        if match is None or match.group("room") != str(room):
            continue
        if remark is not None and match.group("remark") != str(remark):
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        found.append((match.group("stamp"), mtime, path))
    found.sort(key=lambda item: (item[0], item[1], item[2].name))
    return [path for _stamp, _mtime, path in found]


def latest_final(record_dir, room, remark=None):
    finals = _room_finals(record_dir, room, remark=remark)
    return finals[-1] if finals else None


def resumable_final(record_dir, room, remark=None):
    path = latest_final(record_dir, room, remark=remark)
    if path is None:
        return None
    data = post_meta.load_meta(path) or {}
    if not data.get("session_resumable") or is_public(path):
        return None
    return path


def _remove(path, log=None):
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        if log is not None:
            log(f"post: 清理旧后处理产物失败 {path.name}: {e}", "WARN")


def _temp_files(final):
    """这次录制/后处理自己留下的临时文件；不碰其它场次的并发写盘文件。"""
    video = Path(final)
    found = []
    for pattern in (video.name + ".*.tmp",):
        try:
            found.extend(video.parent.glob(pattern))
        except OSError:
            pass
    # ASR 先写 `{stem}.srt` 再 rename 成 `{flv}.srt`；被杀时会留下半截 helper。
    helper = video.with_suffix(".srt")
    if helper.exists():
        found.append(helper)
    return found


def cleanup_temp_artifacts(final, log=None):
    """只清临时/中间文件，保留日志里说明过的有效字幕、分析稿和封面。"""
    video = str(final)
    for path in (Path(video + ".meta.json.lock"),
                 Path(video + ".srt.manifest.json"),
                 Path(video + ".srt.unusable"),
                 Path(video + ".anchored.txt")):
        _remove(path, log)
    for path in _temp_files(video):
        _remove(path, log)
    shutil.rmtree(video + ".work", ignore_errors=True)


def superseded_bvids(data):
    """历史上已作废的私有稿 bvid：新文件上传去重时必须跳过，不能复用旧稿。"""
    prior = data.get("superseded_bvids") or []
    out = [str(v) for v in prior if v] if isinstance(prior, list) else []
    bvid = data.get("bvid")
    if bvid and str(bvid) not in out:
        out.append(str(bvid))
    return out


def reset_post_artifacts(final, log=None):
    video = str(final)
    data = post_meta.load_meta(video) or {}
    bvid = data.get("bvid")
    superseded = superseded_bvids(data)
    for suffix in _ARTIFACT_SUFFIXES:
        if suffix == ".meta.json":
            continue
        _remove(Path(video + suffix), log)
    shutil.rmtree(video + ".work", ignore_errors=True)
    for path in _temp_files(video):
        _remove(path, log)
    meta_path = Path(video + ".meta.json")
    if superseded:
        # 先原子换成只带 superseded_bvids 的新 meta，再删旧产物；中途崩了也不会丢
        # “旧 bvid 不能复用”的事实。新录制封口后 NativeRoom 会继续更新这份 meta。
        try:
            post_meta.save_meta(video, {"superseded_bvids": superseded})
        except Exception as e:
            if log is not None:
                log(f"post: 写旧稿作废记录失败 {type(e).__name__}: {e}", "WARN")
            _remove(meta_path, log)
    else:
        _remove(meta_path, log)
    if bvid and log is not None:
        log(f"post: 旧稿 {bvid} 尚未公开，已放弃本地关联并标为作废；"
            "新稿上传去重会跳过它，如果 B 站留下私有草稿，不需要时请手动删除", "WARN")


def mark_job(video, pid, parent_pid, parent_started_at=None):
    updates = {
        "post_job_pid": int(pid),
        "post_job_parent_pid": int(parent_pid),
        "post_job_started_at": time.time(),
    }
    if parent_started_at is not None:
        updates["post_job_parent_started_at"] = float(parent_started_at)
    post_meta.update_meta(video, **updates)


def clear_job_marker(video):
    post_meta.update_meta(video, post_job_pid=None, post_job_parent_pid=None,
                          post_job_started_at=None)


def cleanup_interrupted_progress(video, log=None, clear_resumable=False):
    """清理被杀 job 的中间态：重置进行中的分析 stage，保留有效产物与 bvid。

    上传/等审核/发布中途被杀时 stage 停在可重试位置；只把 `transcribing` /
    `analyzing` 改成对应失败态，让扫描器能立刻重新捡起，而不是卡满 2 小时。
    """
    data = post_meta.load_meta(video) or {}
    updates = {"post_job_pid": None, "post_job_parent_pid": None,
               "post_job_started_at": None}
    analysis = data.get("analysis_stage")
    if analysis == "transcribing":
        updates["analysis_stage"] = "transcribe_failed"
    elif analysis == "analyzing":
        updates["analysis_stage"] = "analyze_failed"
    if clear_resumable:
        updates["session_resumable"] = False
    post_meta.update_meta(video, **updates)
    cleanup_temp_artifacts(video, log)


def finalize_job(video, *, killed, aborted=False, log=None,
                 preserve_resumable=False):
    """job 退出后的收尾。被杀且未公开、仍有续录标记时保留 marker 交给续录。

    `preserve_resumable=True` 用于 job 因主播在播而主动延期（deferred）：这不是
    完成或失败，旧稿的续录标记要继续留给 worker。
    """
    data = post_meta.load_meta(video) or {}
    public = is_public(video)
    if killed:
        cleanup_temp_artifacts(video, log)
        if public:
            cleanup_interrupted_progress(video, log, clear_resumable=True)
            if log is not None:
                log("post: 被杀时旧视频已公开或已提交，保留旧稿交给扫描器补收尾，不参与续录")
        elif aborted and data.get("session_resumable"):
            # 保留续录标记和 marker，但把“进行中”的分析态落成失败态：
            # 万一这次复播最终没合并（例如等待期间换了场或 daemon 重启），
            # 扫描器下一轮能立刻重试旧稿，不用白等 2 小时超时。
            updates = {}
            if data.get("analysis_stage") == "transcribing":
                updates["analysis_stage"] = "transcribe_failed"
            elif data.get("analysis_stage") == "analyzing":
                updates["analysis_stage"] = "analyze_failed"
            if updates:
                post_meta.update_meta(video, **updates)
            if log is not None:
                log("post: 后处理进程被中止，保留续录标记，等续录或下次启动清理")
        else:
            # 崩溃或被杀的扫描任务：清掉中间态让下一轮能立刻重试；已公开才清续录标记。
            cleanup_interrupted_progress(video, log, clear_resumable=public)
        return
    if data.get("session_resumable") and not public and not preserve_resumable:
        try:
            post_meta.update_meta(video, session_resumable=False)
        except Exception as e:
            if log is not None:
                log(f"post: 清理复播续录标记失败 {type(e).__name__}: {e}", "WARN")
    clear_job_marker(video)


def clear_resumable_markers(record_dir, log=None):
    """daemon 启动时清掉上一进程遗留的续录标记。

    旧后处理由扫描器重新排队；本进程运行期间 hook/扫描器起 job 时会重新标记。
    清理顺带去掉旧版 `session_relive_live_time`，避免重启后继续合并旧稿。
    """
    count = 0
    root = Path(record_dir)
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for path in entries:
        if not path.is_file() or path.suffix != ".flv":
            continue
        try:
            data = post_meta.load_meta(path) or {}
            if not (data.get("session_resumable")
                    or data.get("session_relive_live_time") is not None):
                continue
            post_meta.update_meta(path, session_resumable=False,
                                  session_relive_live_time=None)
            count += 1
        except Exception as e:
            if log is not None:
                log(f"post: 清理 {path.name} 的旧续录标记失败 "
                    f"{type(e).__name__}: {e}", "WARN")
    return count


def _wait_dead(pid, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not proc.pid_alive(pid):
            return True
        time.sleep(0.05)
    return not proc.pid_alive(pid)


def _same_process(pid, expected_started_at, tolerance=60.0):
    """pid 还活着，且启动时间与 marker 对得上（防 PID 复用）。"""
    if not (pid and proc.pid_alive(pid)):
        return False
    if expected_started_at is None:
        return False
    try:
        expected = float(expected_started_at)
    except (TypeError, ValueError):
        return False
    actual = proc.process_started_at(pid)
    return actual is not None and abs(actual - expected) <= tolerance


def _parent_still_owns(data, parent):
    if not parent or not proc.pid_alive(parent):
        return False
    started = data.get("post_job_parent_started_at")
    if started is None:
        return True
    actual = proc.process_started_at(parent)
    if actual is None:
        return True
    try:
        return abs(actual - float(started)) <= 60.0
    except (TypeError, ValueError):
        return True


def _stale_job_marker(path, current):
    data = post_meta.load_meta(path) or {}
    pid = data.get("post_job_pid")
    if not pid:
        return None
    parent = data.get("post_job_parent_pid")
    try:
        pid = int(pid)
        parent = int(parent) if parent else 0
    except (TypeError, ValueError):
        return data, 0, 0
    if pid == current or parent == current:
        return None
    # 父进程还活着且有同一启动时间才算还在跑；父 PID 被复用时按陈旧 marker 清理。
    if parent and _parent_still_owns(data, parent):
        return None
    return data, pid, parent


def _marker_job_alive(data, pid):
    if not (pid and proc.pid_alive(pid) and proc.is_post_job_pid(pid)):
        return False
    # 命令行相同还不够：启动时间对不上说明 PID 已被另一个合法 job 复用，不能误杀。
    return _same_process(pid, data.get("post_job_started_at"))


def _recover_marked_job(path, current, log):
    marker = _stale_job_marker(path, current)
    if marker is None:
        return False
    data, pid, _parent = marker
    if _marker_job_alive(data, pid):
        if log is not None:
            log(f"post: 发现上次遗留的后处理进程 {pid}（{path.name}），直接杀掉")
        proc.kill_tree(pid)
        _wait_dead(pid)
    lock_fd, locked = post_meta.try_lock(path)
    if not locked:
        if log is not None:
            log(f"post: 上次后处理残留 {path.name} 仍被占用，稍后再清理", "WARN")
        return False
    try:
        if not path.is_file():
            return False
        # 拿锁后重新看 marker：worker 可能已抢先接管并清理，不能按旧快照覆盖。
        marker = _stale_job_marker(path, current)
        if marker is None:
            return False
        public = is_public(path)
        cleanup_interrupted_progress(path, log, clear_resumable=public)
        if log is not None:
            log(f"post: 上次后处理被中断，已清理残留并重新排队 {path.name}")
        return True
    finally:
        post_meta.release_lock(lock_fd)


def recover_interrupted_jobs(record_dir, log=None):
    """启动/扫描时收拾上次被直接杀掉的后处理 job。

    只认 marker 的父进程已经不在的 job；当前 daemon 正在跑的不动。父进程死了但
    job 还活着（daemon 被 SIGKILL）就先杀掉整棵进程树，避免孤儿 ASR/pi 继续写文件。
    清理前拿视频锁：worker 若已抢先接管旧稿并解封，这里直接跳过，不会在录制中
    重建/删除 meta 或临时文件。
    """
    current = os.getpid()
    root = Path(record_dir)
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    cleaned = 0
    for path in entries:
        if not path.is_file() or path.suffix != ".flv":
            continue
        try:
            if _recover_marked_job(path, current, log):
                cleaned += 1
        except Exception as e:
            if log is not None:
                log(f"post: 清理 {path.name} 的后处理残留失败 "
                    f"{type(e).__name__}: {e}", "WARN")
    return cleaned


def prepare_continuation(open_s, log=None):
    """把 continuation open 对应的最终文件改回 `.part`；崩溃窗口可重复调用。

    返回 `ready`（可续录）/ `busy`（锁占用）/ `ineligible`（旧稿已公开或后处理
    已结束）/ `missing`（最终文件也不在了）。`ineligible`/`missing` 由 resolver
    清掉这条过期 open 后重新按当前状态判定，不能永远返回 busy/false 卡住开录。
    """
    part = Path(open_s.path)
    final = Path(open_s.out)
    if part.exists():
        reset_post_artifacts(final, log)
        return "ready"
    if not final.exists():
        return "missing"
    data = post_meta.load_meta(final) or {}
    if not data.get("session_resumable") or is_public(final):
        return "ineligible"
    lock_fd, locked = post_meta.try_lock(final)
    if not locked:
        return "busy"
    try:
        if not final.exists():
            return "missing"
        data = post_meta.load_meta(final) or {}
        if not data.get("session_resumable") or is_public(final):
            return "ineligible"
        try:
            os.replace(final, part)
        except OSError:
            return "busy"
        reset_post_artifacts(final, log)
        return "ready"
    finally:
        post_meta.release_lock(lock_fd)


def reopen_resumable(final, record_dir, room, remark, live_time, at, log=None):
    final = Path(final)
    part = Path(str(final) + ".part")
    lock_fd, locked = post_meta.try_lock(final)
    if not locked:
        return "busy"
    try:
        data = post_meta.load_meta(final) or {}
        if not data.get("session_resumable") or is_public(final):
            return None
        if part.exists():
            return "busy"
        registry.record_open(record_dir, room, remark, str(part), at=at,
                             live_time=live_time, continuation=True)
        try:
            os.replace(final, part)
        except OSError as e:
            if log is not None:
                log(f"post: 旧稿改回 .part 失败 {type(e).__name__}: {e}", "WARN")
            return "busy"
        reset_post_artifacts(final, log)
        return str(part)
    finally:
        post_meta.release_lock(lock_fd)
