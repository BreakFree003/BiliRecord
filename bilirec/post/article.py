"""article 模式：视频不传，把 analysis.md 发布成 B 站独立专栏文章。

单轮只做一次审核扫描（不睡到次日、也不死等 30 分钟）：没拿到回执就留在
`article_auditing`，由扫描器下一轮复查；没过审就换载体（飞书文档 + 动态），
不重投文章——退回/锁定是终态，重投只会白耗当日配额。
"""

import hashlib
import time
from pathlib import Path

from . import biliapi, feishu, meta, state
from .publish import build_title, hold_manual, write_outcome_unknown
from .quill import extract_note_body, md_to_article_paragraphs

# 2026-12-09 实测：标题超过 40 字回 20027，按 UTF-16 码元计（与前端 JS 同口径）。
ARTICLE_TITLE_MAX_CHARS = 40
ATTEMPT_MARKERS = (
    "article_fallback_dyn_attempted",
    "article_fallback_dyn_attempt_at",
)
# 审核回执的收敛上限：投出去 24 小时还没等到站内消息，就按「回执丢了」发兜底。
# 没有这个上限的话，article_auditing 会一直被扫描器当可重试态拾起，
# 每小时打一次审核接口，永远不收敛（也不通知人）。
ARTICLE_AUDIT_TIMEOUT_SECONDS = 24 * 3600.0


def _next_quota_reset():
    """下一次配额重置的时刻（本地时区 00:01）的 epoch 秒。

    00:00 到 00:01 之间这轮的「下一次」就是当天 00:01；直接 +1 天会白等一天。
    """
    from datetime import datetime, timedelta

    now = datetime.now()
    reset = now.replace(hour=0, minute=1, second=0, microsecond=0)
    while reset <= now:
        reset = (reset + timedelta(days=1)).replace(hour=0, minute=1, second=0,
                                                   microsecond=0)
    return reset.timestamp()


