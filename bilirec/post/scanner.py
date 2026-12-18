"""录制产物扫描：补跑没有被钩子触发的场次，收尾时顺带清理和归档。

录制端每场封口后会直接触发后处理，但进程崩溃、钩子被杀、人工改了 flv 的情况
会留下「文件在、没有 meta 或停在中间 stage」的场次。daemon 里每
scan_interval_seconds 跑一次这个扫描，和 launchd 时代的 `bilirecap` 无参入口等价。
"""

import os
import re
import time
from pathlib import Path

from .. import record
from . import activity, archive, biliapi, cleanup, job, meta, session, state, workflow
from . import config as post_config

# 进程崩在 ASR/分析中途时 analysis_stage 会永久停在「进行中」；超过这个时长就
# 当成那一轮失败了，改成对应的 analysis 失败态交给重试。**只看 analysis_stage**：
# `stage` 归上传/发布链，分析轨不写它（两轨抢写会互相覆盖，见 workflow.py 顶部）。
_IN_PROGRESS_TIMEOUT = 2 * 3600.0
_IN_PROGRESS_EDGE = {"transcribing": "transcribe_failed", "analyzing": "analyze_failed"}
_RETRY_BASE = 300.0
# 本地步骤（ASR、pi）失败多数一分钟内就能好；上传类一次要重传整份文件，
# 退避不能压得太短，否则会把上行打满。
_RETRY_BASE_LOCAL = 60.0
_RETRY_MAX = 3600.0

# 手动暂停扫描：daemon 的扫描线程和 `ops scan run` 每轮先看这个哨兵。
# 它只停自动扫描/维护，不碰正在录制的 worker 和已经起跑的后处理 job。
SCAN_PAUSE_FILE = ".scan-paused"


def is_paused(record_dir):
    return (Path(record_dir) / SCAN_PAUSE_FILE).exists()

_NAME_RE = re.compile(r"^(?P<remark>.+)_(?P<room>\d+)_(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}_\d{2}_\d{2})\.flv$")


def parse_contract_name(path):
    match = _NAME_RE.match(os.path.basename(str(path)))
    if not match:
        return None
    stamp = match.group("stamp").replace("_", ":")
    return {"remark": match.group("remark"), "room": match.group("room"),
            "started": stamp}


def _duration(video):
    try:
        return record.media_duration(str(video)) or 0.0
    except Exception:
        return 0.0


def build_info(path):
    name = parse_contract_name(path)
    if name is None:
        return None
    return {"file": str(path), "room": name["room"], "started": name["started"],
            "duration": _duration(path)}


def _age_hours(path):
    try:
        return (time.time() - os.path.getmtime(path)) / 3600.0
    except OSError:
        return 0.0


def _meta_of(video):
    return meta.load_meta(video) or {}


def _stage_of(video):
    return _meta_of(video).get("stage")


def _updated_age_hours(meta_data):
    raw = meta_data.get("updated_at")
    if not raw:
        return None
    try:
        from datetime import UTC, datetime

        stamp = datetime.fromisoformat(str(raw))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        return (datetime.now(UTC) - stamp).total_seconds() / 3600.0
    except (TypeError, ValueError):
        return None


def _retry_ready(meta_data, now):
    raw = meta_data.get("next_retry_at")
    try:
        return not raw or float(raw) <= now
    except (TypeError, ValueError):
        return True


def _mark_resumable_if_latest(video, record_dir, log):
    """扫描器启动的旧稿也要能响应复播中止：只标该房间最新、尚未公开的最终文件。"""
    try:
        parsed = parse_contract_name(video)
        room = parsed["room"]
        latest = session.latest_final(record_dir, room, remark=parsed["remark"])
        if latest is None or os.path.abspath(str(latest)) != os.path.abspath(str(video)):
            return
        if session.is_public(video):
            return
        if (_meta_of(video) or {}).get("session_resumable"):
            return
        meta.update_meta(video, session_resumable=True)
        log(f"post: {video.name} 标记为复播可续录（扫描器后处理）")
    except Exception as e:
        log(f"post: 标记复播可续录失败 {type(e).__name__}: {e}", "WARN")


