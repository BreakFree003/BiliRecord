"""`article.run_article` 的编排契约：配额受限、过审、未过审兜底、兜底重试。

全部不联网：文章系列接口、飞书发布、notify、动态发布都是本地假实现。
"""

import json
import time
from datetime import datetime
from pathlib import Path

import pytest

from bilirec.post import article, biliapi, meta, publish
from bilirec.post.feishu import PublishResult

COOKIES = {"SESSDATA": "s", "bili_jct": "j", "DedeUserID": "1"}
FEISHU_URL = "https://feishu.example/docx/article-fixture"
ARTICLE_ID = "12345678"
DYN_ID = "1000000000000000001"
START_TIME = int(datetime(2026, 12, 13, 19, 30).timestamp())


class FakeArticle:
    def __init__(self):
        self.calls = []
        self.init_tips = ""
        self.top_tips_null = False
        self.publish_code = 0
        self.publish_message = ""
        self.publish_error = None
        self.article_id = ARTICLE_ID
        self.notices = {}
        self.dynamic_code = 0
        self.dynamic_message = ""
        self.dynamic_error = None

    def article_init_check(self, cookies):
        self.calls.append(("article_init_check",))
        top_tips = None if self.top_tips_null else {"text": self.init_tips}
        return {"code": 0, "data": {"top_tips": top_tips}}

    def article_publish(self, title, paragraphs, cookies):
        self.calls.append(("article_publish", title, paragraphs))
        if self.publish_error is not None:
            raise self.publish_error
        article_id = self.article_id if self.publish_code == 0 else None
        return {
            "code": self.publish_code,
            "message": self.publish_message,
            "data": {"dyn_rid": article_id},
        }

    def article_audit_notices(self, cookies):
        self.calls.append(("article_audit_notices",))
        return self.notices

    def dynamic_publish(self, text, cookies, title=None):
        self.calls.append(("dynamic_publish", text, title))
        if self.dynamic_error is not None:
            raise self.dynamic_error
        return {
            "code": self.dynamic_code,
            "message": self.dynamic_message,
            "data": {"dyn_id_str": DYN_ID},
        }

    def install(self, monkeypatch):
        for name in (
            "article_init_check",
            "article_publish",
            "article_audit_notices",
            "dynamic_publish",
        ):
            monkeypatch.setattr(biliapi, name, getattr(self, name))
        monkeypatch.setattr(biliapi, "load_cookies", lambda path: dict(COOKIES))

    def names(self):
        return [call[0] for call in self.calls]

    def published_title(self):
        return next(call[1] for call in self.calls if call[0] == "article_publish")


def _config(**overrides):
    config = {
        "cookies": "/tmp/cookies.json",
        "title_format": "{name} {room_title} {date} {time}",
        "publish_mode": "article",
    }
    config.update(overrides)
    return config


def _info(video):
    return {"file": str(video), "room": "10001", "started": "2026-12-13T19:30:00"}


def _video(tmp_path, **fields):
    video = tmp_path / "测试主播_8888_2026-12-13T19_30_00.flv"
    video.write_bytes(b"")
    m = {
        "stage": "analyzed",
        "start_time": START_TIME,
        "duration_sec": 100.0,
        "room_title": "房间标题",
        "streamer": "测试主播",
        "outline": [{"start": "00:01", "title": "话题一"}],
    }
    m.update(fields)
    meta.save_meta(video, m)
    Path(str(video) + ".analysis.md").write_text(
        "# 深度分析\n\n## [00:01] 话题一\n**核心观点**：某观点\n\n- 论据一\n",
        encoding="utf-8",
    )
    return video


def _notify():
    calls = []

    def notify(title, message):
        calls.append((title, message))

    return calls, notify


def _patch_feishu(monkeypatch, ok=True, url=FEISHU_URL, public=True):
    calls = []

    def fake(md_path, title=None, timeout=None, trim_header=False):
        calls.append(
            {"md_path": Path(md_path), "title": title, "trim_header": trim_header}
        )
        if not ok:
            return PublishResult(error="飞书发布失败")
        return PublishResult(url=url, exit_code=0, public=public)

    monkeypatch.setattr(article.feishu, "publish_markdown", fake)
    return calls


def _run(video, fake, notify, config=None, remark="测试主播"):
    return article.run_article(
        _info(video),
        remark,
        config or _config(),
        lambda msg, level="INFO": None,
        notify=notify,
    )


