"""`python -m bilirec.post.admin` 的契约：干跑 / --apply 边界、目标解析、幂等与跳过。

全部不联网：biliapi 的网络函数和 feishu.publish_markdown 都是本地假实现；
meta 与产物落在 tmp_path，`--record-dir` 指向它。
"""

import hashlib
import json
from pathlib import Path

from bilirec.post import admin, biliapi, meta
from bilirec.post.feishu import PublishResult

COOKIES = {"SESSDATA": "s", "bili_jct": "j", "DedeUserID": "1"}
TOC = "00:01 开场\n00:05 正题"

API_FUNCS = (
    "get_archive_info",
    "get_note_info",
    "get_note_list",
    "note_add",
    "note_del",
    "reply_add",
    "reply_del",
    "reply_top",
    "list_replies",
    "list_all_replies",
    "list_seasons",
    "add_episode_to_season",
    "subtitle_save",
    "cover_up",
    "edit_video_info",
)


class FakeBili:
    """biliapi 假实现。默认：稿件公开、笔记过审、评论/字幕/合集/封面都成功。"""

    def __init__(self):
        self.calls = []
        self.archive = {
            "title": "房间标题 2026-12-13",
            "aid": 1001,
            "state": 0,
            "state_desc": "已通过",
            "duration": 100.0,
        }
        self.videos = [
            {"cid": 2002, "desc": "简介", "filename": "a.mp4", "title": "房间标题"}
        ]
        self.note_id = "9001"
        self.note_status = 2
        self.note_reason = ""
        self.reply_code = 0
        self.reply_rpid = "5001"
        self.reply_messages = []
        self.top_code = 0
        self.season_code = 0
        self.subtitle_code = 0
        self.cover_url = "https://i0.hdslb.com/bfs/archive/new.jpg"

    def _call(self, *args):
        self.calls.append(args)

    def install(self, monkeypatch, *, patch_cookies=True):
        for name in API_FUNCS:
            monkeypatch.setattr(biliapi, name, getattr(self, name))
        if patch_cookies:
            monkeypatch.setattr(biliapi, "load_cookies", lambda path: dict(COOKIES))

    def names(self):
        return [call[0] for call in self.calls]

    def get_archive_info(self, bvid, cookies):
        self._call("get_archive_info", bvid)
        return {
            "code": 0,
            "data": {
                "archive": dict(self.archive),
                "videos": [dict(v) for v in self.videos],
            },
        }

    def get_note_info(self, avid, note_id, cookies):
        self._call("get_note_info", note_id)
        return {
            "code": 0,
            "data": {
                "pub_status": self.note_status,
                "pub_reason": self.note_reason,
                "title": "笔记标题",
                "summary": "摘要",
            },
        }

    def get_note_list(self, avid, cookies):
        self._call("get_note_list")
        return {"code": 0, "data": {"noteIds": [self.note_id]}}

    def note_add(self, avid, title, summary, content_delta, cookies, **kwargs):
        self._call("note_add", avid, title, summary, content_delta, kwargs)
        return {"code": 0, "data": {"note_id": self.note_id}}

    def note_del(self, note_id, cookies):
        self._call("note_del", note_id)
        return {"code": 0, "message": ""}

    def reply_add(self, oid, message, cookies):
        self._call("reply_add", message)
        self.reply_messages.append(message)
        return {"code": self.reply_code, "data": {"rpid": self.reply_rpid}}

    def reply_del(self, oid, rpid, cookies):
        self._call("reply_del", rpid)
        return {"code": 0}

    def reply_top(self, oid, rpid, cookies, action=1):
        self._call("reply_top", rpid, action)
        return {"code": self.top_code, "message": ""}

    def list_replies(self, oid, cookies):
        self._call("list_replies")
        return {"code": 0, "data": {"top_replies": []}}

    def list_all_replies(self, oid, cookies):
        self._call("list_all_replies")
        return []

    def list_seasons(self, cookies):
        self._call("list_seasons")
        return {
            "code": 0,
            "data": {
                "seasons": [
                    {
                        "season": {"id": 777, "title": "合集"},
                        "sections": {
                            "sections": [{"id": 88, "title": "小节", "epCount": 3}]
                        },
                    }
                ]
            },
        }

    def add_episode_to_season(self, section_id, aid, cid, title, cookies):
        self._call("add_episode_to_season", section_id, aid, cid, title)
        return {"code": self.season_code, "message": ""}

    def subtitle_save(self, bvid, cid, payload, cookies):
        self._call("subtitle_save", bvid, cid, payload)
        return {"code": self.subtitle_code, "message": ""}

    def cover_up(self, image_path, cookies):
        self._call("cover_up", str(image_path))
        return {"code": 0, "data": {"url": self.cover_url}}

    def edit_video_info(
        self, bvid, title, desc, cookies, cover=None, is_only_self=None
    ):
        self._call("edit_video_info", bvid, title, desc, cover)
        return {"code": 0}