def run_article(info, remark, config, log, notify=None, cancel=None):
    """跑一次 article 模式：返回 pending / auditing / done / fallback / failed。"""
    video = Path(info["file"])
    notify = notify or (lambda title, message: None)

    m = meta.load_meta(video) or {}
    if not m.get("article_id") and (
        m.get("article_need_manual") or m.get("stage") == "article_audit_failed"
    ):
        # 上一轮已经提交过、拿不到 dyn_rid：再跑就是第二篇。入口直接跳过，
        # 等人工去创作中心确认（状态机会把 article_audit_failed 当可重试）。
        log(
            f"article: 需要人工确认（article_need_manual / article_audit_failed），"
            f"跳过重发 {video.name}",
            "WARN",
        )
        return {"skipped": "need_manual", "stage": m.get("stage")}
    if m.get("stage") in state.DONE_STAGES:
        # 写完 done 就崩、完成通知还没发出去：这里补发，文章本身不重投。
        if (
            m["stage"] == "done"
            and m.get("article_id")
            and not m.get("completed_notified")
        ):
            link = _article_link(m["article_id"])
            notify("录播处理完成(文章)", f"{video.name}\n已发布专栏文章:\n{link}")
            meta.update_meta(video, completed_notified=True)
        log(f"article: 已是终态({m['stage']})，跳过 {video.name}")
        return {"skipped": True, "stage": m["stage"]}

    cookies = biliapi.load_cookies(config.get("cookies") or "")
    title = _fit_title(build_title(info, remark, config))
    md_path = Path(m.get("analysis_md_path") or (str(video) + ".analysis.md"))
    article_id = m.get("article_id")
    if article_id:
        log(f"article: 文章已发布(id={article_id})，复查审核状态")
        return _converge(video, article_id, md_path, title, cookies, log, notify)

    if cancel is not None and cancel.is_set():
        return {"canceled": True}
    if not md_path.is_file():
        return _fail(video, f"找不到正文 {md_path.name}", log, notify)
    md_text = md_path.read_text(encoding="utf-8", errors="replace")
    body = extract_note_body(md_text)
    paragraphs = md_to_article_paragraphs(body)
    if not paragraphs:
        return _fail(video, "正文为空，无法发布文章", log, notify)

    try:
        check = biliapi.article_init_check(cookies)
    except Exception as e:
        return _fail(video, f"配额预检异常 {type(e).__name__}: {e}", log, notify)
    # top_tips 可能是 null（接口降级）：`or {}` 兜住，别因为一个 None 崩在链中间。
    top_tips = ((check or {}).get("data") or {}).get("top_tips") or {}
    if top_tips.get("text"):
        # 配额按自然日重置：把下一轮排到 00:01 之后，别整晚每 5 分钟空打一次接口。
        meta.update_meta(video, stage="article_pending",
                         next_retry_at=_next_quota_reset())
        log("article: 当日专栏配额已用尽，排到次日 00:01 之后重试", "WARN")
        return {"pending": True, "stage": "article_pending"}

    log("article: 提示：专栏 opus 接口没有公开字段级文档，首次启用前先真账号验证",
        "WARN")
    # 请求发出前先留痕：被复播直接杀掉后，续录判定据此保守认为旧稿已提交，
    # 不把新直播并进旧文件、也不清掉可能已经存在的 article_id。
    meta.update_meta(video, article_submit_attempted=True)
    # 只调一次、不在本模块重试：新建文章没有幂等键，超时重发就是两篇文章。
    # biliapi.article_publish 内部的 _request_full 必须像 note_add / reply_add 那样
    # 用 attempts=1；在那之前，这侧能做的是单次调用 + 异常落失败并通知，不自动重投。
    try:
        resp = biliapi.article_publish(title, paragraphs, cookies)
    except Exception as e:
        # POST 可能已经到服务端（超时/5xx 丢响应）：自动重投会发第二篇，交人工确认。
        message = f"发布异常 {type(e).__name__}: {e}"
        meta.update_meta(video, stage="article_audit_failed",
                         article_need_manual=True, article_error=message)
        notify("文章发布结果未知，需要人工确认",
               f"{Path(str(video)).name}\n{message}\n"
               f"先到创作中心确认是否已发出，再清 meta.article_need_manual")
        log(f"article: {message}，转人工确认（不自动重投）", "ERR")
        return {"failed": True, "stage": "article_audit_failed",
                "error": message, "need_manual": True}
    code = (resp or {}).get("code")
    article_id = str(((resp or {}).get("data") or {}).get("dyn_rid") or "")
    if code == 0 and not article_id:
        # 已提交但拿不到文章 ID：绝不能重投第二篇，粘性标记交人工确认。
        meta.update_meta(video, article_need_manual=True, stage="article_audit_failed")
        log(f"article: 文章已提交但响应缺 dyn_rid: {resp}", "WARN")
        notify("文章需人工确认", f"{video.name}\n已提交但响应缺文章 ID,请到 B 站确认")
        return {"manual": True, "stage": "article_audit_failed"}
    if code != 0 or not article_id:
        return _fail(video, (resp or {}).get("message") or str(resp), log, notify)

    meta.update_meta(
        video,
        article_id=article_id,
        article_body_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
        article_published_at=int(time.time()),
        article_need_manual=False,
        stage="article_auditing",
    )
    log(f"article: 文章已提交，标题 {title}（id={article_id}）")
    return _converge(video, article_id, md_path, title, cookies, log, notify)