def _rejected_notice(reason="因涉及不适宜内容"):
    return {
        ARTICLE_ID: {
            "aid": ARTICLE_ID,
            "passed": False,
            "reason": reason,
            "title": "您的文章未能通过审核",
            "jump_uri": "",
        }
    }


def _passed_notice():
    return {
        ARTICLE_ID: {
            "aid": ARTICLE_ID,
            "passed": True,
            "reason": "",
            "title": "您的文章已通过审核",
            "jump_uri": f"https://www.bilibili.com/read/cv{ARTICLE_ID}",
        }
    }


def test_quota_limited_leaves_article_pending(monkeypatch, tmp_path):
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.init_tips = "今日已发布 1 篇，明天再来"
    calls, notify = _notify()

    result = _run(video, fake, notify)

    assert result == {"pending": True, "stage": "article_pending"}
    data = meta.load_meta(video)
    assert data["stage"] == "article_pending"
    assert data["next_retry_at"] > time.time() + 60, "配额受限要排到重置后重试"
    assert "article_publish" not in fake.names()
    assert calls == []


def test_audit_passed_marks_done_and_notifies(monkeypatch, tmp_path):
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.notices = _passed_notice()
    calls, notify = _notify()

    result = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert result["done"] is True
    assert m["article_id"] == ARTICLE_ID
    assert m["stage"] == "done"
    assert m["article_submit_attempted"] is True
    assert m["completed_notified"] is True
    assert len(calls) == 1
    title, message = calls[0]
    assert title == "录播处理完成(文章)"
    assert f"cv{ARTICLE_ID}" in message

    # 正文是 md 转出来的 editor paragraphs，不是原始 markdown。
    paragraphs = next(call[2] for call in fake.calls if call[0] == "article_publish")
    assert any(para["para_type"] == 9 for para in paragraphs)
    assert json.dumps(paragraphs, ensure_ascii=False).count("话题一") >= 1


def test_audit_not_passed_publishes_fallback(monkeypatch, tmp_path):
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.notices = _rejected_notice()
    feishu_calls = _patch_feishu(monkeypatch)
    calls, notify = _notify()

    result = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert result["fallback"] is True
    assert m["stage"] == "article_fallback_published"
    assert m["article_fallback_url"] == FEISHU_URL
    assert m["article_fallback_dyn_id"] == DYN_ID
    assert m["article_notified"] is True
    assert feishu_calls[0]["trim_header"] is True

    dyn_call = next(call for call in fake.calls if call[0] == "dynamic_publish")
    assert dyn_call[1] == FEISHU_URL
    assert dyn_call[2] == "测试主播 2026-12-13"
    assert [title for title, _ in calls] == ["文章未过审, 已发飞书兜底"]


def test_no_notice_keeps_article_auditing(monkeypatch, tmp_path):
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    feishu_calls = _patch_feishu(monkeypatch)
    calls, notify = _notify()

    result = _run(video, fake, notify)

    assert result == {
        "auditing": True,
        "article_id": ARTICLE_ID,
        "stage": "article_auditing",
    }
    assert meta.load_meta(video)["stage"] == "article_auditing"
    assert feishu_calls == []
    assert calls == []


def test_article_publish_error_marks_failed(monkeypatch, tmp_path):
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.publish_code = -412
    fake.publish_message = "请求被拦截"
    calls, notify = _notify()

    result = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert result["failed"] is True
    assert m["stage"] == "article_failed"
    assert "请求被拦截" in m["article_error"]
    assert [title for title, _ in calls] == ["文章发布失败"]


def test_missing_dyn_rid_needs_manual(monkeypatch, tmp_path):
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.article_id = None
    calls, notify = _notify()

    result = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert result["manual"] is True
    assert m["stage"] == "article_audit_failed"
    assert m["article_need_manual"] is True
    assert "article_id" not in m
    assert [title for title, _ in calls] == ["文章需人工确认"]


def test_fallback_retried_after_failure(monkeypatch, tmp_path):
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.notices = _rejected_notice()
    _patch_feishu(monkeypatch, ok=False)
    calls, notify = _notify()

    _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m["stage"] == "article_fallback_pending"
    assert m["article_fallback_error"] == "飞书发布失败"
    assert len(calls) == 1
    assert calls[0][0] == "文章兜底失败"

    # 下一轮只补兜底：不复查审核、不重投文章。
    feishu_calls = _patch_feishu(monkeypatch)
    _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m["stage"] == "article_fallback_published"
    assert m["article_fallback_url"] == FEISHU_URL
    assert m["article_fallback_error"] is None
    assert len(feishu_calls) == 1
    assert fake.names().count("article_audit_notices") == 1
    assert fake.names().count("article_publish") == 1
    assert calls[-1][0] == "文章未过审, 已发飞书兜底"