def _defer_resumable_live(video, record_dir, log):
    """最新未公开旧稿/带续录标记的稿在播或状态未知时让给录制端。

    这里只延后、不补 `session_resumable`：没有开始过后处理的旧稿在复播时按
    新一场新文件，旧稿等直播结束后再由扫描器补跑，避免把更晚的直播并进旧稿。
    """
    data = _meta_of(video) or {}
    if session.is_public(video):
        return False
    parsed = parse_contract_name(video) or {}
    room = str(parsed.get("room") or "")
    if not room:
        return False
    resumable = bool(data.get("session_resumable"))
    latest = session.latest_final(record_dir, room, remark=parsed.get("remark"))
    is_latest = (latest is not None
                 and os.path.abspath(str(latest)) == os.path.abspath(str(video)))
    if not resumable and not is_latest:
        return False

    if record.room_part_paths(Path(video).parent, room):
        log(f"post: {Path(video).name} 是最新未公开旧稿或可续录稿，"
            "房间正在录制，先不抢", "INFO")
        return True
    try:
        status = biliapi.get_live_status(room)
    except Exception as e:
        log(f"post: {Path(video).name} 是最新未公开旧稿或可续录稿，"
            f"查直播状态失败（{type(e).__name__}），本轮先不抢", "WARN")
        return True
    if (status or {}).get("live_status") == 1:
        log(f"post: {Path(video).name} 是最新未公开旧稿或可续录稿且在播，"
            "留给录制端续录", "INFO")
        return True
    return False


def _recover_stuck(video, meta_data, log):
    """把超时还停在 transcribing/analyzing 的场次改成对应的 analysis 失败态。

    只写 `analysis_stage`：分析轨不写 `stage`（两轨抢写会互相覆盖，且
    transcribing→uploaded 之类的边本来就不该出现在上传/发布链上）。
    """
    analysis_stage = meta_data.get("analysis_stage")
    target = _IN_PROGRESS_EDGE.get(analysis_stage)
    if target is None:
        return
    age = _updated_age_hours(meta_data)
    if age is None or age < _IN_PROGRESS_TIMEOUT / 3600.0:
        return
    log(f"post: {Path(video).name} 分析停在 {analysis_stage} 超过 {age:.1f}h，"
        f"按失败重排", "WARN")
    try:
        meta.update_meta(video, analysis_stage=target)
    except Exception as e:
        log(f"post: 重置 {Path(video).name} 分析状态失败 {type(e).__name__}: {e}",
            "WARN")


def is_candidate(path, config, now=None):
    """能不能作为候选：文件名合契约、已封口、没做完、不是人工闸门、不算太旧。"""
    if path.suffix != ".flv" or path.name.startswith("."):
        return False
    if parse_contract_name(path) is None:
        return False
    if meta.is_corrupt(path):
        # 坏 meta 当空 meta 跑会被 workflow 覆盖（丢 bvid 后重投）；留给人工修复。
        return False
    meta_data = _meta_of(path)
    stage = meta_data.get("stage")
    if stage is not None and not isinstance(stage, str):
        return False
    if meta_data.get("analysis_stage") is not None and not isinstance(
            meta_data.get("analysis_stage"), str):
        return False
    if stage == "cleaned":
        # cleaned 是「先落状态再 unlink」的中间态：flv 还在也只归 cleanup 补删，
        # 放进来会被 workflow 当普通场次重跑（写图外转移、白跑发布链）。
        return False
    if stage in state.DONE_STAGES or state.needs_manual(meta_data):
        return False
    if meta_data.get("analysis_stage") in _IN_PROGRESS_EDGE:
        # 卡在「进行中」的场次超过阈值要能被重新拾起；没超时的不算候选。
        age = _updated_age_hours(meta_data)
        if age is None or age < _IN_PROGRESS_TIMEOUT / 3600.0:
            return False
    if not _retry_ready(meta_data, time.time() if now is None else now):
        # hold（workflow 排的远 next_retry_at）与常规退避都在这里被排除；
        # 只有到期后才会重新成为候选。
        return False
    # 缺省必须读 DEFAULTS：daemon 传 config=None，退回 0（=关闭）会让没有 meta 的
    # 旧 flv 被自动 ASR/分析（花钱）。显式给 0 才表示用户关掉了时效过滤。
    recency_raw = (config or {}).get("candidate_recency_hours")
    if recency_raw is None:
        recency_raw = post_config.DEFAULTS.get("candidate_recency_hours")
    recency = float(recency_raw or 0)
    if stage is None and recency > 0 and _age_hours(path) > recency:
        return False
    return True


