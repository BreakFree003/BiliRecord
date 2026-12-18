"""上传之后的附属内容编排：翻公开 → 合集 → 目录评论 → 笔记 → 字幕 → 完成通知。

每一步做完就写 meta 再往下走：进程中途被杀时，下一轮靠 `note_id` / `toc_hash` /
`season_id` / `note_fallback_url` 这些幂等键补跑，不重复投稿、不重复发评论。
合集与字幕是增强，失败只通知或告警，不把整场挂起。

笔记不在同一轮里长等审核：飞书文档按用户口径（2026-12-05）与笔记同时发布，
审核结果未收敛就落 `note_attached` / `note_pending`，由下一轮扫描复查状态。
"""

import hashlib
import http.client
import json
import time
from pathlib import Path
from urllib.error import HTTPError

from . import biliapi, feishu, meta, state
from .bcc import srt_to_bcc
from .quill import extract_note_body, markdown_to_quill
from .srt_utils import clip_entries_to_duration, find_repetition, parse_srt

NOTE_PUBLIC = 2
# 3 审核不通过 / 4 已锁定 / 6 专栏配额受限：都是「笔记这条载体没了」的终态。
NOTE_REJECTED = frozenset({3, 4, 6})

TOC_PIN_DELAYS = (3, 6, 12)
TITLE_MAX_CHARS = 80
MANUAL_HOLD_SECONDS = 30 * 24 * 3600
ATTEMPT_MARKERS = (
    "public_flip_attempted",
    "public_flip_attempt_at",
    "public_flip_returned",
    "public_flip_notified",
    "note_submitting",
    "note_attempt_at",
    "toc_attempted",
    "toc_attempt_at",
    "note_fallback_comment_attempted",
    "note_fallback_comment_attempt_at",
)


def write_outcome_unknown(exc):
    """写接口抛异常时服务端是否可能已经执行：超时 / 5xx / 响应坏掉才算未知。"""
    if isinstance(exc, HTTPError):
        return not (400 <= exc.code < 500 and exc.code != 408)
    return isinstance(
        exc, (OSError, json.JSONDecodeError, http.client.HTTPException)
    )


def hold_manual(video, reason, notify=None, title="", message="", **extra):
    """未知结果的公开写转人工：长 next_retry_at + wait_reason，同一原因只通知一次。"""
    current = meta.load_meta(video) or {}
    held = list(current.get("manual_holds") or [])
    fresh = reason not in held
    if fresh:
        held.append(reason)
    updates = {
        "wait_reason": reason,
        "next_retry_at": time.time() + MANUAL_HOLD_SECONDS,
        "manual_holds": held,
    }
    updates.update(extra)
    meta.update_meta(video, **updates)
    if notify is not None and title and fresh:
        notify(title, message)


def clear_attempt_markers(video):
    """--force 清理入口：清掉粘性 attempt 标记与人工 hold，让下一轮允许重新尝试。"""
    from . import article

    fields = {name: None for name in ATTEMPT_MARKERS}
    fields.update({name: None for name in article.ATTEMPT_MARKERS})
    fields.update(
        {"wait_reason": None, "next_retry_at": None, "manual_holds": None}
    )
    meta.update_meta(video, **fields)


def build_title(info, remark, config):
    """按 title_format 拼投稿标题；meta 里的房间标题/开播时刻优先于 info。"""
    m = meta.load_meta(info["file"]) or {}
    started = m.get("start_time") or _started_epoch(info)
    stamp = time.localtime(started) if started else time.localtime()
    name = remark or m.get("streamer") or ""
    room_title = m.get("room_title") or name
    template = config.get("title_format") or "{name} {room_title} {date} {time}"
    try:
        title = template.format(
            name=name,
            room_title=room_title,
            date=time.strftime("%Y-%m-%d", stamp),
            time=time.strftime("%H:%M", stamp),
        )
    except (KeyError, IndexError, ValueError):
        title = f"{name} {room_title}".strip()
    return title[:TITLE_MAX_CHARS]


def run_publish(info, remark, config, log, upload, notify=None, cancel=None):
    """跑完上传后的全部附属段，返回本轮结果（调用方只记日志/排障用）。"""
    video = Path(info["file"])
    notify = notify or _ignore

    m = meta.load_meta(video) or {}
    if m.get("stage") in state.DONE_STAGES:
        # 终态但完成通知没发出去（写完 stage 就崩了）：这里补发，不再重跑附属段。
        # 飞书链接评论可能在上次收尾前就失败了：终态入口也要补这一条（幂等键 rpid）。
        # 旧版本可能在目录评论失败时仍落了终态：终态入口按幂等键补一次。
        _resume_toc(video, m, config, log, notify)
        _resume_fallback_comment(video, m, config, log, notify)
        holds = _terminal_holds(video, notify, log)
        _notify_completed(video, m["stage"], notify, log)
        log(f"publish: 已是终态({m['stage']})，跳过 {video.name}")
        out = {"skipped": True, "stage": m["stage"]}
        if holds:
            out["retryable"] = False
            out["hold"] = ",".join(holds)
        return out

    cookies = biliapi.load_cookies(config.get("cookies") or "")
    bvid = upload.get("bvid") or m.get("bvid")
    avid = upload.get("avid") or m.get("avid")
    if not bvid or not avid:
        raise RuntimeError(f"upload 缺少 bvid/avid: {upload}")
    cid = upload.get("cid") or m.get("cid")
    meta.update_meta(
        video,
        bvid=bvid,
        avid=avid,
        cid=cid,
        is_only_self=bool(upload.get("is_only_self")),
    )
    title = build_title(info, remark, config)
    result = {"bvid": bvid, "avid": avid, "cid": cid}
    log(f"publish: 开始 {video.name}（bvid={bvid}）")

    archive = _ensure_public(video, bvid, config, cookies, log, notify, cancel)
    if archive is None:
        log("publish: 稿件还没公开，附属段留到下一轮", "WARN")
        return {**result, "public": False}
    result["public"] = True
    cid = cid or _first_cid(archive)
    if cid and cid != upload.get("cid"):
        meta.update_meta(video, cid=cid)
    if _canceled(cancel):
        return {**result, "canceled": True}

    holds = []
    result["season_id"] = _add_to_season(
        video, avid, cid, title, config, cookies, log, notify
    )
    toc = _publish_toc(video, avid, cookies, log, notify)
    result["toc"] = toc
    _collect_hold(toc, holds)
    note = _publish_note(video, avid, title, cookies, log, notify)
    result.update(note)
    _collect_hold(note, holds)
    _collect_fallback_comment_hold(video, holds)
    result["subtitle_submitted"] = _publish_subtitle(
        video, bvid, cid, archive, cookies, log
    )

    final_stage = note["stage"]
    if toc.get("retryable") is True and final_stage in state.DONE_STAGES:
        # 目录评论这一轮没发成：不能把笔记的终态当成整场收尾，留给下一轮补目录。
        current = (meta.load_meta(video) or {}).get("stage")
        if final_stage == "note_fallback_published":
            final_stage = next(
                (
                    candidate
                    for candidate in ("note_pending", "note_attached")
                    if not current or not state.check_transition(current, candidate)
                ),
                current or "note_pending",
            )
        else:
            final_stage = (
                current
                if current and current not in state.DONE_STAGES
                else "uploaded"
            )
    meta.update_meta(video, stage=final_stage)
    result["stage"] = final_stage
    if holds:
        result["retryable"] = False
        result["hold"] = ",".join(holds)
    log(f"publish: 完成 {video.name}（{final_stage}）")
    _notify_completed(video, final_stage, notify, log)
    return result