def _video(record_dir, **fields):
    video = Path(record_dir) / "主播_10001_2026-12-13T19_30_00.flv"
    video.write_bytes(b"")
    m = {
        "stage": "done",
        "bvid": "BV1test",
        "avid": 1001,
        "cid": 2002,
        "duration_sec": 100.0,
        "outline": [{"start": "00:01", "title": "话题一"}],
        "streamer": "主播",
        "room_title": "房间标题",
    }
    m.update(fields)
    meta.save_meta(video, m)
    return video


def _write(video, suffix, text):
    path = Path(f"{video}{suffix}")
    path.write_text(text, encoding="utf-8")
    return path


def _run(*argv):
    return admin.main([str(arg) for arg in argv])


def _target_args(video, record_dir, *extra):
    # 显式给 --cookies，免得读到本机 post.conf（_config 只在没给 --cookies 时才读）。
    return [
        str(video),
        "--record-dir",
        str(record_dir),
        "--cookies",
        str(Path(record_dir) / "cookies.json"),
        *extra,
    ]


# ---------- 目标解析 / JSON 输出 ----------


def test_video_info_resolves_bvid_and_path(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path)
    FakeBili().install(monkeypatch)

    assert (
        _run(
            "video",
            "info",
            "BV1test",
            "--record-dir",
            tmp_path,
            "--cookies",
            tmp_path / "cookies.json",
            "--json",
        )
        == 0
    )
    by_bvid = json.loads(capsys.readouterr().out)
    assert by_bvid["meta"]["stage"] == "done"
    assert by_bvid["archive"]["data"]["archive"]["title"] == "房间标题 2026-12-13"

    assert _run("video", "info", *_target_args(video, tmp_path, "--json")) == 0
    by_path = json.loads(capsys.readouterr().out)
    assert by_path["video"] == str(video)
    assert by_path["meta"]["bvid"] == "BV1test"

    assert _run("video", "info", "BV999", "--record-dir", tmp_path) == 1
    assert "反查不到" in capsys.readouterr().err


def test_status_passes_through(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path)

    assert _run("status", video, "--json") == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["file"] == video.name
    assert rows[0]["stage"] == "done"


# ---------- 干跑 / --apply ----------