def iter_candidates(record_dir, config, log=None, allowed_pairs=None):
    root = Path(record_dir)
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    log = log or (lambda msg, level="INFO": None)
    allowed = ({(str(room), str(remark)) for room, remark in allowed_pairs}
               if allowed_pairs is not None else None)
    files = []
    for path in entries:
        try:
            if not path.is_file() or path.suffix != ".flv":
                continue
            parsed = parse_contract_name(path)
            if parsed is None:
                continue
            if allowed is not None and (parsed["room"], parsed["remark"]) not in allowed:
                continue
            if is_candidate(path, config):
                files.append((path.stat().st_mtime, path.name, path))
        except OSError:
            continue
        except Exception as e:
            log(f"post: 跳过无法检查的候选 {path.name}"
                f"（{type(e).__name__}: {e}）", "WARN")
    files.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in files]


def _maintenance(record_dir, config, log, notify, dry_run, post_config_path=""):
    config = (config if config is not None
              else workflow.load_config("", post_config_path, log=log))
    result = {}
    if config.get("cleanup_enabled", True):
        try:
            result["cleanup"] = cleanup.run_cleanup(record_dir, config, log,
                                                    dry_run=dry_run)
        except Exception as e:
            log(f"post: 清理失败 {type(e).__name__}: {e}", "WARN")
    if config.get("archive_enabled", True):
        try:
            result["archive"] = archive.run_archive(record_dir, config, log,
                                                    dry_run=dry_run)
        except Exception as e:
            log(f"post: 归档失败 {type(e).__name__}: {e}", "WARN")
    return result


def next_wake(record_dir, interval, now=None):
    """下一轮扫描最早什么时候该跑。

    固定 300 秒一轮会把「一分钟就能好」的失败拖成五分钟；有场次排着
    next_retry_at 就按它来，最早 5 秒。
    """
    now = time.time() if now is None else now
    soonest = now + interval
    try:
        videos = list(Path(record_dir).glob("*.flv"))
    except OSError:
        return interval
    for video in videos:
        at = (_meta_of(video) or {}).get("next_retry_at")
        try:
            at = float(at)
        except (TypeError, ValueError):
            continue
        if now < at < soonest:
            soonest = at
    return max(5.0, min(interval, soonest - now))


def _record_failure(video, error, notify, log):
    """失败后指数退避，并只对同一个 stage 提醒一次，避免每 5 分钟弹一次通知。"""
    meta_data = _meta_of(video)
    attempts = int(meta_data.get("attempts") or 0) + 1
    local = str(meta_data.get("analysis_stage") or "").startswith(("transcribe", "analyze"))
    base = _RETRY_BASE_LOCAL if local else _RETRY_BASE
    delay = min(base * (2 ** (attempts - 1)), _RETRY_MAX)
    stage = meta_data.get("stage") or "unknown"
    # 去重要带上分析轨：分析失败时 stage 一直是 pending/uploaded，只按 stage 去重
    # 的话，第二次之后的失败完全静默。
    key = f"{stage}/{meta_data.get('analysis_stage') or ''}"
    fields = {"attempts": attempts, "next_retry_at": time.time() + delay,
              "last_error": f"{type(error).__name__}: {error}"}
    if notify is not None and meta_data.get("failure_notified_for") != key:
        fields["failure_notified_for"] = key
        try:
            notify("后处理失败，需要人工处理", f"{Path(video).name} {error}")
        except Exception:
            pass
    try:
        meta.update_meta(video, **fields)
    except Exception:
        pass
    log(f"post: {Path(video).name} 失败，{delay / 60:.0f} 分钟后重试（第 {attempts} 次）",
        "WARN")