def _collect_hold(part, holds):
    if isinstance(part, dict) and part.get("retryable") is False:
        holds.append(part.get("hold") or part.get("error") or "manual")


def _collect_fallback_comment_hold(video, holds):
    fresh = meta.load_meta(video) or {}
    if fresh.get("note_fallback_comment_attempted") and not fresh.get(
        "note_fallback_comment_rpid"
    ):
        holds.append("fallback_comment_attempt_unknown")


def _terminal_holds(video, notify, log):
    holds = []
    fresh = meta.load_meta(video) or {}
    if fresh.get("note_fallback_comment_attempted") and not fresh.get(
        "note_fallback_comment_rpid"
    ):
        holds.append("fallback_comment_attempt_unknown")
    if fresh.get("toc_attempted") and not fresh.get("toc_rpid"):
        hold_manual(
            video,
            "toc_attempt_unknown",
            notify,
            "目录评论需人工确认",
            f"{Path(str(video)).name}\n上一轮目录评论发布结果未知，未自动重发；"
            "请先到评论区确认是否已发出，确认没发后再处理",
        )
        holds.append("toc_attempt_unknown")
        log(f"publish: 目录评论结果未知待人工确认，跳过 {Path(str(video)).name}", "WARN")
    return holds


# ---------- 翻公开 ----------


def _ensure_public(video, bvid, config, cookies, log, notify, cancel):
    """等审核通过并翻公开；返回公开后的 archive info，没等到返回 None。

    视频先以「仅自己可见」提交，审核通过后稿件停在 state=-50，翻公开不需要重新
    审核；审核中（其他 state）交给 upload.wait_until_public 等，等不到就下一轮重试。
    `public_visible=false` 时只认已经公开的稿件，不翻、也不等。
    """
    name = Path(str(video)).name
    info = biliapi.get_archive_info(bvid, cookies)
    if _is_public(info):
        _mark_public(video)
        return info
    if not config.get("public_visible", False):
        log(f"publish: 稿件 {bvid} 不是公开状态且 public_visible=false，附属段跳过")
        _mark_uploaded(video)
        return None

    archive = _archive_of(info)
    wait_notified = []
    if archive.get("state") != -50:
        wait = _wait_until_public()
        if wait is not None:
            fresh = meta.load_meta(video) or {}

            def mark_flip_attempt():
                meta.update_meta(
                    video,
                    public_flip_attempted=True,
                    public_flip_attempt_at=int(time.time()),
                )

            def mark_flip_returned():
                meta.update_meta(video, public_flip_returned=True)

            def wait_notify(title, message):
                wait_notified.append(title)
                notify(title, message)

            try:
                wait(bvid, config, log, cancel=cancel, notify=wait_notify,
                     flip_attempted=bool(fresh.get("public_flip_attempted")),
                     flip_returned=bool(fresh.get("public_flip_returned")),
                     on_flip_attempt=mark_flip_attempt,
                     on_flip_returned=mark_flip_returned)
            except Exception as e:
                log(f"publish: 等待翻公开失败 {type(e).__name__}: {e}", "WARN")
            info = biliapi.get_archive_info(bvid, cookies)
            if _is_public(info):
                _mark_public(video)
                return info
            archive = _archive_of(info)

    if archive.get("state") == -50:
        fresh = meta.load_meta(video) or {}
        if fresh.get("public_flip_attempted") and fresh.get("public_flip_returned"):
            log(f"publish: 稿件 {bvid} 上次翻公开未生效，复查仍未公开，转人工", "WARN")
            hold_manual(
                video,
                "public_flip_ineffective",
                None
                if fresh.get("public_flip_notified") or wait_notified
                else notify,
                "视频仍未公开",
                f"{name}\n上次翻公开未生效，复查仍未公开，请到创作中心确认可见范围；"
                "确认后先跑 `python -m bilirec ops confirm <flv> --apply` 清掉标记，"
                "再跑 `python -m bilirec ops run --step publish <flv> --apply`",
            )
            return None
        meta.update_meta(
            video,
            public_flip_attempted=True,
            public_flip_attempt_at=int(time.time()),
        )
        resp = biliapi.set_video_visibility(bvid, False, cookies)
        meta.update_meta(video, public_flip_returned=True)
        if not resp or resp.get("code") != 0:
            log(f"publish: 翻公开失败: {resp}", "WARN")
            notify("视频仍未公开", f"{name}\n审核已通过但翻公开失败，下一轮自动重试")
            meta.update_meta(video, public_flip_notified=True)
            return None
        info = biliapi.get_archive_info(bvid, cookies)
        if _is_public(info):
            _mark_public(video)
            return info
        archive = _archive_of(info)
        log(f"publish: 翻公开未生效 state={archive.get('state')}", "WARN")
        notify(
            "视频仍未公开",
            f"{name}\n翻公开接口返回成功但复查未生效，请到创作中心确认可见范围",
        )
        meta.update_meta(video, public_flip_notified=True)
        return None

    log(
        f"publish: 稿件还未过审(state={archive.get('state')})，附属段留到下一轮", "WARN"
    )
    return None