def _converge(video, article_id, md_path, title, cookies, log, notify):
    """复查一次审核结果：过审 done；明确退回换载体；还没回执就保持审核中。"""
    m = meta.load_meta(video) or {}
    if (
        m.get("article_fallback_error")
        or m.get("stage") == "article_fallback_pending"
        or (
            m.get("article_fallback_dyn_attempted")
            and not m.get("article_fallback_dyn_id")
        )
    ):
        # 上一轮兜底没发成：只补兜底，不复查审核、不重投文章。
        log("article: 兜底上一轮没发成，补发(不复查审核、不重投)")
        return _publish_fallback(
            video,
            article_id,
            md_path,
            title,
            cookies,
            log,
            notify,
            m.get("article_reject_reason") or m.get("article_error") or "",
        )
    try:
        notices = biliapi.article_audit_notices(cookies)
    except Exception as e:
        log(f"article: 查询审核结果失败 {type(e).__name__}: {e}", "WARN")
        notices = {}
    notice = (notices or {}).get(str(article_id)) or {}

    if notice.get("passed"):
        link = notice.get("jump_uri") or _article_link(article_id)
        meta.update_meta(
            video,
            stage="done",
            article_error=None,
            article_reject_reason=None,
            article_need_manual=False,
        )
        log(f"article: 审核通过（id={article_id}）")
        fresh = meta.load_meta(video) or {}
        if not fresh.get("completed_notified"):
            notify("录播处理完成(文章)", f"{video.name}\n已发布专栏文章:\n{link}")
            meta.update_meta(video, completed_notified=True)
        return {"done": True, "article_id": article_id, "url": link, "stage": "done"}

    if notice:
        reason = notice.get("reason") or notice.get("title") or ""
        log(f"article: 审核未通过: {reason}", "WARN")
        return _publish_fallback(
            video, article_id, md_path, title, cookies, log, notify, reason
        )

    published_at = _published_at(m)
    if not published_at:
        # 存量 meta 没有投递时刻：从这一轮开始计时，而不是永远等下去。
        published_at = time.time()
        meta.update_meta(video, article_published_at=int(published_at))
    waited = time.time() - published_at
    if waited >= ARTICLE_AUDIT_TIMEOUT_SECONDS:
        reason = f"提交后 {waited / 3600:.0f} 小时仍无审核回执"
        log(f"article: {reason}，按未过审发兜底", "WARN")
        return _publish_fallback(
            video, article_id, md_path, title, cookies, log, notify, reason
        )

    meta.update_meta(video, stage="article_auditing")
    log("article: 尚无审核回执，等下一次扫描复查")
    return {"auditing": True, "article_id": article_id, "stage": "article_auditing"}


def _published_at(meta_data):
    try:
        value = float(meta_data.get("article_published_at") or 0)
    except (TypeError, ValueError):
        return 0.0
    return value if value > 0 else 0.0


