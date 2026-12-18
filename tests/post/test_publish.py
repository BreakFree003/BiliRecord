"""`publish.run_publish` 的编排契约：幂等键、失败降级、完成通知去重。

全部不联网：biliapi 的每个网络函数、飞书发布、notify 都是本地假实现；
meta / md / srt / toc 都落在 tmp_path。
"""

import json
from pathlib import Path
from urllib.error import HTTPError

import pytest

from bilirec.post import bcc, biliapi, meta, publish
from bilirec.post.feishu import PublishResult

COOKIES = {"SESSDATA": "s", "bili_jct": "j", "DedeUserID": "1"}
FEISHU_URL = "https://feishu.example/docx/publish-fixture"

API_FUNCS = (
    "get_archive_info",
    "set_video_visibility",
    "note_add",
    "get_note_info",
    "get_note_list",
    "reply_add",
    "reply_del",
    "reply_top",
    "list_seasons",
    "add_episode_to_season",
    "subtitle_save",
)


class FakeBili:
    """biliapi 假实现。默认：稿件已公开、笔记立即过审、目录与字幕都成功。"""

    def __init__(self):
        self.calls = []
        self.archive = {"state": 0, "is_only_self": 0, "duration": 100.0,
                        "aid": 12345}
        self.archive_responses = []
        self.note_add_code = 0
        self.note_add_message = ""
        self.note_add_error = None
        self.note_status = 2
        self.note_reason = ""
        self.note_id = "9001"
        self.note_title = ""
        self.note_ids = None          # None = 默认 [note_id]
        self.note_list_error = None
        self.reply_code = 0
        self.reply_rpid = "5001"
        self.reply_add_error = None
        self.reply_del_code = 0
        self.reply_messages = []
        self.top_codes = [0]
        self.top_calls = 0
        self.season_add_code = 0
        self.subtitle_code = 0
        self.visibility_code = 0

    def _call(self, *args):
        self.calls.append(args)

    def get_archive_info(self, bvid, cookies):
        self._call("get_archive_info", bvid)
        if self.archive_responses:
            return self.archive_responses.pop(0)
        return {
            "code": 0,
            "data": {"archive": dict(self.archive), "videos": [{"cid": 2002}]},
        }

    def set_video_visibility(self, bvid, is_only_self, cookies):
        self._call("set_video_visibility", bvid, is_only_self)
        return {"code": self.visibility_code}

    def note_add(self, avid, title, summary, delta, cookies, **kwargs):
        self._call("note_add", avid, title, summary, delta, kwargs)
        if self.note_add_error is not None:
            raise self.note_add_error
        if self.note_add_code != 0:
            return {"code": self.note_add_code, "message": self.note_add_message}
        return {"code": 0, "data": {"note_id": self.note_id}}

    def get_note_info(self, avid, note_id, cookies):
        self._call("get_note_info", note_id)
        return {
            "code": 0,
            "data": {"pub_status": self.note_status, "pub_reason": self.note_reason,
                     "title": self.note_title},
        }

    def get_note_list(self, avid, cookies):
        self._call("get_note_list", avid)
        if self.note_list_error is not None:
            raise self.note_list_error
        ids = self.note_ids if self.note_ids is not None else [self.note_id]
        return {"code": 0, "data": {"noteIds": list(ids)}}

    def reply_add(self, oid, message, cookies):
        self._call("reply_add", message)
        if self.reply_add_error is not None:
            raise self.reply_add_error
        self.reply_messages.append(message)
        if self.reply_code != 0:
            return {"code": self.reply_code, "message": "reply failed"}
        return {"code": 0, "data": {"rpid": self.reply_rpid}}

    def reply_del(self, oid, rpid, cookies):
        self._call("reply_del", rpid)
        return {"code": self.reply_del_code, "message": "delete failed"}

    def reply_top(self, oid, rpid, cookies):
        self._call("reply_top", rpid)
        code = self.top_codes[min(self.top_calls, len(self.top_codes) - 1)]
        self.top_calls += 1
        return {"code": code, "message": "top failed" if code else ""}

    def list_seasons(self, cookies):
        self._call("list_seasons")
        return {
            "code": 0,
            "data": {
                "seasons": [
                    {"season": {"id": 777}, "sections": {"sections": [{"id": 88}]}}
                ]
            },
        }

    def add_episode_to_season(self, section_id, aid, cid, title, cookies):
        self._call("add_episode_to_season", section_id, aid, cid, title)
        return {"code": self.season_add_code, "message": "season failed"}

    def subtitle_save(self, bvid, cid, payload, cookies, **kwargs):
        self._call("subtitle_save", bvid, cid, payload, kwargs)
        return {"code": self.subtitle_code, "message": "subtitle failed"}

    def install(self, monkeypatch):
        for name in API_FUNCS:
            monkeypatch.setattr(biliapi, name, getattr(self, name))
        monkeypatch.setattr(biliapi, "load_cookies", lambda path: dict(COOKIES))

    def names(self):
        return [call[0] for call in self.calls]


def _config(**overrides):
    config = {
        "cookies": "/tmp/cookies.json",
        "title_format": "{name} {room_title} {date} {time}",
        "season_id": "",
        "public_visible": True,
    }
    config.update(overrides)
    return config


def _info(video):
    return {
        "file": str(video),
        "room": "10001",
        "started": "2026-12-13T19:30:00",
        "duration": 100.0,
        "segments": [],
    }


def _upload(**overrides):
    upload = {
        "bvid": "BV1test",
        "avid": 1001,
        "cid": 2002,
        "is_only_self": False,
        "public_flipped": True,
    }
    upload.update(overrides)
    return upload


def _video(tmp_path, **fields):
    video = tmp_path / "主播_10001_2026-12-13T19_30_00.flv"
    video.write_bytes(b"")
    m = {
        "stage": "analyzed",
        "start_time": 1765625400,
        "duration_sec": 100.0,
        "room_title": "房间标题",
        "streamer": "主播",
        "outline": [{"start": "00:01", "title": "话题一"}],
    }
    m.update(fields)
    meta.save_meta(video, m)
    return video