def _wait_until_public():
    """延迟导入 upload 模块：它与发布模块并行开发，缺失时退化成只翻 -50。"""
    try:
        from .upload import wait_until_public
    except ImportError:
        return None
    return wait_until_public


def _is_public(info):
    archive = _archive_of(info)
    return archive.get("state") == 0 and not archive.get("is_only_self")


_RESUME_STAGES = frozenset(
    {
        "note_attached",
        "note_pending",
        "note_failed",
        "note_fallback_published",
        "note_rejected",
        "subtitle_failed",
        "season_pending",
        "article_pending",
        "article_auditing",
        "article_audit_failed",
        "article_failed",
        "article_fallback_pending",
        "article_fallback_published",
        "article_rejected",
        "video_rejected",
        "done",
        "cleaned",
    }
)


def _uploaded_update(video):
    current = (meta.load_meta(video) or {}).get("stage")
    if current == "uploaded" or current in _RESUME_STAGES:
        return {}
    return {"stage": "uploaded"}


def _mark_uploaded(video):
    updates = _uploaded_update(video)
    if updates:
        meta.update_meta(video, **updates)


def _mark_public(video):
    meta.update_meta(
        video,
        public_flipped=True,
        is_only_self=False,
        public_flip_attempted=None,
        public_flip_attempt_at=None,
        public_flip_returned=None,
        public_flip_notified=None,
        **_uploaded_update(video),
    )


def _first_cid(archive_info):
    for video in ((archive_info or {}).get("data") or {}).get("videos") or []:
        if isinstance(video, dict) and video.get("cid"):
            return video["cid"]
    return None


# ---------- 合集 ----------


def _add_to_season(video, avid, cid, title, config, cookies, log, notify):
    """加合集。幂等键 meta.season_id；失败只通知，不写 stage、不单独重试。"""
    season_id = str(config.get("season_id") or "")
    if not season_id:
        return None
    name = Path(str(video)).name
    m = meta.load_meta(video) or {}
    if str(m.get("season_id") or "") == season_id:
        log("publish: 已在合集中，跳过")
        return season_id
    try:
        resp = biliapi.list_seasons(cookies)
    except Exception as e:
        log(f"publish: 获取合集列表异常 {type(e).__name__}: {e}", "WARN")
        notify("加入合集失败", f"{name}\n{e}，合集没加上")
        return None
    if resp.get("code") != 0:
        log(f"publish: 获取合集列表失败: {resp}", "WARN")
        notify("加入合集失败", f"{name}\n获取合集列表失败，合集没加上")
        return None
    target = next(
        (
            entry
            for entry in (resp.get("data") or {}).get("seasons") or []
            if str((entry.get("season") or {}).get("id") or "") == season_id
        ),
        None,
    )
    if target is None:
        log(f"publish: 配置的合集不存在 season_id={season_id}", "WARN")
        notify("加入合集失败", f"{name}\nseason_id={season_id} 未找到，请检查配置")
        return None
    sections = (target.get("sections") or {}).get("sections") or []
    if not sections:
        log(f"publish: 合集无小节 season_id={season_id}", "WARN")
        notify("加入合集失败", f"{name}\n合集无小节，请检查 B 站后台")
        return None
    try:
        resp = biliapi.add_episode_to_season(
            sections[0]["id"], avid, cid, title, cookies
        )
    except Exception as e:
        log(f"publish: 加入合集异常 {type(e).__name__}: {e}", "WARN")
        notify("加入合集失败", f"{name}\n{e}，合集没加上")
        return None
    if resp.get("code") not in (0, 20080):
        log(f"publish: 加入合集失败: {resp}", "WARN")
        notify("加入合集失败", f"{name}\n{resp.get('message')}，合集没加上")
        return None
    meta.update_meta(video, season_id=season_id)
    log(f"publish: 已加入合集 {season_id}")
    return season_id


# ---------- 目录评论 ----------