def _record_terminal_failure(video, error, notify, log):
    """不可重试的失败：落长 hold（远 next_retry_at + wait_reason），等人工。

    原来的 `next_retry_at=None` 在 is_candidate 里等于「立刻可跑」，同一份输入会
    每 5 分钟重撞同一面墙。现在排到远未来并写明原因，扫描器不再自动拾起；
    人工修好后用 `ops confirm`/`ops hold clear` 清掉 hold 再 `ops run`；旧的
    `--reprocess`（必要时 `--force`）仍兼容。
    """
    meta_data = _meta_of(video)
    stage = meta_data.get("stage") or "unknown"
    fields = {
        "last_error": f"{type(error).__name__}: {error}",
        "next_retry_at": time.time() + workflow.HOLD_RETRY_SECONDS,
        "wait_reason": f"需要人工处理：{error}",
    }
    if notify is not None and meta_data.get("failure_notified_for") != stage:
        fields["failure_notified_for"] = stage
        try:
            notify("后处理失败（需要人工处理）", f"{Path(video).name} {error}")
        except Exception:
            pass
    try:
        meta.update_meta(video, **fields)
    except Exception:
        pass
    log(f"post: {Path(video).name} 不可重试失败，等人工处理", "ERR")


_RETRYABLE_RESULT_STAGES = frozenset(
    {"article_failed", "article_pending", "article_auditing", "note_failed",
     "transcribe_failed", "analyze_failed", "upload_failed"})


def _record_success(video):
    try:
        meta.update_meta(video, attempts=0, next_retry_at=None, wait_reason=None,
                         failure_notified_for=None, last_error=None)
    except Exception:
        pass


def _has_future_retry(video):
    try:
        return float(_meta_of(video).get("next_retry_at") or 0) > time.time()
    except (TypeError, ValueError):
        return False