def test_dynamic_failure_keeps_fallback_pending(monkeypatch, tmp_path):
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.notices = _rejected_notice()
    fake.dynamic_code = -1
    fake.dynamic_message = "动态被限流"
    _patch_feishu(monkeypatch)
    calls, notify = _notify()

    _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m["stage"] == "article_fallback_pending"
    assert m["article_fallback_url"] == FEISHU_URL
    assert "动态被限流" in m["article_fallback_error"]
    assert not m.get("article_fallback_dyn_attempted")
    assert calls[0][0] == "文章兜底失败"


def test_article_title_truncated_to_40(monkeypatch, tmp_path):
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    _, notify = _notify()

    _run(video, fake, notify, config=_config(title_format="{name}"), remark="甲" * 50)

    title = fake.published_title()
    assert title == "甲" * article.ARTICLE_TITLE_MAX_CHARS
    assert len(title.encode("utf-16-le")) // 2 == article.ARTICLE_TITLE_MAX_CHARS


def test_fallback_pending_retried_without_error(monkeypatch, tmp_path):
    """存量 article_fallback_pending 没有 error 字段：同样只补兜底，不复查审核。"""
    video = _video(
        tmp_path,
        stage="article_fallback_pending",
        article_id=ARTICLE_ID,
        article_reject_reason="因涉及不适宜内容",
    )
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.notices = _rejected_notice()
    _patch_feishu(monkeypatch)
    calls, notify = _notify()

    _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m["stage"] == "article_fallback_published"
    assert m["article_fallback_url"] == FEISHU_URL
    assert "article_audit_notices" not in fake.names()
    assert [title for title, _ in calls] == ["文章未过审, 已发飞书兜底"]


def test_need_manual_marker_blocks_republish(monkeypatch, tmp_path):
    """提交成功但缺 dyn_rid 后，下一轮入口直接跳过：绝不能发第二篇。"""
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.article_id = None
    calls, notify = _notify()

    first = _run(video, fake, notify)
    assert first["manual"] is True
    assert meta.load_meta(video)["article_need_manual"] is True

    second = _run(video, fake, notify)

    assert second == {"skipped": "need_manual", "stage": "article_audit_failed"}
    assert fake.names().count("article_publish") == 1, "入口守卫没拦住重发"
    assert len(calls) == 1, "跳过时不该再发通知"


def test_article_publish_exception_goes_to_manual_gate(monkeypatch, tmp_path):
    """POST 异常时服务端可能已建文章：只调一次，并转人工确认，不自动重投。"""
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.publish_error = TimeoutError("timed out")
    calls, notify = _notify()

    result = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert result["failed"] is True
    assert m["stage"] == "article_audit_failed"
    assert m["article_need_manual"] is True
    assert fake.names().count("article_publish") == 1
    assert calls


def test_top_tips_null_does_not_crash(monkeypatch, tmp_path):
    """top_tips 为 null 时按「没有配额提示」继续发，不能 AttributeError。"""
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.top_tips_null = True
    fake.notices = _passed_notice()
    _, notify = _notify()

    result = _run(video, fake, notify)

    assert result["done"] is True
    assert fake.names().count("article_publish") == 1


def test_feishu_exception_keeps_fallback_pending(monkeypatch, tmp_path):
    """飞书脚本异常只通知，落 article_fallback_pending 等下一轮补发。"""
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.notices = _rejected_notice()

    def boom(*args, **kwargs):
        raise RuntimeError("飞书脚本崩了")

    monkeypatch.setattr(article.feishu, "publish_markdown", boom)
    calls, notify = _notify()

    _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m["stage"] == "article_fallback_pending"
    assert "飞书脚本崩了" in m["article_fallback_error"]
    assert calls[0][0] == "文章兜底失败"


def test_article_quota_pending_schedules_next_day():
    from bilirec.post import article

    reset = article._next_quota_reset()
    import time

    assert reset > time.time() + 60, "配额未重置前不该马上重试"
    assert reset <= time.time() + 2 * 24 * 3600