def _publish_toc(video, avid, cookies, log, notify):
    """目录评论：内容指纹没变就不动；变了删旧建新并置顶。"""
    name = Path(str(video)).name
    m = meta.load_meta(video) or {}
    toc = _toc_text(video, m, log)
    if not toc:
        log("publish: 没有目录内容，跳过目录评论", "WARN")
        return {"changed": False}
    toc_hash = hashlib.md5(toc.encode("utf-8")).hexdigest()
    old_rpid = m.get("toc_rpid")
    if old_rpid and m.get("toc_hash") == toc_hash:
        log("publish: 目录评论内容未变化，跳过重建")
        return {"rpid": old_rpid, "changed": False}

    if not old_rpid and m.get("toc_attempted"):
        hold_manual(
            video,
            "toc_attempt_unknown",
            notify,
            "目录评论需人工确认",
            f"{name}\n上一轮目录评论发布结果未知，未自动重发；"
            "请先到评论区确认是否已发出，确认没发后跑 `python -m bilirec ops confirm <flv> --apply` 清掉标记，再跑 `python -m bilirec ops run <flv> --apply`",
        )
        log("publish: 目录评论上一轮结果未知，转人工确认，不自动重发", "WARN")
        return {
            "rpid": None,
            "changed": False,
            "error": "attempt_unknown",
            "retryable": False,
            "hold": "toc_attempt_unknown",
        }

    if old_rpid:
        # 删旧失败还发新的，评论区就会留两条同款目录：本轮宁可不动，下一轮再试。
        try:
            resp = biliapi.reply_del(avid, old_rpid, cookies)
        except Exception as e:
            resp = None
            log(f"publish: 删除旧目录评论异常 {type(e).__name__}: {e}", "WARN")
        if (resp or {}).get("code") != 0:
            log(f"publish: 删除旧目录评论失败: {resp}", "WARN")
            notify(
                "目录评论更新失败",
                f"{name}\n旧目录评论删除失败，本轮没有发新评论（避免评论区重复），"
                "下一轮会重试",
            )
            return {
                "rpid": old_rpid,
                "changed": False,
                "error": "delete_failed",
                "retryable": True,
            }
        log(f"publish: 已删除旧目录评论 {old_rpid}")
        # 先清掉旧指针再发新：发新失败时下一轮只会补发，不会再去删已删的评论。
        meta.update_meta(
            video,
            toc_rpid=None,
            toc_hash=None,
            toc_attempted=None,
            toc_attempt_at=None,
        )

    meta.update_meta(
        video, toc_attempted=True, toc_attempt_at=int(time.time())
    )
    try:
        resp = biliapi.reply_add(avid, toc, cookies)
    except Exception as e:
        if write_outcome_unknown(e):
            log(f"publish: 目录评论发布结果未知 {type(e).__name__}: {e}", "WARN")
            hold_manual(
                video,
                "toc_attempt_unknown",
                notify,
                "目录评论发布失败",
                f"{name}\n目录评论发布结果未知（{type(e).__name__}: {e}），"
                "本轮不自动重发；请先到评论区确认是否已发出，"
                "确认没发后跑 `python -m bilirec ops confirm <flv> --apply` 清掉标记，再跑 `python -m bilirec ops run <flv> --apply`",
            )
            return {
                "rpid": None,
                "changed": True,
                "error": "attempt_unknown",
                "retryable": False,
                "hold": "toc_attempt_unknown",
            }
        meta.update_meta(video, toc_attempted=None, toc_attempt_at=None)
        log(f"publish: 目录评论发布异常 {type(e).__name__}: {e}", "WARN")
        notify("目录评论发布失败", f"{name}\n请手动发目录评论并置顶")
        return {
            "changed": True,
            "rpid": None,
            "error": "publish_failed",
            "retryable": True,
        }
    rpid = (resp.get("data") or {}).get("rpid") if resp else None
    if (resp or {}).get("code") != 0:
        meta.update_meta(video, toc_attempted=None, toc_attempt_at=None)
        log(f"publish: 目录评论失败: {resp}", "WARN")
        notify("目录评论发布失败", f"{name}\n请手动发目录评论并置顶")
        return {
            "changed": True,
            "rpid": None,
            "error": "publish_failed",
            "retryable": True,
        }
    if not rpid:
        log(f"publish: 目录评论返回成功但缺 rpid: {resp}", "WARN")
        hold_manual(
            video,
            "toc_attempt_unknown",
            notify,
            "目录评论发布失败",
            f"{name}\n目录评论接口返回成功但响应缺 rpid，结果未知；"
            "请先到评论区确认是否已发出，确认没发后跑 `python -m bilirec ops confirm <flv> --apply` 清掉标记，再跑 `python -m bilirec ops run <flv> --apply`",
        )
        return {
            "rpid": None,
            "changed": True,
            "error": "attempt_unknown",
            "retryable": False,
            "hold": "toc_attempt_unknown",
        }

    if not _pin_toc(avid, rpid, cookies, log):
        notify("目录评论未置顶", f"{name}\n请手动置顶目录评论")
    # 置顶失败也写 meta：评论本体已发出去，重试会再发一条重复的目录。
    meta.update_meta(
        video,
        toc_rpid=rpid,
        toc_hash=toc_hash,
        toc_attempted=None,
        toc_attempt_at=None,
    )
    log(f"publish: 已发布目录评论 {rpid}")
    return {"rpid": rpid, "changed": True}


def _toc_text(video, m, log=None):
    """目录文本：toc.txt 优先，读不出来就退回 outline。

    toc.txt 是本地文件，读失败（坏编码 / 磁盘错误）不能中断整条发布链：
    这里吞掉异常按「无目录」处理，只留一条 warn。
    """
    path = Path(str(video) + ".toc.txt")
    if path.is_file():
        try:
            toc = path.read_text(encoding="utf-8").rstrip("\n")
        except (OSError, UnicodeDecodeError) as e:
            (log or _ignore)(
                f"publish: 读目录文件失败，按无目录处理 {path.name}: {e}", "WARN"
            )
            toc = ""
        if toc.strip():
            return toc
    outline = m.get("outline") or []
    return "\n".join(
        f"{topic.get('start', '?')} {topic.get('title', '')}" for topic in outline
    ).rstrip("\n")


def _pin_toc(avid, rpid, cookies, log):
    """置顶目录评论。-404 是评论刚发布未生效的最终一致性问题，重试即可。"""
    try:
        resp = biliapi.reply_top(avid, rpid, cookies)
    except Exception as e:
        log(f"publish: 置顶目录评论异常 {type(e).__name__}: {e}", "WARN")
        resp = None
    if resp is not None and resp.get("code") == 0:
        return True
    for delay in TOC_PIN_DELAYS:
        time.sleep(delay)
        try:
            resp = biliapi.reply_top(avid, rpid, cookies)
        except Exception as e:
            log(f"publish: 置顶目录评论重试异常 {type(e).__name__}: {e}", "WARN")
            resp = None
        if resp is not None and resp.get("code") == 0:
            log(f"publish: 置顶目录评论重试成功 {rpid}")
            return True
    log(f"publish: 置顶目录评论失败(重试{len(TOC_PIN_DELAYS)}次): {resp}", "WARN")
    return False


# ---------- 笔记 ----------


def _find_submitted_note(avid, title, cookies, log):
    """note_add 响应丢失后，重投前按标题把已建出来的笔记找回来。

    返回 (note_id, outcome)：outcome ∈ found / absent / ambiguous / unavailable。
    unavailable 是查不出来，本轮不投、下一轮再查；ambiguous 是同标题多篇，转人工。
    """
    try:
        resp = biliapi.get_note_list(avid, cookies)
    except Exception as e:
        log(f"publish: 查已有笔记失败，本轮不重投: {type(e).__name__}: {e}", "WARN")
        return None, "unavailable"
    if (resp or {}).get("code") != 0:
        log(f"publish: 查已有笔记失败 code={(resp or {}).get('code')}，本轮不重投", "WARN")
        return None, "unavailable"
    ids = ((resp or {}).get("data") or {}).get("noteIds") or []
    hits = []
    for note_id in ids:
        try:
            info = biliapi.get_note_info(avid, note_id, cookies)
        except Exception as e:
            log(f"publish: 查笔记详情失败，本轮不重投: {type(e).__name__}: {e}", "WARN")
            return None, "unavailable"
        if (info or {}).get("code") != 0:
            log(f"publish: 查笔记详情失败 code={(info or {}).get('code')}，本轮不重投",
                "WARN")
            return None, "unavailable"
        data = (info or {}).get("data") or {}
        if str(data.get("title") or "").strip() == str(title).strip():
            hits.append(note_id)
    if len(hits) == 1:
        return hits[0], "found"
    if len(hits) > 1:
        log(f"publish: 稿件下有 {len(hits)} 篇同标题笔记，无法确认哪篇是本场的，"
            "本轮不重投", "WARN")
        return None, "ambiguous"
    return None, "absent"