def run_scan(record_dir, config, log, notify=None, cancel=None, dry_run=False,
             post_config_path="", isolated=False, allowed_pairs=None):
    """扫一遍目录，顺序处理候选；单个场次失败不拖累后面的。

    config 为 None 时按每场的 remark 读后处理配置（streamer 覆盖段才会生效）。
    `allowed_pairs` 给 daemon 自动扫描用：只处理当前配置里 (room, remark) 的场次，
    已删除/改 remark 的旧稿留给人工，不自动花 ASR 和投稿配额。
    `isolated=True` 时每个候选跑在独立 post job 进程组里（daemon 的生产路径），
    复播/关机可直接 SIGKILL；默认 False 是测试/直接调用的进程内路径。
    """
    done, failed, skipped = [], [], []
    if is_paused(record_dir):
        log(f"post: 扫描已暂停（{Path(record_dir) / SCAN_PAUSE_FILE}），本轮跳过")
        return {"done": [], "failed": [], "skipped": [{"reason": "paused"}],
                "paused": True}
    if not dry_run:
        try:
            session.recover_interrupted_jobs(record_dir, log)
        except Exception as e:
            log(f"post: 清理上次中断的后处理失败 {type(e).__name__}: {e}", "WARN")
    # daemon 传 config=None 是为了让每场按 remark 读 streamer 覆盖；候选筛选仍需
    # 全局配置里的 candidate_recency_hours，不能退回只有 DEFAULTS。
    candidate_config = (config if config is not None else
                        workflow.load_config("", post_config_path, log=log))
    try:
        candidates = iter_candidates(record_dir, candidate_config, log,
                                     allowed_pairs=allowed_pairs)
    except Exception as e:
        log(f"post: 枚举候选失败 {type(e).__name__}: {e}", "ERR")
        candidates = []
    for video in candidates:
        if cancel is not None and cancel.is_set():
            break
        video = Path(video)
        if not video.exists():
            # 候选列表生成后 flv 被 cleanup 删掉：不进 workflow（会抛「文件不存在」），
            # 也不更新 meta（否则给已删文件重建一份非终态 meta，archive 永远拒绝归档）。
            skipped.append({"file": str(video), "reason": "missing"})
            log(f"post: 候选 {video.name} 已不存在（cleanup 删掉了？），跳过", "WARN")
            continue
        try:
            if not dry_run and _defer_resumable_live(video, record_dir, log):
                skipped.append({"file": str(video), "reason": "resumable_live"})
                continue
            info = build_info(video)
            if info is None:
                continue
            # 上面刚为最新未公开/可续录稿查过在播状态（在播/未知已 continue）；把结果
            # 带给 child，避免它再查一次并把状态接口抖动误判成延期。
            info = {**info, "resumable_live_checked": True}
            lock_fd, locked = meta.try_lock(video)
        except Exception as e:
            failed.append({"file": str(video), "error": f"{type(e).__name__}: {e}"})
            log(f"post: {video.name} 预检失败 {type(e).__name__}: {e}，跳过这一场",
                "ERR")
            continue
        if not locked:
            continue
        remark_lock = None
        post_activity = None
        try:
            parsed = parse_contract_name(video)
            if parsed is None:
                continue
            remark = parsed["remark"]
            remark_lock = meta.try_remark_lock(remark)
            if remark_lock is None:
                continue
            log(f"post: 扫描到 {video.name}（stage={_stage_of(video) or 'pending'}）")
            try:
                _recover_stuck(video, _meta_of(video), log)
                room_config = (config if config is not None
                               else workflow.load_config(remark, post_config_path,
                                                         log=log))
                if dry_run:
                    done.append({"file": str(video), "dry_run": True})
                else:
                    _mark_resumable_if_latest(video, record_dir, log)
                    token = activity.CancelToken(cancel)
                    post_activity = activity.register(parsed["room"], str(video), token)
                    if isolated:
                        result = job.run_job(
                            info, remark, room_config, log,
                            notify=notify is not None, lock_held=True,
                            lock_fds=(lock_fd, remark_lock), cancel=token,
                            on_spawn=lambda killer, h=post_activity:
                                activity.set_killer(h, killer))
                        if result.get("error"):
                            raise job.PostJobError(
                                result["error"],
                                retryable=bool(result.get("retryable", True)))
                    else:
                        result = workflow.run(info, remark=remark, log=log,
                                              config=room_config, cancel=token,
                                              notify=notify, lock_held=True)
                    done.append({"file": str(video), "result": result})
                    stage_now = _stage_of(video)
                    skipped_kind = result.get("skipped")
                    # article 结果嵌在 result["publish"] 里（workflow 文章模式），
                    # 只读顶层键会把「正常的等审核」判成失败并覆盖复查排期。
                    published = result.get("publish")
                    if not isinstance(published, dict):
                        published = {}
                    hold = (
                        result.get("pending") or result.get("deferred")
                        or result.get("auditing") or result.get("canceled")
                        or published.get("pending") or published.get("auditing")
                        or published.get("manual") or published.get("canceled")
                        or skipped_kind in ("needs_manual", "locked", "auditing", "missing")
                        or _has_future_retry(video)
                    )
                    # 「等配额」和「等审核回执」是正常等待，不是失败：这两条由
                    # workflow 自己排好 next_retry_at（配额到次日 00:01），扫描器
                    # 再按退避记一次失败会把那个时间覆盖掉。
                    failed_result = (not hold) and (
                        result.get("failed") or stage_now in _RETRYABLE_RESULT_STAGES)
                    if failed_result:
                        _record_failure(video, result.get("error") or stage_now,
                                        notify, log)
                    elif not hold:
                        _record_success(video)
            except Exception as e:
                failed.append({"file": str(video), "error": f"{type(e).__name__}: {e}"})
                log(f"post: {video.name} 处理失败 {type(e).__name__}: {e}", "ERR")
                if getattr(e, "retryable", True):
                    _record_failure(video, e, notify, log)
                else:
                    # 同一份输入重试只会得到同一个结果（业务码拒绝、字段缺失）：
                    # 不排下一轮，但仍要留 last_error 并通知一次，让人看得见。
                    _record_terminal_failure(video, e, notify, log)
        finally:
            if post_activity is not None:
                activity.unregister(post_activity)
            if remark_lock is not None:
                meta.release_remark_lock(remark_lock)
            meta.release_lock(lock_fd)
    maintenance = _maintenance(record_dir, config, log, notify, dry_run,
                               post_config_path)
    return {"done": done, "failed": failed, "skipped": skipped, **maintenance}