def test_audit_without_receipt_falls_back_after_timeout(monkeypatch, tmp_path):
    """投出去超过 24 小时还没有回执，按未过审发兜底，别无限停在 article_auditing。

    原来只要通知里没有这篇的 id，就写回 article_auditing 再等下一轮：扫描器把
    article_auditing 当可重试态，于是每小时打一次审核接口，永远不收敛，也不通知人。
    """
    video = _video(tmp_path, stage="article_auditing", article_id=ARTICLE_ID,
                   article_published_at=1000)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.notices = {}
    feishu_calls = _patch_feishu(monkeypatch)
    calls, notify = _notify()

    result = _run(video, fake, notify)

    assert fake.names().count("article_publish") == 0, "超时兜底不该重投文章"
    assert feishu_calls, "超时后没有发飞书兜底"
    assert result["stage"] == "article_fallback_published"
    assert meta.load_meta(video)["stage"] == "article_fallback_published"


def test_audit_within_timeout_keeps_waiting(monkeypatch, tmp_path):
    video = _video(tmp_path, stage="article_auditing", article_id=ARTICLE_ID,
                   article_published_at=article.time.time() - 3600)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.notices = {}
    feishu_calls = _patch_feishu(monkeypatch)
    calls, notify = _notify()

    result = _run(video, fake, notify)

    assert result["auditing"] is True
    assert not feishu_calls, "还没到收敛上限就发兜底，会把审核中的文章重复发一遍"
    assert meta.load_meta(video)["stage"] == "article_auditing"


def test_dynamic_unknown_result_goes_manual_without_repost(monkeypatch, tmp_path):
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.notices = _rejected_notice()
    fake.dynamic_error = TimeoutError("timed out")
    _patch_feishu(monkeypatch)
    seen = {}
    orig_dynamic = fake.dynamic_publish

    def spy(text, cookies, title=None):
        seen["meta"] = meta.load_meta(video)
        return orig_dynamic(text, cookies, title=title)

    monkeypatch.setattr(biliapi, "dynamic_publish", spy)
    calls, notify = _notify()

    first = _run(video, fake, notify)

    assert seen["meta"].get("article_fallback_dyn_attempted") is True
    assert first["fallback"] is False
    assert first["retryable"] is False
    assert first.get("hold") == "article_fallback_dyn_attempt_unknown"
    m = meta.load_meta(video)
    assert m["article_fallback_dyn_attempted"] is True
    assert m.get("article_fallback_dyn_attempt_at")
    assert m["stage"] == "article_fallback_pending"
    assert m["article_fallback_url"] == FEISHU_URL
    assert "article_fallback_dyn_id" not in m
    assert [title for title, _ in calls] == ["动态发布结果未知，需要人工确认"]
    assert fake.names().count("dynamic_publish") == 1

    second = _run(video, fake, notify)

    assert second["retryable"] is False
    assert second.get("hold") == "article_fallback_dyn_attempt_unknown"
    assert fake.names().count("dynamic_publish") == 1
    assert [title for title, _ in calls].count("动态发布结果未知，需要人工确认") == 1

    publish.clear_attempt_markers(video)
    cleared = meta.load_meta(video)
    assert not cleared.get("article_fallback_dyn_attempted")
    assert cleared.get("wait_reason") is None
    assert cleared.get("next_retry_at") is None

    fake.dynamic_error = None
    third = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m["stage"] == "article_fallback_published"
    assert m["article_fallback_dyn_id"] == DYN_ID
    assert not m.get("article_fallback_dyn_attempted")
    assert fake.names().count("dynamic_publish") == 2
    assert third["fallback"] is True


def test_dynamic_crash_window_does_not_repost(monkeypatch, tmp_path):
    video = _video(tmp_path)
    fake = FakeArticle()
    fake.install(monkeypatch)
    fake.notices = _rejected_notice()
    _patch_feishu(monkeypatch)
    sent = []

    def interrupted(text, cookies, title=None):
        sent.append((text, title))
        raise KeyboardInterrupt("模拟动态请求发出后进程被杀")

    monkeypatch.setattr(biliapi, "dynamic_publish", interrupted)
    calls, notify = _notify()

    with pytest.raises(KeyboardInterrupt):
        _run(video, fake, notify)

    m = meta.load_meta(video)
    assert len(sent) == 1
    assert m["article_fallback_dyn_attempted"] is True
    assert m["stage"] != "article_fallback_published"

    monkeypatch.setattr(biliapi, "dynamic_publish", fake.dynamic_publish)
    second = _run(video, fake, notify)

    assert second["retryable"] is False
    assert second.get("hold") == "article_fallback_dyn_attempt_unknown"
    assert len(sent) == 1, "结果未知的动态不能自动重发"
    assert fake.names().count("dynamic_publish") == 0
    assert [title for title, _ in calls] == ["动态发布结果未知，需要人工确认"]