def _submit_note(video, avid, title, md_path, m, cookies, log, notify):
    """调 note_add；返回 ((note_id, status, reason, submitted), None) 或 (None, 早退结果)。"""
    md_text = md_path.read_text(encoding="utf-8", errors="replace")
    # 先按 B 站 20000 字硬上限缩减再转 delta，否则整篇 79501 发不出去。
    md_text = _fit_note_body(md_text)
    outline = m.get("outline") or []
    summary = f"{len(outline)} 个话题深度梳理" if outline else ""
    delta = markdown_to_quill(extract_note_body(md_text))
    # note_add 没有幂等键：请求发出前先落粘性提交标记，重入时一律先找回。
    meta.update_meta(
        video, note_submitting=True, note_attempt_at=int(time.time())
    )
    try:
        resp = biliapi.note_add(
            avid, title, summary, delta, cookies, auto_comment=1, publish=1
        )
    except Exception as e:
        reason = f"{type(e).__name__}: {e}"
        if write_outcome_unknown(e):
            # 网络异常/超时：服务端到底收没收到不知道，不能当终态发兜底，
            # 也不能把「没发成」写成 note_fallback_published；落 note_failed 重试。
            log(f"publish: 笔记发布网络异常，等下一轮重试: {reason}", "WARN")
            meta.update_meta(video, stage="note_failed", note_error=reason)
            return None, {
                "note_id": None,
                "note_status": None,
                "note_fallback_url": m.get("note_fallback_url") or "",
                "stage": "note_failed",
                "retryable": True,
            }
        # 确定性 HTTP 4xx 与业务码同口径：清标记后按「笔记这条载体没了」走飞书兜底。
        meta.update_meta(video, note_submitting=None, note_attempt_at=None)
        log(f"publish: 笔记发布失败: {reason}", "WARN")
        return (None, None, reason, False), None
    if resp is None:
        message = "笔记接口无响应"
        log(f"publish: 笔记发布网络异常，等下一轮重试: {message}", "WARN")
        meta.update_meta(video, stage="note_failed", note_error=message)
        return None, {
            "note_id": None,
            "note_status": None,
            "note_fallback_url": m.get("note_fallback_url") or "",
            "stage": "note_failed",
            "retryable": True,
        }
    if resp.get("code") == 0:
        note_id = (resp.get("data") or {}).get("note_id")
        if not note_id:
            message = "笔记接口返回成功但缺 note_id，结果未知，已转人工，不自动重投"
            hold_manual(
                video,
                "note_missing_id",
                notify,
                "笔记需人工确认",
                f"{Path(str(video)).name}\n{message}\n"
                "请到创作中心确认笔记是否已发出：已发出用 `python -m bilirec ops state set <flv> note_id=<id> --apply` 填回，"
                "没发出用 `python -m bilirec ops confirm <flv> --apply` 清掉标记后重跑",
                stage="note_failed",
                note_error=message,
            )
            log(f"publish: {message}", "WARN")
            return None, {
                "note_id": None,
                "note_status": None,
                "note_fallback_url": m.get("note_fallback_url") or "",
                "stage": "note_failed",
                "error": message,
                "retryable": False,
                "hold": "note_missing_id",
            }
        # 立刻落盘 note_id 并清标记：窗口内中断后下一轮只查询不重投（79508 事故）。
        meta.update_meta(
            video,
            note_id=note_id,
            stage="note_attached",
            note_submitting=None,
            note_attempt_at=None,
        )
        log(f"publish: 笔记已提交 {note_id}")
        status, reason = _query_note_status(avid, note_id, cookies, log)
        return (note_id, status, reason, True), None
    # 业务码（79501 字数 / 79508 残留等）是确定结果，清标记后按「载体没了」走兜底。
    meta.update_meta(video, note_submitting=None, note_attempt_at=None)
    reason = resp.get("message") or str(resp)
    log(f"publish: 笔记发布失败: {reason}", "WARN")
    return (None, None, reason, False), None