def _write_md(video):
    path = Path(str(video) + ".analysis.md")
    path.write_text(
        "# 深度分析\n\n## [00:01] 话题一\n**核心观点**：某观点\n\n- 论据一\n",
        encoding="utf-8",
    )
    return path


def _write_toc(video, text):
    path = Path(str(video) + ".toc.txt")
    path.write_text(text, encoding="utf-8")
    return path


def _write_srt(video, raw):
    path = Path(str(video) + ".srt")
    path.write_text(raw, encoding="utf-8")
    return path


def _notify():
    calls = []

    def notify(title, message):
        calls.append((title, message))

    return calls, notify


def _patch_feishu(monkeypatch, ok=True, url=FEISHU_URL, public=True, warning=""):
    calls = []

    def fake(md_path, title=None, timeout=None, trim_header=False):
        calls.append(
            {"md_path": Path(md_path), "title": title, "trim_header": trim_header}
        )
        if not ok:
            return PublishResult(error="飞书发布失败")
        return PublishResult(url=url, exit_code=0, public=public, warning=warning)

    monkeypatch.setattr(publish.feishu, "publish_markdown", fake)
    return calls


def _no_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr(publish.time, "sleep", lambda seconds: sleeps.append(seconds))
    return sleeps


def _run(video, fake, notify, config=None, upload=None, log=None):
    return publish.run_publish(
        _info(video),
        "主播",
        config or _config(),
        log or (lambda msg, level="INFO": None),
        upload or _upload(),
        notify=notify,
    )


def test_bcc_body_shape(tmp_path):
    srt = tmp_path / "a.srt"
    srt.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n你好\n\n"
        "2\n00:00:03,000 --> 00:00:03,000\n零长\n",
        encoding="utf-8",
    )
    data = bcc.srt_file_to_bcc(srt)
    assert data["body"] == [{"from": 1.0, "to": 2.0, "location": 2, "content": "你好"}]
    assert bcc.srt_to_bcc([])["body"] == []