def test_note_publish_dry_run_returns_2_without_calling_api(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write(
        video, ".analysis.md", "# 深度分析\n\n## [00:01] 话题一\n**核心观点**：某观点\n"
    )
    fake = FakeBili()
    fake.install(monkeypatch)

    assert _run("note", "publish", *_target_args(video, tmp_path)) == 2
    assert "note_add" not in fake.names()


def test_note_publish_apply_creates_note_and_meta_guard(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write(
        video, ".analysis.md", "# 深度分析\n\n## [00:01] 话题一\n**核心观点**：某观点\n"
    )
    fake = FakeBili()
    fake.install(monkeypatch)

    assert (
        _run(
            "note",
            "publish",
            *_target_args(video, tmp_path, "--apply", "--update-meta"),
        )
        == 0
    )
    note_call = next(call for call in fake.calls if call[0] == "note_add")
    assert note_call[2] == "房间标题 2026-12-13"
    assert note_call[3] == "1 个话题深度梳理"
    assert note_call[5]["auto_comment"] == 1
    assert meta.load_meta(video)["note_id"] == "9001"

    # 已有 note_id 再发会重审、耗配额：没有 --force 直接拒绝。
    assert _run("note", "publish", *_target_args(video, tmp_path, "--apply")) == 1
    assert fake.names().count("note_add") == 1


def test_cover_set_dry_run_then_apply(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path)
    image = tmp_path / "cover.jpg"
    image.write_bytes(b"jpeg")
    fake = FakeBili()
    fake.install(monkeypatch)

    assert _run("cover", "set", *_target_args(video, tmp_path, image)) == 2
    assert "cover_up" not in fake.names()
    capsys.readouterr()

    assert (
        _run("cover", "set", *_target_args(video, tmp_path, image, "--apply", "--json"))
        == 0
    )
    names = fake.names()
    assert names.index("cover_up") < names.index("edit_video_info")
    edit_call = next(call for call in fake.calls if call[0] == "edit_video_info")
    assert edit_call[4] == fake.cover_url
    assert json.loads(capsys.readouterr().out)["cover_url"] == fake.cover_url


def test_season_add_dry_run_then_apply(monkeypatch, tmp_path):
    video = _video(tmp_path)
    fake = FakeBili()
    fake.install(monkeypatch)

    assert (
        _run("season", "add", *_target_args(video, tmp_path, "--section-id", 88)) == 2
    )
    assert "add_episode_to_season" not in fake.names()

    assert (
        _run(
            "season",
            "add",
            *_target_args(video, tmp_path, "--section-id", 88, "--apply"),
        )
        == 0
    )
    assert (
        "add_episode_to_season",
        88,
        1001,
        2002,
        "房间标题 2026-12-13",
    ) in fake.calls

    # 20080 = 稿件已在合集里，按成功处理。
    fake.season_code = 20080
    assert (
        _run(
            "season",
            "add",
            *_target_args(video, tmp_path, "--section-id", 88, "--apply"),
        )
        == 0
    )


# ---------- note delete ----------


def test_note_delete_dry_run_then_apply(monkeypatch, tmp_path):
    video = _video(tmp_path, note_id="9001")
    fake = FakeBili()
    fake.install(monkeypatch)

    assert _run("note", "delete", *_target_args(video, tmp_path, "9001")) == 2
    assert "note_del" not in fake.names()

    assert (
        _run(
            "note",
            "delete",
            *_target_args(video, tmp_path, "9001", "--apply", "--update-meta"),
        )
        == 0
    )
    assert ("note_del", "9001") in fake.calls
    assert meta.load_meta(video)["note_id"] is None


# ---------- toc ----------


def test_toc_replace_deletes_old_then_posts_pinned(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path, toc_rpid=5000, toc_hash="old-hash")
    toc = _write(video, ".toc.txt", TOC)
    fake = FakeBili()
    fake.install(monkeypatch)

    assert _run("toc", "post", *_target_args(video, tmp_path, "--replace")) == 2
    assert not {"reply_add", "reply_del", "reply_top"} & set(fake.names())
    capsys.readouterr()

    assert (
        _run(
            "toc",
            "post",
            *_target_args(
                video, tmp_path, "--replace", "--apply", "--update-meta", "--json"
            ),
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["rpid"] == "5001"
    assert result["replaced_rpid"] == 5000
    assert result["pinned"] is True
    assert ("reply_del", 5000) in fake.calls
    names = fake.names()
    assert names.index("reply_del") < names.index("reply_add")
    assert fake.reply_messages == [toc.read_text(encoding="utf-8")]

    m = meta.load_meta(video)
    assert m["toc_rpid"] == "5001"
    assert (
        m["toc_hash"]
        == hashlib.md5(toc.read_text(encoding="utf-8").encode()).hexdigest()
    )

    # 内容没变：幂等键命中，不再发第二条。
    assert _run("toc", "post", *_target_args(video, tmp_path, "--apply")) == 0
    assert fake.reply_messages == [toc.read_text(encoding="utf-8")]


# ---------- subtitle ----------


def _write_srt(video, text):
    return _write(video, ".srt", text)


def test_subtitle_clipped_to_video_duration(monkeypatch, tmp_path):
    video = _video(tmp_path)
    _write_srt(
        video,
        "1\n00:00:10,000 --> 00:00:20,000\n第一句\n\n"
        "2\n00:01:35,000 --> 00:01:45,000\n跨界句\n\n"
        "3\n00:01:45,000 --> 00:01:50,000\n整条超时\n",
    )
    fake = FakeBili()
    fake.install(monkeypatch)

    assert _run("subtitle", "upload", *_target_args(video, tmp_path, "--apply")) == 0
    payload = next(call for call in fake.calls if call[0] == "subtitle_save")[3]
    body = json.loads(payload)["body"]
    assert len(body) == 2
    assert body[0]["to"] == 20.0
    assert body[1]["from"] == 95.0
    assert body[1]["to"] == 99.9


def test_subtitle_repetition_skipped(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path)
    loop_text = "这是一段被重复的测试文本" * 10
    _write_srt(video, f"1\n00:00:10,000 --> 00:00:20,000\n{loop_text}\n")
    fake = FakeBili()
    fake.install(monkeypatch)

    assert _run("subtitle", "upload", *_target_args(video, tmp_path, "--apply")) == 1
    assert "subtitle_save" not in fake.names()
    assert "重复" in capsys.readouterr().err


# ---------- 评论指针 ----------


def test_reply_del_clears_toc_pointer(monkeypatch, tmp_path):
    video = _video(tmp_path, toc_rpid=5001, toc_hash="h")
    fake = FakeBili()
    fake.install(monkeypatch)

    assert (
        _run(
            "reply",
            "del",
            *_target_args(video, tmp_path, "5001", "--apply", "--update-meta"),
        )
        == 0
    )
    assert ("reply_del", "5001") in fake.calls
    m = meta.load_meta(video)
    assert m["toc_rpid"] is None
    assert m["toc_hash"] is None


# ---------- 前置条件 ----------


def test_missing_cookies_reports_error(monkeypatch, tmp_path, capsys):
    _video(tmp_path)
    FakeBili().install(monkeypatch, patch_cookies=False)

    rc = _run(
        "video",
        "info",
        "BV1test",
        "--record-dir",
        tmp_path,
        "--cookies",
        tmp_path / "absent-cookies.json",
    )
    assert rc == 1
    assert "cookies" in capsys.readouterr().err


def test_feishu_publish_dry_run_does_not_call_script(monkeypatch, tmp_path, capsys):
    md = tmp_path / "note.md"
    md.write_text("# 标题\n正文\n", encoding="utf-8")
    calls = []

    def fake_publish(md_path, title=None, timeout=None, trim_header=False):
        calls.append({"title": title, "trim_header": trim_header})
        return PublishResult(url="https://feishu.example/docx/x", exit_code=0)

    monkeypatch.setattr("bilirec.post.feishu.publish_markdown", fake_publish)

    assert _run("feishu", "publish", md) == 2
    assert calls == []

    assert (
        _run("feishu", "publish", md, "--title", "标题", "--trim-header", "--apply")
        == 0
    )
    assert calls == [{"title": "标题", "trim_header": True}]
    assert "https://feishu.example/docx/x" in capsys.readouterr().out


def test_reply_fallback_dry_run_and_apply(tmp_path, monkeypatch):
    from bilirec.post import admin, biliapi, meta

    video = tmp_path / "测试主播_10005_2026-12-13T14_00_00.flv"
    video.write_bytes(b"FLV")
    meta.update_meta(video, stage="analyzed", bvid="BV1xx411c7AB",
                     note_fallback_url="https://feishu.cn/docx/abc")
    monkeypatch.setattr(biliapi, "get_archive_info",
                        lambda bvid, cookies: {"data": {
                            "archive": {"aid": 7, "cid": 8},
                            "videos": [{"cid": 8}]}})
    monkeypatch.setattr(biliapi, "load_cookies", lambda path: {"SESSDATA": "x"})
    calls = []
    monkeypatch.setattr(biliapi, "reply_add",
                        lambda avid, text, cookies: calls.append((avid, text)) or
                        {"code": 0, "data": {"rpid": 123}})
    common = ["reply", "fallback", str(video)]
    assert admin.main(common + ["--cookies", "c.json"]) == 2
    assert calls == []
    assert admin.main(common + ["--cookies", "c.json", "--apply", "--update-meta"]) == 0
    assert calls and "feishu.cn" in calls[0][1]
    assert meta.load_meta(video).get("note_fallback_comment_rpid") == 123
    # 已有兜底评论时默认不重发
    assert admin.main(common + ["--cookies", "c.json"]) == 0
    assert len(calls) == 1


def test_cover_set_desc_prefers_archive_field(monkeypatch, tmp_path):
    video = _video(tmp_path)
    image = tmp_path / "cover.jpg"
    image.write_bytes(b"jpeg")
    fake = FakeBili()
    fake.install(monkeypatch)
    fake.archive["desc"] = "稿件级简介"

    assert (
        _run("cover", "set", *_target_args(video, tmp_path, image, "--apply", "--json"))
        == 0
    )

    edit_call = next(call for call in fake.calls if call[0] == "edit_video_info")
    assert edit_call[3] == "稿件级简介", "简介优先取 archive.desc"


def test_cover_set_desc_falls_back_to_video_then_empty(monkeypatch, tmp_path):
    video = _video(tmp_path)
    image = tmp_path / "cover.jpg"
    image.write_bytes(b"jpeg")
    fake = FakeBili()
    fake.install(monkeypatch)

    # archive 没有 desc：退回 videos[0].desc。
    assert (
        _run("cover", "set", *_target_args(video, tmp_path, image, "--apply", "--json"))
        == 0
    )
    edit_call = next(call for call in fake.calls if call[0] == "edit_video_info")
    assert edit_call[3] == "简介"

    # 两处都没有：空串，不能是 None。
    fake.archive.pop("desc", None)
    fake.videos[0].pop("desc")
    assert (
        _run("cover", "set", *_target_args(video, tmp_path, image, "--apply", "--json"))
        == 0
    )
    edit_call = [call for call in fake.calls if call[0] == "edit_video_info"][-1]
    assert edit_call[3] == ""


def test_cover_set_redirects_biliapi_stdout_to_stderr(monkeypatch, tmp_path, capsys):
    """biliapi 里的 print 不能冲掉 --json 的 stdout。"""
    video = _video(tmp_path)
    image = tmp_path / "cover.jpg"
    image.write_bytes(b"jpeg")
    fake = FakeBili()
    fake.install(monkeypatch)

    def noisy_edit(bvid, title, desc, cookies, cover=None, is_only_self=None):
        print("  edit_video_info: 稿件信息字段缺失: {...}")
        return {"code": 0}

    monkeypatch.setattr(biliapi, "edit_video_info", noisy_edit)

    assert (
        _run("cover", "set", *_target_args(video, tmp_path, image, "--apply", "--json"))
        == 0
    )

    out, err = capsys.readouterr()
    assert "稿件信息字段缺失" in err
    assert json.loads(out)["cover_url"] == fake.cover_url