def _publish_note(video, avid, title, cookies, log, notify):
    """笔记 + 飞书文档双载体：返回本轮应落的 stage 与结果字段。"""
    m = meta.load_meta(video) or {}
    md_path = Path(m.get("analysis_md_path") or (str(video) + ".analysis.md"))
    note_id = m.get("note_id")
    status = None
    reason = ""
    submitted = False
    stage_before = m.get("stage")
    prior_note = stage_before in ("note_attached", "note_pending", "note_failed") or bool(
        m.get("note_submitting") or m.get("note_attempt_at")
    )
    no_md = {
        "note_id": None,
        "note_status": None,
        "note_fallback_url": m.get("note_fallback_url") or "",
        "stage": "done",
    }

    if note_id:
        status, reason = _query_note_status(avid, note_id, cookies, log)
        if status is None and m.get("note_pub_status") == NOTE_PUBLIC:
            # 公开是既成事实，查询抖动不该把它降级成兜底终态。
            status = NOTE_PUBLIC
    elif not prior_note and not md_path.is_file():
        # 没有分析正文就没有笔记可发：转录关闭时这是正常状态，按「这条载体没做」
        # 处理，落到终态，别排成 note_pending 让扫描器每轮空转。
        log(f"publish: 没有 {md_path.name}，跳过笔记正文")
        return no_md
    else:
        # note_add 没有幂等键：只要 note_id 缺失且 stage 非终态，重入一律先找回，
        # 不能只在 note_failed 时找（崩溃窗口里 stage 可能仍停在 uploaded）。
        found, outcome = _find_submitted_note(avid, title, cookies, log)
        if found:
            note_id = found
            submitted = True
            meta.update_meta(
                video,
                note_id=note_id,
                stage="note_attached",
                note_submitting=None,
                note_attempt_at=None,
            )
            log(f"publish: 找回上次已提交的笔记 {note_id}，不重投")
            status, reason = _query_note_status(avid, note_id, cookies, log)
        elif outcome == "ambiguous":
            message = "稿件下有多篇同标题笔记，无法确认哪篇是本场的，已转人工，不自动重投"
            hold_manual(
                video,
                "note_ambiguous",
                notify,
                "笔记需人工确认",
                f"{Path(str(video)).name}\n{message}\n"
                "请到创作中心确认后：填回 `python -m bilirec ops state set <flv> note_id=<id> --apply`，"
                "或清理重复笔记后 `python -m bilirec ops confirm <flv> --apply` 再重跑",
                stage="note_failed",
                note_error=message,
            )
            log(f"publish: {message}", "WARN")
            return {
                "note_id": None,
                "note_status": None,
                "note_fallback_url": m.get("note_fallback_url") or "",
                "stage": "note_failed",
                "error": message,
                "retryable": False,
                "hold": "note_ambiguous",
            }
        elif outcome == "unavailable":
            message = "查已有笔记失败，本轮不重投"
            meta.update_meta(video, stage="note_failed", note_error=message)
            return {
                "note_id": None,
                "note_status": None,
                "note_fallback_url": m.get("note_fallback_url") or "",
                "stage": "note_failed",
                "retryable": True,
            }
        elif stage_before in ("note_attached", "note_pending"):
            # 老 meta 停在「笔记已附着/待确认」却查不到匹配笔记：没有幂等键，
            # 重投只会多一篇（79508 残留笔记）。这里只做超时升级，让人看到该看什么。
            _escalate_stale_note(video, m, log, notify)
        elif not md_path.is_file():
            log(f"publish: 没有 {md_path.name}，跳过笔记正文")
            return no_md
        else:
            state, early = _submit_note(
                video, avid, title, md_path, m, cookies, log, notify
            )
            if early is not None:
                return early
            note_id, status, reason, submitted = state

    fallback_url = m.get("note_fallback_url")
    # 用户口径（2026-12-05）：笔记一提交就把飞书文档和链接评论一起放出去，
    # 不等审核结果；已确认公开的老场次不再补这份副本。
    if fallback_url and not m.get("note_fallback_comment_rpid") and status != NOTE_PUBLIC:
        # 文档已在、评论没发成：下一轮只补这条评论（幂等键 rpid），不重发文档。
        _add_fallback_comment(video, avid, fallback_url, cookies, log, notify)
    elif (submitted or status != NOTE_PUBLIC) and not fallback_url:
        fallback_url = _publish_note_fallback(
            video, avid, md_path, title, cookies, log, notify
        )

    if status == NOTE_PUBLIC:
        stage = "done"
    elif status in NOTE_REJECTED or not note_id:
        # 笔记压根没建成和「明确没过审」同一处置：B 站侧不再投递，飞书就是载体。
        stage = "note_fallback_published" if fallback_url else "note_pending"
    elif fallback_url:
        # 未收敛：飞书已发，下一轮复查笔记状态即可，B 站侧不重投。
        stage = "note_attached"
    else:
        stage = "note_pending"

    if status is not None:
        meta.update_meta(video, note_pub_status=status)
    if reason and status != NOTE_PUBLIC:
        meta.update_meta(video, note_pub_reason=reason[:500])
    if stage == "done":
        log("publish: 笔记已公开")
    elif stage == "note_fallback_published":
        log(f"publish: 笔记未公开，全文见飞书文档 {fallback_url}")
    elif stage == "note_attached":
        log("publish: 笔记审核中，下一轮复查状态", "WARN")
    else:
        log("publish: 笔记与飞书文档都还没确认，下一轮重试", "WARN")
    return {
        "note_id": note_id,
        "note_status": status,
        "note_fallback_url": fallback_url,
        "stage": stage,
    }


def _publish_note_fallback(video, avid, md_path, title, cookies, log, notify):
    """把 analysis.md 发成飞书文档，链接贴到视频评论区；返回文档链接或 ""。"""
    if not md_path.is_file():
        log(f"publish: 找不到 {md_path.name}，飞书兜底跳过", "WARN")
        return ""
    try:
        result = feishu.publish_markdown(
            md_path, title=title or None, trim_header=True
        )
    except Exception as e:
        # 飞书脚本是外部进程：异常只通知，不能把整条发布链掀翻。
        message = f"{type(e).__name__}: {e}"
        log(f"publish: 飞书文档发布异常: {message}", "WARN")
        meta.update_meta(video, note_fallback_failed=True)
        notify("飞书兜底没发成", f"{Path(str(video)).name}\n{message}\n下一轮自动重试")
        return ""
    if not result.ok:
        meta.update_meta(video, note_fallback_failed=True)
        log(f"publish: 飞书文档发布失败: {result.error}", "WARN")
        return ""
    if result.warning:
        log(f"publish: 飞书文档已建但有小问题: {result.warning}", "WARN")
    if result.public is False:
        log(f"publish: 飞书文档没设成公开链接 {result.url}", "WARN")
        notify(
            "飞书文档未公开",
            f"{Path(str(video)).name}\n链接外人打不开，"
            f"去飞书文档的分享设置里打开外部分享\n{result.url}",
        )
    # 先落盘链接再发评论：评论失败也只补评论，不会重发第二篇文档。
    meta.update_meta(video, note_fallback_url=result.url, note_fallback_failed=False)
    _add_fallback_comment(video, avid, result.url, cookies, log, notify)
    return result.url