def _publish_fallback(video, article_id, md_path, title, cookies, log, notify, reason):
    """文章没过的兜底：analysis.md → 飞书文档 → 链接发一条动态，不重投文章。"""
    name = Path(str(video)).name
    m = meta.load_meta(video) or {}
    url = m.get("article_fallback_url")
    dyn_id = m.get("article_fallback_dyn_id")
    error = ""
    manual_unknown = False

    if not url and md_path.is_file():
        # 飞书脚本是外部进程：异常只通知（落兜底待重试），不能把整条链掀翻。
        result = None
        try:
            result = feishu.publish_markdown(
                md_path, title=title or None, trim_header=True
            )
        except Exception as e:
            error = f"飞书发布异常 {type(e).__name__}: {e}"
            log(f"article: 飞书兜底异常: {error}", "WARN")
        if result is not None and result.ok:
            url = result.url
            # 立刻落盘：文档建好、动态还没发时崩掉，下一轮读不到 url 会再建第二篇。
            meta.update_meta(
                video, article_fallback_url=url, article_fallback_error=None
            )
            if result.warning:
                log(f"article: 飞书文档已建但有小问题: {result.warning}", "WARN")
            if result.public is False:
                log(f"article: 飞书文档没设成公开链接 {url}", "WARN")
                notify(
                    "飞书文档未公开",
                    f"{name}\n链接外人打不开，去飞书文档的分享设置里打开外部分享\n{url}",
                )
        elif result is not None:
            error = result.error
    elif not url:
        error = f"找不到 {md_path.name}"

    if url and not dyn_id:
        if m.get("article_fallback_dyn_attempted"):
            manual_unknown = True
            error = "上一轮动态发布结果未知，未自动重发；请先到 B 站动态确认是否已发出"
        else:
            meta.update_meta(
                video,
                article_fallback_dyn_attempted=True,
                article_fallback_dyn_attempt_at=int(time.time()),
            )
            try:
                resp = biliapi.dynamic_publish(
                    url, cookies, title=_dynamic_headline(m, title)
                )
            except Exception as e:
                if write_outcome_unknown(e):
                    manual_unknown = True
                    error = f"动态发布结果未知 {type(e).__name__}: {e}"
                else:
                    error = f"{type(e).__name__}: {e}"
                    meta.update_meta(
                        video,
                        article_fallback_dyn_attempted=None,
                        article_fallback_dyn_attempt_at=None,
                    )
            else:
                new_dyn_id = str(((resp or {}).get("data") or {}).get("dyn_id_str") or "")
                if (resp or {}).get("code") != 0:
                    error = (resp or {}).get("message") or str(resp)
                    meta.update_meta(
                        video,
                        article_fallback_dyn_attempted=None,
                        article_fallback_dyn_attempt_at=None,
                    )
                elif not new_dyn_id:
                    manual_unknown = True
                    error = "动态接口返回成功但缺 dyn_id，结果未知；请先到 B 站动态确认是否已发出"
                else:
                    dyn_id = new_dyn_id
                    meta.update_meta(
                        video,
                        article_fallback_dyn_id=dyn_id,
                        article_fallback_error=None,
                        article_fallback_dyn_attempted=None,
                        article_fallback_dyn_attempt_at=None,
                    )

    published = bool(url and dyn_id)
    updates = {
        "article_error": reason,
        "article_reject_reason": reason,
        "stage": "article_fallback_published"
        if published
        else "article_fallback_pending",
    }
    if error:
        updates["article_fallback_error"] = error
    if manual_unknown:
        hold_manual(
            video,
            "article_fallback_dyn_attempt_unknown",
            notify,
            "动态发布结果未知，需要人工确认",
            "\n".join(
                line
                for line in (
                    name,
                    reason,
                    f"全文已在飞书文档: {url}" if url else "",
                    error,
                    "已停止自动重发动态；请先到 B 站动态确认是否已发出，"
                    "确认没发后清掉标记再重跑",
                )
                if line
            ),
            **updates,
        )
        log(f"article: 动态发布结果未知，转人工确认: {error}", "WARN")
        return {
            "fallback": False,
            "stage": "article_fallback_pending",
            "error": error,
            "retryable": False,
            "hold": "article_fallback_dyn_attempt_unknown",
        }

    meta.update_meta(video, **updates)

    if published:
        log(f"article: 兜底已发（文档 {url}，动态 {dyn_id}）")
        fresh = meta.load_meta(video) or {}
        if not fresh.get("article_notified"):
            notify(
                "文章未过审, 已发飞书兜底",
                "\n".join(
                    line
                    for line in (
                        name,
                        reason,
                        "全文已发飞书文档，链接已发动态:",
                        url,
                        f"https://www.bilibili.com/opus/{dyn_id}",
                    )
                    if line
                ),
            )
            meta.update_meta(video, article_notified=True)
        return {
            "fallback": True,
            "stage": "article_fallback_published",
            "url": url,
            "dyn_id": dyn_id,
        }

    log(f"article: 飞书兜底没完成: {error}", "WARN")
    fresh = meta.load_meta(video) or {}
    if not fresh.get("article_fallback_notified"):
        lines = [name, reason]
        if url:
            lines.append(f"全文已在飞书文档: {url}")
        if error:
            lines.append(f"飞书兜底没成功: {error}")
            lines.append("下一轮自动重试(不重投文章)")
        notify("文章兜底失败", "\n".join(line for line in lines if line))
        meta.update_meta(video, article_fallback_notified=True)
    return {"fallback": False, "stage": "article_fallback_pending", "error": error}


def _fail(video, message, log, notify):
    log(f"article: {message}", "WARN")
    meta.update_meta(video, stage="article_failed", article_error=message)
    notify("文章发布失败", f"{Path(str(video)).name}\n{message}")
    return {"failed": True, "stage": "article_failed", "error": message}


def _fit_title(title):
    """按专栏标题上限截断；标题开头是主播名，截尾才不会丢辨认信息。"""
    if len(title.encode("utf-16-le")) // 2 <= ARTICLE_TITLE_MAX_CHARS:
        return title
    kept = []
    used = 0
    for ch in title:
        width = len(ch.encode("utf-16-le")) // 2
        if used + width > ARTICLE_TITLE_MAX_CHARS:
            break
        kept.append(ch)
        used += width
    return "".join(kept).rstrip()


def _dynamic_headline(m, fallback):
    """兜底动态标题：`<主播名> <录制日期>`。不带房间标题——退回时它常是被点名的措辞。"""
    name = m.get("streamer") or ""
    started = m.get("start_time")
    stamp = time.localtime(started) if started else time.localtime()
    headline = f"{name} {time.strftime('%Y-%m-%d', stamp)}".strip()
    return headline or fallback


def _article_link(article_id):
    return f"https://www.bilibili.com/read/cv{article_id}"