def test_season_added_once(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    # 笔记还在审核中：本轮停在 note_attached，下一轮还会跑。
    fake.note_status = None
    _, notify = _notify()
    config = _config(season_id=777)

    _run(video, fake, notify, config=config)

    assert fake.names().count("add_episode_to_season") == 1
    assert meta.load_meta(video)["season_id"] == "777"

    _run(video, fake, notify, config=config)

    assert fake.names().count("add_episode_to_season") == 1
    assert meta.load_meta(video)["stage"] == "note_attached"


def test_season_failure_only_notifies(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.season_add_code = 20081
    calls, notify = _notify()

    result = _run(video, fake, notify, config=_config(season_id=777))

    assert result["season_id"] is None
    assert any(title == "加入合集失败" for title, _ in calls)
    assert "season_id" not in meta.load_meta(video)


def test_toc_rebuilt_from_outline_when_file_missing(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    _, notify = _notify()

    _run(video, fake, notify)

    assert "00:01 话题一" in fake.reply_messages
    m = meta.load_meta(video)
    assert m["toc_rpid"] == "5001"
    assert m["toc_hash"]


def test_toc_republished_only_when_hash_changes(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    _write_toc(video, "00:01 开场\n00:05 正题")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None
    calls, notify = _notify()
    toc_text = "00:01 开场\n00:05 正题"

    _run(video, fake, notify)
    first = meta.load_meta(video)
    assert toc_text in fake.reply_messages
    assert fake.top_calls == 1

    # 内容没变：不重建、不重发。
    _run(video, fake, notify)
    assert fake.reply_messages.count(toc_text) == 1
    assert fake.top_calls == 1

    # 内容变了：删旧评论、发新评论；置顶失败两次后第三次成功。
    _write_toc(video, "00:01 开场\n00:09 换过的正题")
    fake.top_codes = [0, 1, 1, 0]
    sleeps = _no_sleep(monkeypatch)
    _run(video, fake, notify)
    second = meta.load_meta(video)

    assert ("reply_del", first["toc_rpid"]) in [c[:2] for c in fake.calls]
    assert fake.top_calls == 4
    assert sleeps == [3, 6]
    assert second["toc_rpid"] == "5001"
    assert second["toc_hash"] != first["toc_hash"]
    assert all(title != "目录评论未置顶" for title, _ in calls)


def test_note_first_publish_publishes_feishu_and_marks_done(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    feishu_calls = _patch_feishu(monkeypatch)
    calls, notify = _notify()

    result = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m["note_id"] == "9001"
    assert m["stage"] == "done"
    assert result["stage"] == "done"
    # 用户口径：笔记一提交就同时发飞书文档 + 链接评论。
    assert len(feishu_calls) == 1
    assert feishu_calls[0]["trim_header"] is True
    assert m["note_fallback_url"] == FEISHU_URL
    assert m["completed_notified"] is True
    assert [title for title, _ in calls] == ["录播处理完成"]

    note_call = next(call for call in fake.calls if call[0] == "note_add")
    delta = note_call[4]
    assert "[00:01] 话题一" in [item["insert"] for item in delta]
    assert note_call[3] == "1 个话题深度梳理"
    assert note_call[5]["auto_comment"] == 1
    assert note_call[5]["publish"] == 1


def test_note_quota_limited_falls_back_to_feishu(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = 6
    fake.note_reason = "配额受限"
    _patch_feishu(monkeypatch)
    calls, notify = _notify()

    result = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m["stage"] == "note_fallback_published"
    assert m["note_fallback_url"] == FEISHU_URL
    assert m["note_fallback_comment_rpid"] == "5001"
    assert FEISHU_URL in fake.reply_messages
    assert m["completed_notified"] is True
    assert result["stage"] == "note_fallback_published"
    title, message = calls[0]
    assert title == "录播处理完成"
    assert FEISHU_URL in message


def test_note_fallback_idempotent(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = 6
    feishu_calls = _patch_feishu(monkeypatch)
    _, notify = _notify()

    _run(video, fake, notify)
    # 模拟终态写入后、进程在收尾前被杀：下一轮从 analyzed 重跑。
    m = meta.load_meta(video)
    m["stage"] = "analyzed"
    meta.save_meta(video, m)
    _run(video, fake, notify)

    assert len(feishu_calls) == 1
    assert fake.reply_messages.count(FEISHU_URL) == 1
    assert meta.load_meta(video)["stage"] == "note_fallback_published"


def test_note_add_failed_still_publishes_fallback(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_add_code = 79501
    fake.note_add_message = "最多输入20000字"
    _patch_feishu(monkeypatch)
    _, notify = _notify()

    _run(video, fake, notify)

    m = meta.load_meta(video)
    assert "note_id" not in m
    assert m["stage"] == "note_fallback_published"
    assert m["note_fallback_url"] == FEISHU_URL


def test_subtitle_clipped_to_video_duration(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    _write_srt(
        video,
        "1\n00:00:10,000 --> 00:00:20,000\n第一句\n\n"
        "2\n00:01:35,000 --> 00:01:45,000\n跨界句\n\n"
        "3\n00:01:45,000 --> 00:01:50,000\n整条超时\n",
    )
    fake = FakeBili()
    fake.install(monkeypatch)
    _, notify = _notify()

    _run(video, fake, notify)

    payload = next(call for call in fake.calls if call[0] == "subtitle_save")[3]
    body = json.loads(payload)["body"]
    assert len(body) == 2
    assert body[0]["to"] == 20.0
    assert body[1]["from"] == 95.0
    assert body[1]["to"] == 99.9
    assert meta.load_meta(video)["subtitle_submitted"] is True


def test_subtitle_repetition_skipped(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    loop_text = "这是一段被重复的测试文本" * 10
    _write_srt(video, f"1\n00:00:10,000 --> 00:00:20,000\n{loop_text}\n")
    fake = FakeBili()
    fake.install(monkeypatch)
    calls, notify = _notify()

    _run(video, fake, notify)

    assert "subtitle_save" not in fake.names()
    assert meta.load_meta(video)["subtitle_submitted"] is False
    assert all(title != "字幕上传失败" for title, _ in calls)


def test_subtitle_failure_does_not_block_done(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    _write_srt(video, "1\n00:00:10,000 --> 00:00:20,000\n第一句\n")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.subtitle_code = 79014
    _, notify = _notify()

    result = _run(video, fake, notify)

    assert result["subtitle_submitted"] is False
    assert meta.load_meta(video)["stage"] == "done"


def test_completion_notification_sent_once(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    _patch_feishu(monkeypatch)
    calls, notify = _notify()

    _run(video, fake, notify)
    m = meta.load_meta(video)
    m["stage"] = "analyzed"
    meta.save_meta(video, m)
    _run(video, fake, notify)

    assert [title for title, _ in calls].count("录播处理完成") == 1


def test_private_archive_flipped_public(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    private = {
        "code": 0,
        "data": {"archive": {"state": -50, "is_only_self": 1, "duration": 100.0}},
    }
    public = {
        "code": 0,
        "data": {
            "archive": {"state": 0, "is_only_self": 0, "duration": 100.0},
            "videos": [{"cid": 2002}],
        },
    }
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.archive_responses = [private, public]
    _, notify = _notify()

    result = _run(video, fake, notify)

    assert result["public"] is True
    assert ("set_video_visibility", "BV1test", False) in fake.calls
    m = meta.load_meta(video)
    assert m["public_flipped"] is True
    assert m["stage"] == "done"


def test_archive_not_public_skips_attachments(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    auditing = {
        "code": 0,
        "data": {"archive": {"state": 5, "is_only_self": 1, "duration": 100.0}},
    }
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.archive_responses = [auditing]
    # upload 模块此时还等不到公开：让延迟导入失败，走「下一轮重试」分支。
    monkeypatch.setattr("bilirec.post.publish._wait_until_public", lambda: None)
    calls, notify = _notify()

    result = _run(video, fake, notify)

    assert result["public"] is False
    assert "note_add" not in fake.names()
    assert "reply_add" not in fake.names()
    assert meta.load_meta(video)["stage"] == "analyzed"


def test_note_body_trimmed_to_bili_limit(monkeypatch, tmp_path):
    """笔记正文超 20000 字时整体缩减，而不是整篇 79501 发不出去。"""
    video = _video(tmp_path)
    lines = ["# 深度分析", ""]
    for i in range(30):
        lines.append(f"## [00:{i:02d}] 话题{i}")
        lines.append("**核心观点**：" + "观点" * 20)
        for _ in range(10):
            lines.append("  * " + "论据内容" * 30)
        lines.append("")
    raw = "\n".join(lines)
    Path(str(video) + ".analysis.md").write_text(raw, encoding="utf-8")
    fake = FakeBili()
    fake.install(monkeypatch)
    _patch_feishu(monkeypatch)
    _, notify = _notify()

    _run(video, fake, notify)

    note_call = next(call for call in fake.calls if call[0] == "note_add")
    delta_len = sum(
        len(item["insert"].encode("utf-16-le")) // 2 for item in note_call[4]
    )
    assert len(raw) > publish.NOTE_BODY_MAX_CHARS
    assert delta_len <= publish.NOTE_BODY_MAX_CHARS
    # 缩减是整体压论据，不是砍掉尾部话题。
    assert "话题29" in "".join(item["insert"] for item in note_call[4])
    assert meta.load_meta(video)["stage"] == "done"


def test_note_add_network_error_lands_note_failed_and_retries(monkeypatch, tmp_path):
    """网络异常/空响应不是「笔记这条载体没了」：落 note_failed 下一轮重投，不发兜底终态。"""
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_add_error = TimeoutError("timed out")
    feishu_calls = _patch_feishu(monkeypatch)
    _calls, notify = _notify()

    result = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m["stage"] == "note_failed"
    assert result["stage"] == "note_failed"
    assert result.get("retryable") is True
    assert m.get("note_submitting") is True, "结果未知必须保留粘性标记，下一轮先找回"
    assert m.get("note_attempt_at")
    assert "note_fallback_url" not in m, "网络异常不能当终态发兜底"
    assert feishu_calls == []

    # 下一轮重投：先找回、再重投；这次成功就收尾，说明 note_failed 没卡死。
    fake.note_add_error = None
    _run(video, fake, notify)
    assert "get_note_list" in fake.names(), "重投前必须先按标题找回"
    assert meta.load_meta(video)["stage"] == "done"
    assert fake.names().count("note_add") == 2


def test_note_add_http_400_is_definite_failure_and_falls_back(monkeypatch, tmp_path):
    """HTTP 4xx 是确定性失败：清标记、走飞书兜底，下一轮不再重投。"""
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_add_error = HTTPError(
        "https://api.bilibili.com/x/note/add", 400, "bad request", {}, None
    )
    feishu_calls = _patch_feishu(monkeypatch)
    calls, notify = _notify()

    result = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert result["stage"] == "note_fallback_published"
    assert m["stage"] == "note_fallback_published"
    assert "note_id" not in m
    assert not m.get("note_submitting")
    assert m.get("note_attempt_at") in (None, 0)
    assert len(feishu_calls) == 1
    assert m["note_fallback_url"] == FEISHU_URL
    assert m["note_fallback_comment_rpid"] == "5001"

    second = _run(video, fake, notify)
    assert second["skipped"] is True
    assert fake.names().count("note_add") == 1, "确定性失败不能每轮重投"
    assert len(feishu_calls) == 1


def test_stale_fallback_comment_is_resent_once(monkeypatch, tmp_path):
    """终态入口发现飞书链接已在、评论 rpid 缺失：只补评论，不重发文档。"""
    video = _video(
        tmp_path,
        stage="note_fallback_published",
        bvid="BV1test",
        avid=1001,
        note_fallback_url=FEISHU_URL,
    )
    fake = FakeBili()
    fake.install(monkeypatch)
    _, notify = _notify()

    result = _run(video, fake, notify)

    assert result["skipped"] is True
    assert FEISHU_URL in fake.reply_messages
    assert meta.load_meta(video)["note_fallback_comment_rpid"] == "5001"

    _run(video, fake, notify)
    assert fake.reply_messages.count(FEISHU_URL) == 1, "补过一次就不再发"


def test_fallback_comment_resent_when_note_still_auditing(monkeypatch, tmp_path):
    """非终态场次同样只补评论：url 在、rpid 缺失时不重发文档。"""
    video = _video(
        tmp_path,
        stage="note_attached",
        note_id="9001",
        bvid="BV1test",
        avid=1001,
        note_fallback_url=FEISHU_URL,
    )
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None
    feishu_calls = _patch_feishu(monkeypatch)
    _, notify = _notify()

    _run(video, fake, notify)

    assert feishu_calls == []
    assert FEISHU_URL in fake.reply_messages
    assert meta.load_meta(video)["note_fallback_comment_rpid"] == "5001"


def test_subtitle_skipped_when_already_submitted_and_unchanged(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    _write_srt(video, "1\n00:00:10,000 --> 00:00:20,000\n第一句\n")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None
    _, notify = _notify()

    _run(video, fake, notify)
    assert fake.names().count("subtitle_save") == 1

    _run(video, fake, notify)
    assert fake.names().count("subtitle_save") == 1, "字幕已提交且没改，重跑不重传"

    _write_srt(video, "1\n00:00:10,000 --> 00:00:20,000\n改过的字幕\n")
    _run(video, fake, notify)
    assert fake.names().count("subtitle_save") == 2, "字幕变了要重传"


def test_toc_delete_failure_aborts_republish(monkeypatch, tmp_path):
    """删旧目录失败还发新的，评论区会留两条；本轮必须中止并通知。"""
    video = _video(tmp_path)
    _write_md(video)
    _write_toc(video, "00:01 开场\n00:05 正题")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None
    calls, notify = _notify()

    _run(video, fake, notify)
    first = meta.load_meta(video)
    assert fake.reply_messages.count("00:01 开场\n00:05 正题") == 1

    _write_toc(video, "00:01 开场\n00:09 新正题")
    fake.reply_del_code = 1
    _run(video, fake, notify)

    assert fake.reply_messages.count("00:01 开场\n00:09 新正题") == 0, "删旧失败不能发新"
    assert any(title == "目录评论更新失败" for title, _ in calls)
    after = meta.load_meta(video)
    assert after["toc_rpid"] == first["toc_rpid"]
    assert after["toc_hash"] == first["toc_hash"]

    # 删旧恢复后下一轮重建。
    fake.reply_del_code = 0
    _run(video, fake, notify)
    assert fake.reply_messages.count("00:01 开场\n00:09 新正题") == 1


def test_unreadable_toc_file_falls_back_to_outline(monkeypatch, tmp_path):
    """toc.txt 坏编码不能中断发布链：按无目录处理并留 warn。"""
    video = _video(tmp_path)
    _write_md(video)
    Path(str(video) + ".toc.txt").write_bytes(b"\xff\xfe\x00bad")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None
    lines = []
    _, notify = _notify()

    result = _run(
        video,
        fake,
        notify,
        log=lambda msg, level="INFO": lines.append((level, msg)),
    )

    assert any("读目录文件失败" in msg for _, msg in lines)
    assert "00:01 话题一" in fake.reply_messages
    assert result["stage"] == "note_attached"


def test_feishu_exception_does_not_break_publish_chain(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None

    def boom(*args, **kwargs):
        raise RuntimeError("飞书脚本崩了")

    monkeypatch.setattr(publish.feishu, "publish_markdown", boom)
    calls, notify = _notify()

    result = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m["stage"] == "note_pending"
    assert result["stage"] == "note_pending"
    assert any(title == "飞书兜底没发成" for title, _ in calls)


def test_stale_note_attached_without_id_escalates(monkeypatch, tmp_path):
    """note_attached 却没有 note_id 挂了 30 分钟：不重投，降级 note_pending 并通知一次。"""
    video = _video(
        tmp_path,
        stage="note_attached",
        note_pending_since=int(publish.time.time()) - 3600,
    )
    fake = FakeBili()
    fake.install(monkeypatch)
    calls, notify = _notify()

    _run(video, fake, notify)

    m = meta.load_meta(video)
    assert "note_add" not in fake.names(), "没有 note_id 不能重投（会多一篇）"
    assert m["stage"] == "note_pending"
    assert m["note_pending_notified"] is True
    assert [title for title, _ in calls if title == "笔记状态待人工确认"] == [
        "笔记状态待人工确认"
    ]

    _run(video, fake, notify)
    assert meta.load_meta(video)["note_pending_notified"] is True
    assert [title for title, _ in calls].count("笔记状态待人工确认") == 1


def _mark_note_failed_without_id(video):
    """模拟 note_add 超时/响应丢失：服务端可能建了，本地没有 note_id。"""
    m = meta.load_meta(video)
    m.pop("note_id", None)
    m["stage"] = "note_failed"
    meta.save_meta(video, m)


def test_note_retry_adopts_existing_note_instead_of_adding(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    _patch_feishu(monkeypatch)
    _, notify = _notify()
    _run(video, fake, notify)
    title = next(call for call in fake.calls if call[0] == "note_add")[2]

    _mark_note_failed_without_id(video)
    fake.calls.clear()
    fake.note_title = title
    _run(video, fake, notify)

    assert "note_add" not in fake.names(), "已存在的笔记又被重投了一篇"
    assert meta.load_meta(video)["note_id"] == "9001"


def test_note_retry_does_not_post_when_lookup_fails(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    _patch_feishu(monkeypatch)
    _, notify = _notify()
    _mark_note_failed_without_id(video)
    fake.note_list_error = RuntimeError("network down")

    result = _run(video, fake, notify)

    assert "note_add" not in fake.names(), "查不到已有笔记时不能盲投"
    assert result["stage"] == "note_failed"
    assert result.get("retryable") is True
    assert meta.load_meta(video)["stage"] == "note_failed"


def test_toc_pin_failure_still_saves_rpid_and_notifies(monkeypatch, tmp_path):
    """置顶失败也要落 toc_rpid：评论本体已发出去，重跑会再发一条重复目录。"""
    video = _video(tmp_path)
    _write_md(video)
    _write_toc(video, "00:01 开场")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None
    fake.top_codes = [1]              # 首次和重试都失败
    sleeps = _no_sleep(monkeypatch)
    calls, notify = _notify()

    _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m["toc_rpid"] == "5001", "置顶失败没写 rpid，下一轮会再发一条目录评论"
    assert any(title == "目录评论未置顶" for title, _ in calls)
    assert sleeps == list(publish.TOC_PIN_DELAYS)
    assert fake.top_calls == 1 + len(publish.TOC_PIN_DELAYS)


def test_toc_pin_retries_before_giving_up(monkeypatch, tmp_path):
    """-404 是刚发布未生效的最终一致性：重试一次就成，不该通知人工。"""
    video = _video(tmp_path)
    _write_md(video)
    _write_toc(video, "00:01 开场")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None
    fake.top_codes = [1, 0]
    sleeps = _no_sleep(monkeypatch)
    calls, notify = _notify()

    _run(video, fake, notify)

    assert not [title for title, _ in calls if "置顶" in title]
    assert meta.load_meta(video)["toc_rpid"] == "5001"
    assert sleeps == [publish.TOC_PIN_DELAYS[0]]
    assert fake.top_calls == 2


def test_season_missing_section_only_notifies(monkeypatch, tmp_path):
    """合集没有小节时只通知，不影响后面的笔记与字幕。"""
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None
    monkeypatch.setattr(
        biliapi, "list_seasons",
        lambda cookies: {"code": 0, "data": {"seasons": [
            {"season": {"id": 42}, "sections": {"sections": []}}]}})
    calls, notify = _notify()

    result = _run(video, fake, notify, config={"season_id": "42"})

    assert any(title == "加入合集失败" for title, _ in calls)
    assert not meta.load_meta(video).get("season_id")
    assert result["stage"] in {"note_attached", "note_pending"}


def test_toc_reply_add_exception_does_not_break_rest(monkeypatch, tmp_path):
    """目录评论抛异常只通知，后面的笔记/字幕照常走；未完成的目录不让终态越过。"""
    video = _video(tmp_path)
    _write_md(video)
    _write_toc(video, "00:01 开场")
    _write_srt(video, "1\n00:00:01,000 --> 00:00:02,000\n第一句\n")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = 2

    def boom(oid, message, cookies):
        raise RuntimeError("reply down")

    monkeypatch.setattr(biliapi, "reply_add", boom)
    calls, notify = _notify()

    result = _run(video, fake, notify)

    assert any(title == "目录评论发布失败" for title, _ in calls)
    assert fake.names().count("note_add") >= 1
    assert fake.names().count("subtitle_save") == 1
    m = meta.load_meta(video)
    assert not m.get("toc_rpid")
    assert result["stage"] != "done"
    assert m["stage"] == "note_attached"


def test_toc_failure_with_public_note_retries_toc_next_round(monkeypatch, tmp_path):
    """笔记同轮公开时目录失败不能被 done 吞掉：下一轮补目录后才收尾。"""
    video = _video(tmp_path)
    _write_md(video)
    _write_toc(video, "00:01 开场\n00:05 正题")
    fake = FakeBili()
    fake.install(monkeypatch)
    fail = {"on": True}

    def maybe_reply_add(oid, message, cookies):
        if fail["on"] and message.startswith("00:01 开场"):
            fake.calls.append(("reply_add", message))
            raise RuntimeError("reply down")
        return fake.reply_add(oid, message, cookies)

    monkeypatch.setattr(biliapi, "reply_add", maybe_reply_add)
    calls, notify = _notify()

    first = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert first["stage"] != "done"
    assert m["stage"] != "done"
    assert not m.get("toc_rpid")
    assert first["toc"]["retryable"] is True
    assert m["note_id"] == "9001"
    assert any(title == "目录评论发布失败" for title, _ in calls)
    assert [title for title, _ in calls].count("录播处理完成") == 0

    fail["on"] = False
    second = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert second["stage"] == "done"
    assert m["stage"] == "done"
    assert m["toc_rpid"] == "5001"
    assert fake.names().count("note_add") == 1
    assert fake.reply_messages.count("00:01 开场\n00:05 正题") == 1
    assert [title for title, _ in calls].count("录播处理完成") == 1


def test_toc_failure_with_note_fallback_retries_before_terminal(monkeypatch, tmp_path):
    """笔记走飞书兜底终态时目录失败同样不能越过：下一轮补目录且不重投笔记。"""
    video = _video(tmp_path)
    _write_md(video)
    _write_toc(video, "00:01 开场")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = 6
    fail = {"on": True}

    def maybe_reply_add(oid, message, cookies):
        if fail["on"] and message.startswith("00:01 开场"):
            fake.calls.append(("reply_add", message))
            raise RuntimeError("reply down")
        return fake.reply_add(oid, message, cookies)

    monkeypatch.setattr(biliapi, "reply_add", maybe_reply_add)
    calls, notify = _notify()

    first = _run(video, fake, notify)

    assert first["stage"] == "note_pending"
    assert meta.load_meta(video)["stage"] == "note_pending"

    fail["on"] = False
    second = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert second["stage"] == "note_fallback_published"
    assert m["stage"] == "note_fallback_published"
    assert m["toc_rpid"] == "5001"
    assert fake.names().count("note_add") == 1
    assert [title for title, _ in calls].count("录播处理完成") == 1


def test_terminal_done_repairs_missing_toc(monkeypatch, tmp_path):
    """终态入口发现目录缺失时补发，已经发过的不重复发。"""
    video = _video(
        tmp_path,
        stage="done",
        bvid="BV1test",
        avid=1001,
        note_id="9001",
        note_pub_status=2,
        completed_notified=True,
    )
    fake = FakeBili()
    fake.install(monkeypatch)
    _, notify = _notify()

    result = _run(video, fake, notify)

    assert result["skipped"] is True
    assert fake.reply_messages.count("00:01 话题一") == 1
    m = meta.load_meta(video)
    assert m["toc_rpid"] == "5001"
    assert m["toc_hash"]

    _run(video, fake, notify)
    assert fake.reply_messages.count("00:01 话题一") == 1


def test_subtitle_save_passes_archive_aid(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    _write_srt(video, "1\n00:00:10,000 --> 00:00:20,000\n第一句\n")
    fake = FakeBili()
    fake.install(monkeypatch)
    _, notify = _notify()

    _run(video, fake, notify)

    call = next(c for c in fake.calls if c[0] == "subtitle_save")
    assert call[4]["aid"] == fake.archive["aid"] == 12345


def test_note_pending_without_id_adopts_existing_note(monkeypatch, tmp_path):
    video = _video(tmp_path, stage="note_pending")
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    _patch_feishu(monkeypatch)
    fake.note_title = "主播"
    fake.note_ids = ["9001"]
    _, notify = _notify()

    result = _run(video, fake, notify, config=_config(title_format="{name}"))

    assert "note_add" not in fake.names(), "note_id 缺失且非终态，重入必须先找回已提交笔记"
    m = meta.load_meta(video)
    assert m["note_id"] == "9001"
    assert result["stage"] == "done"


def test_note_attempt_marker_written_before_add_and_cleared(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    _patch_feishu(monkeypatch)
    seen = {}
    orig = fake.note_add

    def spy(avid, title, summary, delta, cookies, **kwargs):
        seen["meta"] = meta.load_meta(video)
        return orig(avid, title, summary, delta, cookies, **kwargs)

    monkeypatch.setattr(biliapi, "note_add", spy)
    _, notify = _notify()

    _run(video, fake, notify)

    assert seen["meta"].get("note_submitting") is True
    assert seen["meta"].get("note_attempt_at")
    m = meta.load_meta(video)
    assert not m.get("note_submitting")
    assert m.get("note_attempt_at") in (None, 0)


def test_note_add_crash_between_add_and_meta_write_does_not_repost(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    _patch_feishu(monkeypatch)
    fake.note_ids = ["9001"]
    config = _config(title_format="{name}")
    real_update = meta.update_meta
    interrupted = {"done": False}

    def flaky_update(target, **updates):
        if updates.get("note_id") and not interrupted["done"]:
            interrupted["done"] = True
            raise KeyboardInterrupt("模拟 note_id 落盘前进程被杀")
        return real_update(target, **updates)

    monkeypatch.setattr(meta, "update_meta", flaky_update)
    _, notify = _notify()

    with pytest.raises(KeyboardInterrupt):
        _run(video, fake, notify, config=config)

    m = meta.load_meta(video)
    assert "note_id" not in m
    assert m.get("note_submitting") is True
    assert fake.names().count("note_add") == 1

    monkeypatch.setattr(meta, "update_meta", real_update)
    fake.note_title = "主播"
    _run(video, fake, notify, config=config)

    assert fake.names().count("note_add") == 1, "两轮 note_add 总数必须为 1"
    m = meta.load_meta(video)
    assert m["note_id"] == "9001"
    assert not m.get("note_submitting")


def test_note_ambiguous_lookup_goes_manual_without_repost(monkeypatch, tmp_path):
    video = _video(tmp_path, stage="note_failed")
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    _patch_feishu(monkeypatch)
    fake.note_title = "主播"
    fake.note_ids = ["9001", "9002"]
    config = _config(title_format="{name}")
    calls, notify = _notify()

    result = _run(video, fake, notify, config=config)

    assert "note_add" not in fake.names()
    assert result["retryable"] is False
    assert result.get("hold") == "note_ambiguous"
    m = meta.load_meta(video)
    assert m["stage"] == "note_failed"
    assert m.get("wait_reason") == "note_ambiguous"
    assert m.get("next_retry_at", 0) > publish.time.time() + 60
    assert [title for title, _ in calls] == ["笔记需人工确认"]

    _run(video, fake, notify, config=config)

    assert "note_add" not in fake.names(), "歧义未解除前不能自动重投"
    assert [title for title, _ in calls].count("笔记需人工确认") == 1


def test_toc_delete_success_then_add_failure_resends_without_deleting(monkeypatch, tmp_path):
    video = _video(
        tmp_path,
        stage="note_attached",
        note_id="9001",
        toc_rpid="4001",
        toc_hash="stale-hash",
        note_fallback_url=FEISHU_URL,
        note_fallback_comment_rpid="5001",
        note_pending_since=int(publish.time.time()),
    )
    _write_md(video)
    _write_toc(video, "00:01 新目录")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None
    fake.reply_code = 1
    calls, notify = _notify()

    first = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m.get("toc_rpid") is None
    assert m.get("toc_hash") is None
    assert not m.get("toc_attempted")
    assert first["toc"]["error"] == "publish_failed"
    assert ("reply_del", "4001") in [c[:2] for c in fake.calls]
    assert any(title == "目录评论发布失败" for title, _ in calls)

    fake.reply_code = 0
    second = _run(video, fake, notify)

    assert fake.names().count("reply_del") == 1, "rpid 已清空，下一轮跳过删除只补发"
    assert fake.reply_messages.count("00:01 新目录") == 2
    assert second["toc"]["rpid"] == "5001"
    m = meta.load_meta(video)
    assert m["toc_rpid"] == "5001"
    assert m["toc_hash"]


def test_toc_unknown_result_holds_manual_instead_of_reposting(monkeypatch, tmp_path):
    video = _video(tmp_path, note_fallback_url=FEISHU_URL,
                   note_fallback_comment_rpid="5001")
    _write_md(video)
    _write_toc(video, "00:01 开场")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None
    fail = {"on": True}
    seen = {}

    def maybe_reply_add(oid, message, cookies):
        if fail["on"]:
            seen["meta"] = meta.load_meta(video)
            fake.calls.append(("reply_add", message))
            raise TimeoutError("timed out")
        return fake.reply_add(oid, message, cookies)

    monkeypatch.setattr(biliapi, "reply_add", maybe_reply_add)
    calls, notify = _notify()

    first = _run(video, fake, notify)

    assert seen["meta"].get("toc_attempted") is True, "调 reply_add 前必须先落 attempt 标记"
    assert first["retryable"] is False
    assert first.get("hold") == "toc_attempt_unknown"
    assert first["toc"]["retryable"] is False
    m = meta.load_meta(video)
    assert m["toc_attempted"] is True
    assert m.get("toc_attempt_at")
    assert not m.get("toc_rpid")
    assert m.get("wait_reason") == "toc_attempt_unknown"
    assert m.get("next_retry_at", 0) > publish.time.time() + 60
    assert sum(1 for c in fake.calls if c[0] == "reply_add") == 1
    assert [title for title, _ in calls] == ["目录评论发布失败"]

    second = _run(video, fake, notify)

    assert second["retryable"] is False
    assert second.get("hold") == "toc_attempt_unknown"
    assert sum(1 for c in fake.calls if c[0] == "reply_add") == 1
    assert [title for title, _ in calls].count("目录评论发布失败") == 1

    publish.clear_attempt_markers(video)
    cleared = meta.load_meta(video)
    assert not cleared.get("toc_attempted")
    assert cleared.get("wait_reason") is None
    assert cleared.get("next_retry_at") is None

    fail["on"] = False
    third = _run(video, fake, notify)

    assert third["toc"]["rpid"] == "5001"
    assert meta.load_meta(video)["toc_rpid"] == "5001"
    assert sum(1 for c in fake.calls if c[0] == "reply_add") == 2


def test_fallback_comment_unknown_result_holds_manual(monkeypatch, tmp_path):
    video = _video(
        tmp_path,
        stage="note_attached",
        note_id="9001",
        note_fallback_url=FEISHU_URL,
        outline=[],
        note_pending_since=int(publish.time.time()),
    )
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None
    fake.reply_add_error = HTTPError(
        "https://api.bilibili.com/x/v2/reply/add", 502, "bad gateway", {}, None
    )
    calls, notify = _notify()

    first = _run(video, fake, notify)

    assert first["retryable"] is False
    assert first.get("hold") == "fallback_comment_attempt_unknown"
    m = meta.load_meta(video)
    assert m["note_fallback_comment_attempted"] is True
    assert m.get("note_fallback_comment_attempt_at")
    assert not m.get("note_fallback_comment_rpid")
    assert m.get("wait_reason") == "fallback_comment_attempt_unknown"
    assert any(title == "飞书链接需手动贴" for title, _ in calls)
    assert sum(1 for c in fake.calls if c[0] == "reply_add") == 1

    second = _run(video, fake, notify)

    assert second["retryable"] is False
    assert sum(1 for c in fake.calls if c[0] == "reply_add") == 1
    assert [title for title, _ in calls].count("飞书链接需手动贴") == 1

    publish.clear_attempt_markers(video)
    fake.reply_add_error = None
    third = _run(video, fake, notify)

    assert meta.load_meta(video)["note_fallback_comment_rpid"] == "5001"
    assert FEISHU_URL in fake.reply_messages
    assert sum(1 for c in fake.calls if c[0] == "reply_add") == 2
    assert third.get("retryable") is not False


def test_terminal_entry_does_not_resend_comment_after_unknown_attempt(monkeypatch, tmp_path):
    video = _video(
        tmp_path,
        stage="note_fallback_published",
        bvid="BV1test",
        avid=1001,
        note_fallback_url=FEISHU_URL,
        note_fallback_comment_attempted=True,
        note_fallback_comment_attempt_at=int(publish.time.time()),
        outline=[],
    )
    fake = FakeBili()
    fake.install(monkeypatch)
    calls, notify = _notify()

    result = _run(video, fake, notify)

    assert result["skipped"] is True
    assert result["retryable"] is False
    assert result.get("hold") == "fallback_comment_attempt_unknown"
    assert "reply_add" not in fake.names(), "终态入口也不能重发结果未知的链接评论"

    _run(video, fake, notify)
    assert sum(1 for c in fake.calls if c[0] == "reply_add") == 0
    assert [title for title, _ in calls].count("飞书链接需人工确认") == 1


def test_public_flip_records_uploaded_stage_before_done(monkeypatch, tmp_path):
    video = _video(tmp_path, stage="pending")
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    _patch_feishu(monkeypatch)
    _, notify = _notify()

    _run(video, fake, notify)

    m = meta.load_meta(video)
    assert m["stage"] == "done"
    history = m.get("stage_history") or []
    assert "uploaded" in history, "翻公开成功后必须登记 uploaded，不能 pending→done"
    assert history.index("uploaded") < history.index("done")
    assert not [
        v for v in m.get("stage_violations") or []
        if v.get("from") == "pending" and v.get("to") == "done"
    ]


def test_private_archive_explicit_write_uploaded_stage(monkeypatch, tmp_path):
    video = _video(tmp_path, stage="pending")
    _write_md(video)
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.archive = {"state": -50, "is_only_self": 1, "duration": 100.0}
    _, notify = _notify()

    result = _run(video, fake, notify, config=_config(public_visible=False))

    assert result["public"] is False
    m = meta.load_meta(video)
    assert m["stage"] == "uploaded"
    assert "note_add" not in fake.names()


def test_toc_http_4xx_is_definite_failure_and_retries(monkeypatch, tmp_path):
    video = _video(tmp_path, note_fallback_url=FEISHU_URL,
                   note_fallback_comment_rpid="5001")
    _write_md(video)
    _write_toc(video, "00:01 开场")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.note_status = None
    fake.reply_add_error = HTTPError(
        "https://api.bilibili.com/x/v2/reply/add", 400, "bad request", {}, None
    )
    calls, notify = _notify()

    first = _run(video, fake, notify)

    m = meta.load_meta(video)
    assert first["toc"]["retryable"] is True
    assert first.get("retryable") is not False
    assert not m.get("toc_attempted")
    assert m.get("wait_reason") is None

    fake.reply_add_error = None
    second = _run(video, fake, notify)

    assert second["toc"]["rpid"] == "5001"
    assert meta.load_meta(video)["toc_rpid"] == "5001"


def test_publish_flip_ineffective_is_not_repeated_next_round(monkeypatch, tmp_path):
    """翻公开没生效：下标粘性标记，第二轮只复查转人工，不重复 edit。"""
    video = _video(tmp_path, stage="analyzed", bvid="BV1test", avid=1001)
    _write_md(video)
    private = {
        "code": 0,
        "data": {"archive": {"state": -50, "is_only_self": 1, "duration": 100.0}},
    }
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.archive_responses = [private, private, private]
    seen = {}
    orig = fake.set_video_visibility

    def spy(bvid, is_only_self, cookies):
        seen["meta"] = meta.load_meta(video)
        return orig(bvid, is_only_self, cookies)

    monkeypatch.setattr(biliapi, "set_video_visibility", spy)
    calls, notify = _notify()

    first = _run(video, fake, notify)

    assert first["public"] is False
    assert fake.names().count("set_video_visibility") == 1
    assert seen["meta"].get("public_flip_attempted") is True
    assert meta.load_meta(video).get("public_flip_attempted") is True
    assert [title for title, _ in calls].count("视频仍未公开") == 1

    second = _run(video, fake, notify)

    assert second["public"] is False
    assert fake.names().count("set_video_visibility") == 1, "复查仍未公开不能重复 edit"
    m = meta.load_meta(video)
    assert m.get("wait_reason") == "public_flip_ineffective"
    assert m["next_retry_at"] > publish.time.time() + 60
    assert [title for title, _ in calls].count("视频仍未公开") == 1


def test_clear_attempt_markers_clears_flip_attempt(monkeypatch, tmp_path):
    video = _video(
        tmp_path,
        public_flip_attempted=True,
        public_flip_attempt_at=123,
        public_flip_notified=True,
        wait_reason="public_flip_ineffective",
        next_retry_at=9999999999,
        manual_holds=["public_flip_ineffective"],
    )

    publish.clear_attempt_markers(video)

    m = meta.load_meta(video)
    assert m.get("public_flip_attempted") is None
    assert m.get("public_flip_attempt_at") is None
    assert m.get("public_flip_notified") is None
    assert m.get("wait_reason") is None
    assert m.get("next_retry_at") is None


def test_ensure_public_does_not_edit_twice_after_wait_attempt(monkeypatch, tmp_path):
    """等待审核路径里已经 edit 过：复查仍未公开时同轮/下一轮都不许再 edit。"""
    video = _video(tmp_path, stage="analyzed", bvid="BV1test", avid=1001)
    _write_md(video)
    auditing = {
        "code": 0,
        "data": {"archive": {"state": 5, "is_only_self": 1, "duration": 100.0}},
    }
    private = {
        "code": 0,
        "data": {"archive": {"state": -50, "is_only_self": 1, "duration": 100.0}},
    }
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.archive_responses = [auditing, private, private]
    flips = []

    def fake_wait(bvid, config, log, cancel=None, notify=None,
                  flip_attempted=False, on_flip_attempt=None,
                  flip_returned=None, on_flip_returned=None, **kwargs):
        assert flip_attempted is False
        assert flip_returned is False
        if on_flip_attempt is not None:
            on_flip_attempt()
        if on_flip_returned is not None:
            on_flip_returned()
        flips.append(bvid)

    monkeypatch.setattr(publish, "_wait_until_public", lambda: fake_wait)
    calls, notify = _notify()

    result = _run(video, fake, notify)

    assert result["public"] is False
    assert flips == ["BV1test"], "wait 里 edit 过一次，不能再被 _ensure_public 重复 edit"
    assert fake.names().count("set_video_visibility") == 0
    m = meta.load_meta(video)
    assert m.get("public_flip_attempted") is True
    assert m.get("wait_reason") == "public_flip_ineffective"
    assert [title for title, _ in calls].count("视频仍未公开") == 1