def _add_fallback_comment(video, avid, url, cookies, log, notify):
    """把飞书链接发进评论区；返回 rpid（失败或待人工 None）。

    评论本身没有幂等键：rpid 是幂等键，attempt 标记保证结果未知时不自动重发。
    """
    if not avid:
        return None
    name = Path(str(video)).name
    m = meta.load_meta(video) or {}
    if m.get("note_fallback_comment_rpid"):
        return m["note_fallback_comment_rpid"]
    if m.get("note_fallback_comment_attempted"):
        hold_manual(
            video,
            "fallback_comment_attempt_unknown",
            notify,
            "飞书链接需人工确认",
            f"{name}\n上一轮链接评论发布结果未知，未自动重发；"
            "请先到评论区确认是否已发出，确认没发后跑 `python -m bilirec ops confirm <flv> --apply` 清掉标记，再跑 `python -m bilirec ops run <flv> --apply`",
        )
        log("publish: 飞书链接评论上一轮结果未知，转人工确认，不自动重发", "WARN")
        return None
    meta.update_meta(
        video,
        note_fallback_comment_attempted=True,
        note_fallback_comment_attempt_at=int(time.time()),
    )
    try:
        resp = biliapi.reply_add(avid, url, cookies)
    except Exception as e:
        log(f"publish: 飞书链接评论异常 {type(e).__name__}: {e}", "WARN")
        if write_outcome_unknown(e):
            hold_manual(
                video,
                "fallback_comment_attempt_unknown",
                notify,
                "飞书链接需手动贴",
                f"{name}\n文档已发布: {url}\n评论区自动发链接结果未知"
                f"（{type(e).__name__}: {e}），请先到评论区确认是否已发出；"
                "确认没发后跑 `python -m bilirec ops confirm <flv> --apply` 清掉标记，再跑 `python -m bilirec ops run <flv> --apply`",
            )
            return None
        resp = None
    data = (resp or {}).get("data") or {}
    rpid = data.get("rpid") if (resp or {}).get("code") == 0 else None
    if rpid:
        meta.update_meta(
            video,
            note_fallback_comment_rpid=rpid,
            note_fallback_comment_attempted=None,
            note_fallback_comment_attempt_at=None,
        )
        log(f"publish: 飞书链接已发评论 {url}")
        return rpid
    if resp is not None and (resp or {}).get("code") == 0:
        log(f"publish: 飞书链接评论返回成功但缺 rpid: {resp}", "WARN")
        hold_manual(
            video,
            "fallback_comment_attempt_unknown",
            notify,
            "飞书链接需手动贴",
            f"{name}\n文档已发布: {url}\n"
            "评论区自动发链接返回成功但缺 rpid，结果未知；"
            "请先到评论区确认是否已发出，确认没发后跑 `python -m bilirec ops confirm <flv> --apply` 清掉标记，再跑 `python -m bilirec ops run <flv> --apply`",
        )
        return None
    meta.update_meta(
        video,
        note_fallback_comment_attempted=None,
        note_fallback_comment_attempt_at=None,
    )
    log(f"publish: 飞书链接评论失败(文档本身已发布): {resp}", "WARN")
    fresh = meta.load_meta(video) or {}
    if not fresh.get("note_fallback_comment_notified"):
        notify(
            "飞书链接需手动贴",
            f"{name}\n文档已发布: {url}\n"
            "评论区自动发链接失败，下一轮会自动补发；也可以现在手动补一条",
        )
        meta.update_meta(video, note_fallback_comment_notified=True)
    return None


def _resume_toc(video, m, config, log, notify):
    """终态入口补发未完成的目录评论：已有 rpid 且内容没变时不重复发。"""
    avid = m.get("avid")
    if not avid or not m.get("bvid"):
        return
    toc = _toc_text(video, m, log)
    if not toc:
        return
    toc_hash = hashlib.md5(toc.encode("utf-8")).hexdigest()
    if m.get("toc_rpid") and m.get("toc_hash") == toc_hash:
        return
    if m.get("toc_attempted") and not m.get("toc_rpid"):
        return
    try:
        cookies = biliapi.load_cookies(config.get("cookies") or "")
    except Exception as e:
        log(f"publish: 补发目录评论读 cookies 失败 {type(e).__name__}: {e}", "WARN")
        return
    _publish_toc(video, avid, cookies, log, notify)


def _resume_fallback_comment(video, m, config, log, notify):
    """终态入口的兜底评论补发：url 已在、rpid 缺失时只补这一条。"""
    url = m.get("note_fallback_url")
    avid = m.get("avid")
    if not url or m.get("note_fallback_comment_rpid") or not avid:
        return
    try:
        cookies = biliapi.load_cookies(config.get("cookies") or "")
    except Exception as e:
        log(f"publish: 补发兜底评论读 cookies 失败 {type(e).__name__}: {e}", "WARN")
        return
    _add_fallback_comment(video, avid, url, cookies, log, notify)


NOTE_PENDING_TIMEOUT = 30 * 60


def _escalate_stale_note(video, m, log, notify):
    """note_attached / note_pending 卡太久且始终没有 note_id：降级成 note_pending 并通知一次。

    没有 note_id 就没法复查审核，也没法安全重投（会多一篇）。一直挂着只会让
    `--status` 显示「处理中」，用户看不到需要动手的那一面。
    """
    now = int(time.time())
    try:
        since = int(m.get("note_pending_since"))
    except (TypeError, ValueError):
        since = None
    if since is None:
        meta.update_meta(video, note_pending_since=now)
        return
    if now - since <= NOTE_PENDING_TIMEOUT:
        return
    if m.get("stage") != "note_pending":
        meta.update_meta(video, stage="note_pending")
        log(
            f"publish: 笔记挂了 {(now - since) // 60} 分钟还没有 note_id，降级成 note_pending",
            "WARN",
        )
    if not m.get("note_pending_notified"):
        notify(
            "笔记状态待人工确认",
            f"{Path(str(video)).name}\n"
            f"笔记提交后 {(now - since) // 60} 分钟仍没有 note_id，无法复查审核；"
            "已按「未确认公开」处理，全文走飞书文档，请到创作中心确认笔记是否真的发出去了",
        )
        meta.update_meta(video, note_pending_notified=True)


def _query_note_status(avid, note_id, cookies, log):
    try:
        resp = biliapi.get_note_info(avid, note_id, cookies)
    except Exception as e:
        log(f"publish: 查询笔记状态失败 {type(e).__name__}: {e}", "WARN")
        return None, ""
    data = (resp or {}).get("data") or {}
    return data.get("pub_status"), data.get("pub_reason") or ""


# ---------- 字幕 ----------


def _publish_subtitle(video, bvid, cid, archive, cookies, log):
    """上传字幕；任何失败只告警（字幕是增强不是投稿前提）。"""
    srt_path = Path(str(video) + ".srt")
    m = meta.load_meta(video) or {}
    if not srt_path.is_file():
        log("publish: 没有字幕文件，跳过字幕上传", "WARN")
        return False
    if not cid:
        log("publish: 拿不到 cid，跳过字幕上传", "WARN")
        return False
    try:
        digest = hashlib.sha256(srt_path.read_bytes()).hexdigest()
    except OSError as e:
        log(f"publish: 读字幕文件失败 {type(e).__name__}: {e}", "WARN")
        return False
    if m.get("subtitle_submitted") and m.get("subtitle_srt_sha256") == digest:
        # 上一轮已经提交成功、字幕文件也没改：重跑发布链不该再传一遍。
        log("publish: 字幕已提交且文件未变，跳过上传")
        return True
    try:
        entries = parse_srt(srt_path)
    except Exception as e:
        log(f"publish: 读字幕失败 {type(e).__name__}: {e}", "WARN")
        meta.update_meta(video, subtitle_submitted=False)
        return False
    caps = _duration_caps(video, archive)
    if caps:
        before = len(entries)
        entries = clip_entries_to_duration(entries, min(caps))
        if len(entries) < before:
            log(
                f"publish: 字幕裁剪 {before - len(entries)} 条超出视频时长"
                f"({min(caps):.0f}s)，已丢弃",
                "WARN",
            )
    bad = find_repetition(entries)
    if bad is not None:
        idx, sample = bad
        log(
            f"publish: 字幕疑似 ASR 重复循环(第 {idx} 条): {sample[:60]}，跳过上传",
            "WARN",
        )
        meta.update_meta(video, subtitle_submitted=False)
        return False
    if not entries:
        log("publish: 字幕裁剪后为空，跳过上传", "WARN")
        return False
    payload = json.dumps(srt_to_bcc(entries), ensure_ascii=False)
    try:
        resp = biliapi.subtitle_save(
            bvid, cid, payload, cookies, aid=_archive_of(archive).get("aid")
        )
    except Exception as e:
        log(f"publish: 字幕上传异常(不阻断) {type(e).__name__}: {e}", "WARN")
        meta.update_meta(video, subtitle_submitted=False)
        return False
    if (resp or {}).get("code") == 0:
        meta.update_meta(video, subtitle_submitted=True, subtitle_srt_sha256=digest)
        log("publish: 字幕已提交")
        return True
    log(f"publish: 字幕上传失败(不阻断): {resp}", "WARN")
    meta.update_meta(video, subtitle_submitted=False)
    return False


def _duration_caps(video, archive_info):
    """B 站时长与本地时长取小值：79014 因「字幕时间点超过视频时间长度」整份退回。"""
    m = meta.load_meta(video) or {}
    caps = []
    for value in (_archive_of(archive_info).get("duration"), m.get("duration_sec")):
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            continue
        if seconds > 0:
            caps.append(seconds)
    return caps


# ---------- 完成通知 ----------


def _notify_completed(video, stage, notify, log):
    """终态通知：只在真正收尾的 stage 发，每场只发一次（completed_notified）。"""
    if stage not in state.DONE_STAGES:
        return
    m = meta.load_meta(video) or {}
    if m.get("completed_notified"):
        return
    name = Path(str(video)).name
    if stage == "done":
        message = f"{name}\n已上传并发布"
        if m.get("note_fallback_failed") and not m.get("note_fallback_url"):
            message += "\n飞书文档没发出去（B 站笔记已过审，全文在笔记里）"
    else:
        message = (
            f"{name}\n已上传，笔记未公开，全文见飞书文档(链接已发评论)\n"
            f"{m.get('note_fallback_url') or ''}"
        )
    notify("录播处理完成", message)
    meta.update_meta(video, completed_notified=True)
    log(f"publish: 已发完成通知（{stage}）")


# ---------- 小工具 ----------


def _archive_of(info):
    return ((info or {}).get("data") or {}).get("archive") or {}


def _started_epoch(info):
    raw = info.get("started") or ""
    if not raw:
        return 0
    try:
        return int(time.mktime(time.strptime(raw, "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return 0


def _canceled(cancel):
    return cancel is not None and cancel.is_set()


def _ignore(title, message):
    return None


NOTE_BODY_MAX_CHARS = 20000


def _fit_note_body(md, max_chars=NOTE_BODY_MAX_CHARS):
    """B 站笔记正文硬上限 20000 字（79501「最多输入20000字」）：超限时整体缩减。

    不是截掉尾部话题——那样最后几节会被整章掏空。做法是先给每个话题留
    「标题 + 核心观点」，剩余预算再轮转补论据行（每轮每话题一条），保证
    所有话题都还有关键内容。长度口径按提交给 B 站的 delta 文本计（UTF-16
    码元，与前端 JS .length 一致），用去符号的粗估会低估、照样触发 79501。
    """
    lines = md.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("## ")), None)
    if start is None:
        return md
    end = len(lines)
    while end > start and not lines[end - 1].strip():
        end -= 1
    if end > start and lines[end - 1].strip() == "---":
        end -= 1
    blocks = []
    title, body_lines = None, []
    for line in lines[start:end]:
        if line.startswith("## "):
            if title is not None:
                blocks.append((title, body_lines))
            title, body_lines = line, []
        else:
            body_lines.append(line)
    if title is not None:
        blocks.append((title, body_lines))
    if not blocks:
        return md

    def delta_len(text):
        total = sum(
            len(item.get("insert", "").encode("utf-16-le")) // 2
            for item in markdown_to_quill(text)
        )
        return total or 1

    def split_block(body_lines):
        core, detail = [], []
        for line in body_lines:
            if line.startswith("**核心观点**"):
                core.append(line)
            else:
                detail.append(line)
        return core, detail

    plan = []
    total = 0
    truncated = False
    for title, body_lines in blocks:
        core, detail = split_block(body_lines)
        if delta_len("\n".join([title] + core)) <= max_chars - total:
            plan.append((title, core, detail, True))
            total += delta_len("\n".join([title] + core))
            continue
        if total + delta_len(title) > max_chars:
            truncated = True
            break
        plan.append((title, core, detail, False))
        total += delta_len(title)
        truncated = True

    kept = [0] * len(plan)
    while total < max_chars:
        progressed = False
        for i, (_, _, detail, _) in enumerate(plan):
            while kept[i] < len(detail):
                line_len = delta_len(detail[kept[i]])
                if line_len > max_chars - total:
                    truncated = True
                    break
                total += line_len
                kept[i] += 1
                progressed = True
        if not progressed:
            break
    if not truncated and all(kept[i] >= len(plan[i][2]) for i in range(len(plan))):
        return md

    out_lines = []
    for i, (title, core, detail, has_core) in enumerate(plan):
        out_lines.append(title)
        if has_core:
            out_lines.extend(core)
        out_lines.extend(detail[: kept[i]])
    return "\n".join(lines[:start] + out_lines + lines[end:])
